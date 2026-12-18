import asyncio
import datetime as _dt
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from urllib.parse import unquote, urlencode

import pandas as pd

# Configure isolated temp SQLite databases BEFORE importing backend modules (if not already set by another test module)
_OWN_TEMP_DB_PATH = None
_OWN_TEMP_FAWRY_DB_PATH = None
if "models" not in sys.modules:
    _TEMP_DB = tempfile.NamedTemporaryFile(prefix="fin_ar_policy_test_", suffix=".db", delete=False)
    _OWN_TEMP_DB_PATH = _TEMP_DB.name
    _TEMP_DB.close()
    _TEMP_FAWRY_DB = tempfile.NamedTemporaryFile(prefix="fawry_policy_test_", suffix=".db", delete=False)
    _OWN_TEMP_FAWRY_DB_PATH = _TEMP_FAWRY_DB.name
    _TEMP_FAWRY_DB.close()
    os.environ["TURSO_DATABASE_URL"] = ""
    os.environ["TURSO_AUTH_TOKEN"] = ""
    os.environ["AUTH_TURSO_DATABASE_URL"] = ""
    os.environ["AUTH_TURSO_AUTH_TOKEN"] = ""
    os.environ["AUTH_DB_URL"] = f"sqlite:///{_OWN_TEMP_FAWRY_DB_PATH}"
    os.environ["DB_URL"] = f"sqlite:///{_OWN_TEMP_DB_PATH}"
    os.environ["JWT_SECRET"] = "test-secret-key-for-policy-billing-tests-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import func  # noqa: E402

import main  # noqa: E402
import fawry_bridge  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store, reset_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from helpers import (  # noqa: E402
    STANDARD_COLLEGE_CODES,
    TUITION_TX_TYPES,
    academic_year_label_to_tx_year,
    infer_admit_year_from_student_id,
    infer_student_level,
    is_other_fees_mapping,
    load_policy_map_for_year,
    map_college_code,
    resolve_student_tuition_rates,
    tx_year_to_academic_year_label,
)
from models import (  # noqa: E402
    DisputeLog,
    FinancialStatusHistory,
    ScholarshipType,
    SessionLocal,
    Sponsor,
    SponsorTransaction,
    Student,
    StudentScholarship,
    PaymentLink,
    Transaction,
    engine,
    get_static_lookups,
    init_db,
)


class _Response:
    def __init__(self, status_code: int, headers: list[tuple[bytes, bytes]], body: bytes):
        self.status_code = status_code
        self.headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in headers}
        self._raw = body
        if self.headers.get("content-encoding") == "gzip":
            self.content = gzip.decompress(body)
        else:
            self.content = body

    def json(self):
        return json.loads(self.content.decode("utf-8"))


class _AsgiClient:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, headers=None, json=None, data=None, files=None):
        import json as _json

        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        body = b""
        if json is not None:
            body = _json.dumps(json).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        elif files is not None:
            boundary = f"----FinArBoundary{uuid.uuid4().hex}"
            parts = []
            for k, v in (data or {}).items():
                parts.append(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
                )
            for k, file_tuple in files.items():
                fname, fobj, ctype = file_tuple
                fbytes = fobj.read() if hasattr(fobj, "read") else bytes(fobj)
                parts.append(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                    f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
                    + fbytes
                    + b"\r\n"
                )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)
            hdrs["content-type"] = f"multipart/form-data; boundary={boundary}"
        elif data is not None:
            body = urlencode(data).encode("utf-8")
            hdrs.setdefault("content-type", "application/x-www-form-urlencoded")

        raw_headers = [(k.encode("latin1"), str(v).encode("latin1")) for k, v in hdrs.items()]
        path_only, _, query_part = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": unquote(path_only),
            "raw_path": path_only.encode("latin1"),
            "raw_path": path_only.encode("ascii"),
            "query_string": query_part.encode("ascii"),
            "headers": raw_headers,
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }

        async def _run():
            sent_body = False
            status_code = 500
            resp_headers = []
            chunks = []

            async def receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                nonlocal status_code, resp_headers
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                    resp_headers = message.get("headers", [])
                elif message["type"] == "http.response.body":
                    chunks.append(message.get("body", b""))

            await self.app(scope, receive, send)
            return _Response(status_code, resp_headers, b"".join(chunks))

        return asyncio.run(_run())

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.request("PUT", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request("DELETE", path, **kwargs)


class patch_argv:
    def __init__(self, argv):
        self.argv = argv

    def __enter__(self):
        self.saved = sys.argv
        sys.argv = self.argv

    def __exit__(self, *exc):
        sys.argv = self.saved


def _excel_bytes(rows: list[dict]) -> io.BytesIO:
    buf = io.BytesIO()
    pd.DataFrame(rows).to_excel(buf, index=False)
    buf.seek(0)
    return buf


class TuitionPolicyAndBillingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reset_auth_store()
        fawry_bridge.invalidate_student_cache()
        init_db()
        fawry_bridge.init_local_fawry_tables_for_tests()
        get_dynamic_configs.cache_clear()
        get_static_lookups.cache_clear()
        auth_store = get_auth_store()
        for uname, pw, role in (
            ("policy_admin@nu.edu.eg", "AdminPass123!", "admin"),
            ("policy_editor@nu.edu.eg", "EditorPass123!", "operator"),
        ):
            if not auth_store.get_login_by_email(uname):
                auth_store.create_user(uname, hash_pw(pw), role, "test_seed")
        with SessionLocal() as db:
            for sname in ("Merit Scholarship", "Sibling Discount", "Full Grant"):
                if not db.query(ScholarshipType).filter_by(name=sname).first():
                    db.add(ScholarshipType(name=sname))
            db.commit()
        cls.client = _AsgiClient(main.app)
        cls._cached_headers = {}

    @classmethod
    def tearDownClass(cls):
        try:
            get_auth_store()._backend._engine.dispose()
        except Exception:
            pass
        engine.dispose()
        for p in (_OWN_TEMP_DB_PATH, _OWN_TEMP_FAWRY_DB_PATH):
            if p:
                try:
                    os.remove(p)
                except OSError:
                    pass

    def setUp(self):
        try:
            main.app.state.limiter.reset()
        except Exception:
            pass

    def _auth_header(self, username: str, password: str) -> dict:
        if username not in self._cached_headers:
            res = self.client.post(
                "/api/auth/token",
                data={"username": username, "password": password},
            )
            self.assertEqual(res.status_code, 200, res.content)
            self._cached_headers[username] = {"Authorization": f"Bearer {res.json()['access_token']}"}
        return self._cached_headers[username]

    def _ledger_totals(self, student_id: int, term: str, year: int) -> tuple[float, float, float]:
        with SessionLocal() as db:
            tuition_hours, tuition_net = (
                db.query(
                    func.coalesce(func.sum(Transaction.hours_change), 0.0),
                    func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0),
                )
                .filter(
                    Transaction.student_id == student_id,
                    Transaction.term == term,
                    Transaction.academic_year == year,
                    Transaction.transaction_type.in_(TUITION_TX_TYPES),
                )
                .first()
            )
            discount_net = (
                db.query(func.coalesce(func.sum(Transaction.credit - Transaction.debit), 0.0))
                .filter(
                    Transaction.student_id == student_id,
                    Transaction.term == term,
                    Transaction.academic_year == year,
                    Transaction.reference_no.like("SCH-%"),
                )
                .scalar()
                or 0.0
            )
        return float(tuition_hours), float(tuition_net), float(discount_net)

    def test_01_active_period_mapping_and_validation(self):
        self.assertEqual(academic_year_label_to_tx_year("2025/2026", "Fall"), 2025)
        self.assertEqual(academic_year_label_to_tx_year("2025/2026", "Spring"), 2026)
        self.assertEqual(academic_year_label_to_tx_year("2025/2026", "Summer"), 2026)
        self.assertEqual(tx_year_to_academic_year_label("Fall", 2025), "2025/2026")
        self.assertEqual(tx_year_to_academic_year_label("Spring", 2026), "2025/2026")
        self.assertEqual(tx_year_to_academic_year_label("Summer", 2026), "2025/2026")

        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        # Non-admin cannot change active period
        r_forbid = self.client.put(
            "/api/lookups/active-period",
            headers=editor_hdr,
            json={"academic_year": "2025/2026", "term": "Fall"},
        )
        self.assertEqual(r_forbid.status_code, 403)

        # Invalid year format rejected
        r_bad_yr = self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025/2027", "term": "Fall"},
        )
        self.assertEqual(r_bad_yr.status_code, 400)

        # Set active period to Fall 2025/2026 -> tx_year 2025
        r_set = self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025-2026", "term": "Fall"},
        )
        self.assertEqual(r_set.status_code, 200, r_set.content)
        self.assertEqual(r_set.json()["academic_year"], "2025/2026")
        self.assertEqual(r_set.json()["term"], "Fall")
        self.assertEqual(r_set.json()["tx_year"], 2025)

        r_lookups = self.client.get("/api/lookups/", headers=editor_hdr)
        self.assertEqual(r_lookups.status_code, 200)
        data = r_lookups.json()
        self.assertEqual(data["active_academic_year"], "2025/2026")
        self.assertEqual(data["active_term"], "Fall")
        self.assertEqual(data["active_tx_year"], 2025)
        self.assertIn(2025, data["years"])

        # Switch to Spring 2025/2026 -> tx_year 2026
        r_set2 = self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.assertEqual(r_set2.status_code, 200)
        self.assertEqual(r_set2.json()["tx_year"], 2026)

    def test_02_price_policy_crud_copy_and_rate_precedence(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        r_set = self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.assertEqual(r_set.status_code, 200)

        # Upsert price policy for 2025/2026
        r_save = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2025/2026",
                "items": [
                    {"college": "ENG", "level": "UG", "price_per_hr": 5000.0, "notes": "FY26 UG"},
                    {"college": "ENG", "level": "PG", "price_per_hr": 6500.0, "notes": "FY26 PG"},
                    {"college": "BBA", "level": "UG", "price_per_hr": 4000.0},
                ],
            },
        )
        self.assertEqual(r_save.status_code, 200, r_save.content)
        self.assertEqual(r_save.json()["saved_count"], 3)

        # Copy to 2026/2027 with +10% adjustment
        r_copy = self.client.post(
            "/api/policies/pricing/copy",
            headers=admin_hdr,
            json={"source_year": "2025/2026", "target_year": "2026/2027", "percent_change": 10.0, "overwrite": True},
        )
        self.assertEqual(r_copy.status_code, 200, r_copy.content)
        self.assertEqual(r_copy.json()["copied_count"], 3)

        r_get_27 = self.client.get("/api/policies/pricing?academic_year=2026/2027", headers=editor_hdr)
        self.assertEqual(r_get_27.status_code, 200)
        rates_27 = {(p["college"], p["level"]): p["price_per_hr"] for p in r_get_27.json()["policies"]}
        self.assertEqual(rates_27[("ENG", "UG")], 5500.0)
        self.assertEqual(rates_27[("ENG", "PG")], 7150.0)
        self.assertEqual(rates_27[("BBA", "UG")], 4400.0)

        # Test precedence:
        # 1) ENG UG student with old stored price_per_hr=3200 -> policy 5000 wins
        # 2) ENG UG student with use_custom_rate=True, price_per_hr=3200 -> override 3200 wins
        # 3) IT_CS UG student (no policy for IT_CS) with stored price_per_hr=4200 -> fallback 4200 wins
        # 4) IT_CS PG student (no policy) with stored price_per_hr=0 -> missing (HTTP 400 on invoice)
        with SessionLocal() as db:
            db.add_all([
                Student(id=910001, name="Policy Student", college="ENG", level="UG", price_per_hr=3200.0, use_custom_rate=False),
                Student(id=910002, name="Override Student", college="ENG", level="UG", price_per_hr=3200.0, use_custom_rate=True),
                Student(id=910003, name="Fallback Student", college="IT_CS", level="UG", price_per_hr=4200.0, use_custom_rate=False),
                Student(id=910004, name="Missing Rate Student", college="IT_CS", level="PG", price_per_hr=0.0, use_custom_rate=False),
            ])
            db.commit()

        p1 = self.client.get("/api/operations/preview/910001?term=Spring&year=2026", headers=editor_hdr).json()
        self.assertEqual(p1["price_per_hr"], 5000.0)
        self.assertEqual(p1["rate_source"], "policy")

        p2 = self.client.get("/api/operations/preview/910002?term=Spring&year=2026", headers=editor_hdr).json()
        self.assertEqual(p2["price_per_hr"], 3200.0)
        self.assertEqual(p2["rate_source"], "student_override")

        p3 = self.client.get("/api/operations/preview/910003?term=Spring&year=2026", headers=editor_hdr).json()
        self.assertEqual(p3["price_per_hr"], 4200.0)
        self.assertEqual(p3["rate_source"], "student_fallback")

        p4 = self.client.get("/api/operations/preview/910004?term=Spring&year=2026", headers=editor_hdr).json()
        self.assertEqual(p4["price_per_hr"], 0.0)
        self.assertEqual(p4["rate_source"], "missing")

        r_fail_inv = self.client.post(
            "/api/operations/transaction",
            headers=editor_hdr,
            json={
                "action_type": "Invoice",
                "student_id": 910004,
                "date": "2026-03-01",
                "term": "Spring",
                "year": 2026,
                "reg_hours": 12,
                "description": "Test missing rate",
            },
        )
        self.assertEqual(r_fail_inv.status_code, 400)

        r_ok_inv = self.client.post(
            "/api/operations/transaction",
            headers=editor_hdr,
            json={
                "action_type": "Invoice",
                "student_id": 910001,
                "date": "2026-03-01",
                "term": "Spring",
                "year": 2026,
                "reg_hours": 10,
                "description": "Manual policy invoice",
            },
        )
        self.assertEqual(r_ok_inv.status_code, 200, r_ok_inv.content)
        hrs, billed, _ = self._ledger_totals(910001, "Spring", 2026)
        self.assertEqual(hrs, 10.0)
        self.assertEqual(billed, 50000.0)

    def test_03_billing_hours_recalculation_and_scholarship_deltas(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2025/2026",
                "items": [
                    {"college": "ENG", "level": "UG", "price_per_hr": 5000.0},
                    {"college": "ENG", "level": "PG", "price_per_hr": 7000.0},
                ],
            },
        )

        # Create two students:
        # 920001: ENG UG with 20% + 10% scholarships (= 30% total)
        # 920002: ENG PG with 60% + 50% scholarships (capped at 100%)
        with SessionLocal() as db:
            merit_id = db.query(ScholarshipType.id).filter_by(name="Merit Scholarship").scalar()
            sibling_id = db.query(ScholarshipType.id).filter_by(name="Sibling Discount").scalar()
            grant_id = db.query(ScholarshipType.id).filter_by(name="Full Grant").scalar()
            db.add_all([
                Student(id=920001, name="Stacking UG", college="ENG", level="UG", price_per_hr=1000.0),
                Student(id=920002, name="Capped PG", college="ENG", level="PG", price_per_hr=1000.0),
            ])
            db.flush()
            db.add_all([
                StudentScholarship(student_id=920001, scholarship_type_id=merit_id, percentage=20.0, term="Spring", academic_year=2026, is_active=True),
                StudentScholarship(student_id=920001, scholarship_type_id=sibling_id, percentage=10.0, term="Spring", academic_year=2026, is_active=True),
                StudentScholarship(student_id=920002, scholarship_type_id=grant_id, percentage=60.0, term="Spring", academic_year=2026, is_active=True),
                StudentScholarship(student_id=920002, scholarship_type_id=merit_id, percentage=50.0, term="Spring", academic_year=2026, is_active=True),
            ])
            db.commit()

        def upload_hours(rows: list[dict]):
            return self.client.post(
                "/api/bulk/upload",
                headers=editor_hdr,
                data={"b_type": "Bulk Invoices (Tuition)", "use_active_period": "true"},
                files={
                    "file": (
                        "hours.xlsx",
                        _excel_bytes(rows),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

        # 1) Initial billing upload: 15 CH for UG (75,000 EGP, 30% = 22,500), 10 CH for PG (70,000 EGP, 100% = 70,000)
        r1 = upload_hours([
            {"ID": 920001, "Hours": 15, "Date": "2026-03-10"},
            {"ID": 920002, "Hours": 10, "Date": "2026-03-10"},
        ])
        self.assertEqual(r1.status_code, 200, r1.content)
        j1 = r1.json()
        self.assertEqual(j1["invoiced_count"], 2)
        self.assertEqual(j1["recalculated_count"], 0)
        self.assertEqual(j1["scholarship_adjustments_count"], 4)

        self.assertEqual(self._ledger_totals(920001, "Spring", 2026), (15.0, 75000.0, 22500.0))
        self.assertEqual(self._ledger_totals(920002, "Spring", 2026), (10.0, 70000.0, 70000.0))

        # 2) Idempotent re-upload of identical hours
        r2 = upload_hours([
            {"ID": 920001, "Hours": 15, "Date": "2026-03-11"},
            {"ID": 920002, "Hours": 10, "Date": "2026-03-11"},
        ])
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["unchanged_count"], 2)
        self.assertEqual(r2.json()["recalculated_count"], 0)
        self.assertEqual(r2.json()["scholarship_adjustments_count"], 0)

        # 3) Add hours: UG 15 -> 18 CH (+3 CH = +15,000; 30% discount -> 27,000)
        r3 = upload_hours([{"ID": 920001, "Hours": 18, "Date": "2026-03-15"}])
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.json()["recalculated_count"], 1)
        self.assertEqual(r3.json()["scholarship_adjustments_count"], 2)
        self.assertEqual(self._ledger_totals(920001, "Spring", 2026), (18.0, 90000.0, 27000.0))

        # 4) Drop hours: UG 18 -> 12 CH (-6 CH = -30,000; 30% discount -> 18,000)
        r4 = upload_hours([{"ID": 920001, "Hours": 12, "Date": "2026-03-20"}])
        self.assertEqual(r4.status_code, 200)
        self.assertEqual(r4.json()["recalculated_count"], 1)
        self.assertEqual(self._ledger_totals(920001, "Spring", 2026), (12.0, 60000.0, 18000.0))

        # 5) Policy rate change for ENG UG from 5000 -> 5500 + Recalculate Term (Admin only)
        r_upd_forbid = self.client.put(
            "/api/policies/pricing",
            headers=editor_hdr,
            json={"academic_year": "2025/2026", "items": [{"college": "ENG", "level": "UG", "price_per_hr": 5500.0}]},
        )
        self.assertEqual(r_upd_forbid.status_code, 403)

        r_copy_forbid = self.client.post(
            "/api/policies/pricing/copy",
            headers=editor_hdr,
            json={"source_year": "2025/2026", "target_year": "2027/2028", "percent_change": 0.0, "overwrite": True},
        )
        self.assertEqual(r_copy_forbid.status_code, 403)

        r_recalc_forbid = self.client.post(
            "/api/policies/pricing/recalculate-term",
            headers=editor_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.assertEqual(r_recalc_forbid.status_code, 403)

        r_upd_pol = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2025/2026",
                "items": [{"college": "ENG", "level": "UG", "price_per_hr": 5500.0}],
            },
        )
        self.assertEqual(r_upd_pol.status_code, 200)

        r_recalc = self.client.post(
            "/api/policies/pricing/recalculate-term",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.assertEqual(r_recalc.status_code, 200, r_recalc.content)
        # 12 CH * 5500 = 66,000; 30% discount = 19,800
        self.assertEqual(self._ledger_totals(920001, "Spring", 2026), (12.0, 66000.0, 19800.0))
        # PG unchanged (70,000)
        self.assertEqual(self._ledger_totals(920002, "Spring", 2026), (10.0, 70000.0, 70000.0))

        # 6) Drop to 0 hours -> full tuition & scholarship reversal
        r5 = upload_hours([{"ID": 920001, "Hours": 0, "Date": "2026-03-25"}])
        self.assertEqual(r5.status_code, 200)
        self.assertEqual(self._ledger_totals(920001, "Spring", 2026), (0.0, 0.0, 0.0))

    def test_04_egyptian_usd_and_pg_remedial_billing(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )

        # EMBA PG rates: 3500 EGP regular, 3000 EGP remedial; 250 USD regular, 200 USD remedial
        r_save = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2025/2026",
                "items": [{
                    "college": "BBA",
                    "level": "PG",
                    "price_per_hr": 3500.0,
                    "remedial_price_per_hr": 3000.0,
                    "price_per_hr_usd": 250.0,
                    "remedial_price_per_hr_usd": 200.0,
                    "notes": "EMBA regular + remedial EGP/USD",
                }],
            },
        )
        self.assertEqual(r_save.status_code, 200, r_save.content)

        # Verify template contains Remedial_Hours
        r_tpl = self.client.get("/api/bulk/template/Bulk Invoices (Tuition)", headers=editor_hdr)
        self.assertEqual(r_tpl.status_code, 200)
        tpl_df = pd.read_excel(io.BytesIO(r_tpl.content))
        self.assertIn("Hours", tpl_df.columns)
        self.assertIn("Remedial_Hours", tpl_df.columns)

        with SessionLocal() as db:
            db.add_all([
                Student(id=930001, name="EMBA Egyptian", college="BBA", level="PG", nationality="Egyptian", price_per_hr=0.0),
                Student(id=930002, name="EMBA International", college="BBA", level="PG", nationality="Saudi", price_per_hr=0.0),
            ])
            db.commit()

        def upload_hours(rows: list[dict]):
            return self.client.post(
                "/api/bulk/upload",
                headers=editor_hdr,
                data={"b_type": "Bulk Invoices (Tuition)", "use_active_period": "true"},
                files={
                    "file": (
                        "emba_hours.xlsx",
                        _excel_bytes(rows),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

        # 1) Upload 9 regular + 6 remedial CH for both students
        r1 = upload_hours([
            {"ID": 930001, "Hours": 9, "Remedial_Hours": 6, "Date": "2026-03-10"},
            {"ID": 930002, "Hours": 9, "Remedial_Hours": 6, "Date": "2026-03-10"},
        ])
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(r1.json()["invoiced_count"], 2)
        # Egyptian: 9*3500 + 6*3000 = 31500 + 18000 = 49500 EGP
        self.assertEqual(self._ledger_totals(930001, "Spring", 2026), (15.0, 49500.0, 0.0))
        # Non-Egyptian: 9*250 + 6*200 = 2250 + 1200 = 3450 USD
        self.assertEqual(self._ledger_totals(930002, "Spring", 2026), (15.0, 3450.0, 0.0))

        # 2) Drop 1 remedial course (6 -> 3 remedial CH): -9000 EGP / -600 USD
        r2 = upload_hours([
            {"ID": 930001, "Hours": 9, "Remedial_Hours": 3, "Date": "2026-03-15"},
            {"ID": 930002, "Hours": 9, "Remedial_Hours": 3, "Date": "2026-03-15"},
        ])
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.json()["recalculated_count"], 2)
        self.assertEqual(self._ledger_totals(930001, "Spring", 2026), (12.0, 40500.0, 0.0))
        self.assertEqual(self._ledger_totals(930002, "Spring", 2026), (12.0, 2850.0, 0.0))

        # 3) Admin updates remedial EGP 3000 -> 3100 and remedial USD 200 -> 210, then Recalculates Term
        r_upd = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2025/2026",
                "items": [{
                    "college": "BBA",
                    "level": "PG",
                    "remedial_price_per_hr": 3100.0,
                    "remedial_price_per_hr_usd": 210.0,
                }],
            },
        )
        self.assertEqual(r_upd.status_code, 200)
        r_rec = self.client.post(
            "/api/policies/pricing/recalculate-term",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.assertEqual(r_rec.status_code, 200, r_rec.content)
        # Egyptian: 9*3500 + 3*3100 = 31500 + 9300 = 40800 EGP
        self.assertEqual(self._ledger_totals(930001, "Spring", 2026), (12.0, 40800.0, 0.0))
        # Non-Egyptian: 9*250 + 3*210 = 2250 + 630 = 2880 USD
        self.assertEqual(self._ledger_totals(930002, "Spring", 2026), (12.0, 2880.0, 0.0))

    def test_05_usd_exchange_rate_reporting_and_dashboard_conversion(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        # Non-admin cannot change USD rate; invalid <= 0 rejected
        self.assertEqual(
            self.client.put("/api/lookups/usd-rate", headers=editor_hdr, json={"usd_to_egp": 52.0}).status_code,
            403,
        )
        self.assertEqual(
            self.client.put("/api/lookups/usd-rate", headers=admin_hdr, json={"usd_to_egp": 0}).status_code,
            400,
        )

        r_set_fx = self.client.put("/api/lookups/usd-rate", headers=admin_hdr, json={"usd_to_egp": 50.0})
        self.assertEqual(r_set_fx.status_code, 200, r_set_fx.content)
        self.assertEqual(r_set_fx.json()["usd_to_egp"], 50.0)
        self.assertEqual(self.client.get("/api/lookups/", headers=editor_hdr).json()["usd_to_egp"], 50.0)

        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2025/2026", "term": "Spring"},
        )
        self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2025/2026",
                "items": [{
                    "college": "MOT",
                    "level": "PG",
                    "price_per_hr": 4000.0,
                    "price_per_hr_usd": 240.0,
                }],
            },
        )

        with SessionLocal() as db:
            db.add_all([
                Student(id=940001, name="FX Egyptian", college="MOT", level="PG", nationality="Egyptian", price_per_hr=0.0),
                Student(id=940002, name="FX International", college="MOT", level="PG", nationality="Jordanian", price_per_hr=0.0),
            ])
            db.commit()

        # Invoice 10 CH each -> 40,000 EGP and 2,400 USD
        r_inv = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Bulk Invoices (Tuition)", "use_active_period": "true"},
            files={"file": ("fx_inv.xlsx", _excel_bytes([
                {"ID": 940001, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-03-10"},
                {"ID": 940002, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-03-10"},
            ]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        self.assertEqual(r_inv.status_code, 200, r_inv.content)

        # Payments: 10,000 EGP for Egyptian, 1,000 USD for Non-Egyptian
        for sid, amt, ref in ((940001, 10000.0, "FX-PAY-EG"), (940002, 1000.0, "FX-PAY-USD")):
            r_pay = self.client.post(
                "/api/operations/transaction",
                headers=editor_hdr,
                json={
                    "action_type": "Payment Receipt",
                    "student_id": sid,
                    "date": "2026-03-12",
                    "term": "Spring",
                    "year": 2026,
                    "bank_name": "CIB",
                    "bank_ref": ref,
                    "amount_paid": amt,
                    "currency": "USD" if sid == 940002 else "EGP",
                },
            )
            self.assertEqual(r_pay.status_code, 200, r_pay.content)

        # 1) Verify Accounting Summary report EGP conversions
        r_rep = self.client.get(
            "/api/reports/generate?format=Accounting Summary&colleges=MOT&terms=Spring&years=2026",
            headers=editor_hdr,
        )
        self.assertEqual(r_rep.status_code, 200, r_rep.content)
        rep = r_rep.json()
        self.assertEqual(rep["usd_to_egp"], 50.0)
        by_id = {row["ID"]: row for row in rep["data"] if row.get("ID") != ""}
        eg = by_id[940001]
        intl = by_id[940002]

        self.assertEqual(eg["Currency"], "EGP")
        self.assertEqual(eg["FX Rate"], 1.0)
        self.assertEqual(eg["Tuition Billed (EGP)"], 40000.0)
        self.assertEqual(eg["Payments (EGP)"], 10000.0)
        self.assertEqual(eg["Balance (EGP)"], 30000.0)

        self.assertEqual(intl["Currency"], "USD")
        self.assertEqual(intl["FX Rate"], 50.0)
        self.assertEqual(intl["Tuition Billed"], 2400.0)
        self.assertEqual(intl["Tuition Billed (EGP)"], 120000.0)
        self.assertEqual(intl["Payments"], 1000.0)
        self.assertEqual(intl["Payments (EGP)"], 50000.0)
        self.assertEqual(intl["Balance"], 1400.0)
        self.assertEqual(intl["Balance (EGP)"], 70000.0)

        # Mixed EGP/USD rows: only the (EGP) columns are totalled.
        total_row = next(r for r in rep["data"] if str(r.get("Student Name") or "").startswith("TOTAL"))
        self.assertEqual(total_row["Tuition Billed"], "")
        self.assertEqual(total_row["Tuition Billed (EGP)"], 160000.0)
        self.assertEqual(total_row["Payments (EGP)"], 60000.0)
        self.assertEqual(total_row["Balance (EGP)"], 100000.0)

        # 2) Verify Executive Dashboard metrics apply USD -> EGP conversion
        r_dash = self.client.get("/api/dashboard/metrics?term=Spring&year=2026&college=MOT", headers=editor_hdr)
        self.assertEqual(r_dash.status_code, 200, r_dash.content)
        dash = r_dash.json()
        self.assertEqual(dash["usd_to_egp"], 50.0)
        self.assertEqual(dash["metrics"]["gross_billed"], 160000.0)
        self.assertEqual(dash["metrics"]["total_payments"], 60000.0)
        self.assertEqual(dash["metrics"]["net_balance"], 100000.0)

    def test_06_ug_cohort_pricing_resolution_and_billing(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2026/2027", "term": "Fall"},
        )

        # Verify GET /api/policies/pricing returns default cohorts for 2026/2027
        r_get = self.client.get("/api/policies/pricing?academic_year=2026/2027", headers=editor_hdr)
        self.assertEqual(r_get.status_code, 200, r_get.content)
        self.assertEqual(r_get.json()["cohorts"], ["2026", "2025", "2024", "2023", "<2023", "ALL"])

        # Save distinct UG cohort rates for ENG in 2026/2027
        r_save = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2026/2027",
                "items": [
                    {"college": "ENG", "level": "UG", "cohort": "2026", "price_per_hr": 6000.0, "price_per_hr_usd": 300.0},
                    {"college": "ENG", "level": "UG", "cohort": "2025", "price_per_hr": 5500.0},
                    {"college": "ENG", "level": "UG", "cohort": "2024", "price_per_hr": 5000.0},
                    {"college": "ENG", "level": "UG", "cohort": "2023", "price_per_hr": 4500.0},
                    {"college": "ENG", "level": "UG", "cohort": "<2023", "price_per_hr": 4000.0},
                ],
            },
        )
        self.assertEqual(r_save.status_code, 200, r_save.content)
        self.assertEqual(r_save.json()["saved_count"], 5)

        with SessionLocal() as db:
            db.add_all([
                Student(id=950001, name="Cohort 2026 EG", college="ENG", level="UG", nationality="Egyptian", admit_year=2026, price_per_hr=0.0),
                Student(id=950002, name="Cohort 2026 USD", college="ENG", level="UG", nationality="Saudi", admit_year=2026, price_per_hr=0.0),
                Student(id=950003, name="Cohort 2024 EG", college="ENG", level="UG", nationality="Egyptian", admit_year=2024, price_per_hr=0.0),
                Student(id=950004, name="Cohort 2021 EG", college="ENG", level="UG", nationality="Egyptian", admit_year=2021, price_per_hr=0.0),
                Student(id=950005, name="Cohort 2020 EG", college="ENG", level="UG", nationality="Egyptian", admit_year=2020, price_per_hr=0.0),
            ])
            db.commit()

        r_up = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Bulk Invoices (Tuition)", "use_active_period": "true"},
            files={"file": ("cohorts.xlsx", _excel_bytes([
                {"ID": 950001, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-09-15"},
                {"ID": 950002, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-09-15"},
                {"ID": 950003, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-09-15"},
                {"ID": 950004, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-09-15"},
                {"ID": 950005, "Hours": 10, "Remedial_Hours": 0, "Date": "2026-09-15"},
            ]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        self.assertEqual(r_up.status_code, 200, r_up.content)
        self.assertEqual(r_up.json()["invoiced_count"], 5)

        self.assertEqual(self._ledger_totals(950001, "Fall", 2026), (10.0, 60000.0, 0.0))
        self.assertEqual(self._ledger_totals(950002, "Fall", 2026), (10.0, 3000.0, 0.0))
        self.assertEqual(self._ledger_totals(950003, "Fall", 2026), (10.0, 50000.0, 0.0))
        self.assertEqual(self._ledger_totals(950004, "Fall", 2026), (10.0, 40000.0, 0.0))
        self.assertEqual(self._ledger_totals(950005, "Fall", 2026), (10.0, 40000.0, 0.0))

        # Update only <2023 rate (4000 -> 4200) and recalculate Fall 2026
        r_upd = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2026/2027",
                "items": [{"college": "ENG", "level": "UG", "cohort": "<2023", "price_per_hr": 4200.0}],
            },
        )
        self.assertEqual(r_upd.status_code, 200)

        r_rec = self.client.post(
            "/api/policies/pricing/recalculate-term",
            headers=admin_hdr,
            json={"academic_year": "2026/2027", "term": "Fall"},
        )
        self.assertEqual(r_rec.status_code, 200, r_rec.content)
        self.assertEqual(self._ledger_totals(950001, "Fall", 2026), (10.0, 60000.0, 0.0))
        self.assertEqual(self._ledger_totals(950003, "Fall", 2026), (10.0, 50000.0, 0.0))
        self.assertEqual(self._ledger_totals(950004, "Fall", 2026), (10.0, 42000.0, 0.0))
        self.assertEqual(self._ledger_totals(950005, "Fall", 2026), (10.0, 42000.0, 0.0))

    def test_07_infer_admit_year_from_student_id(self):
        self.assertEqual(infer_admit_year_from_student_id("001710367"), 2017)
        self.assertEqual(infer_admit_year_from_student_id("072052"), 2007)
        self.assertEqual(infer_admit_year_from_student_id("72052"), 2007)
        self.assertEqual(infer_admit_year_from_student_id("081006"), 2008)
        self.assertEqual(infer_admit_year_from_student_id("091076"), 2009)
        self.assertEqual(infer_admit_year_from_student_id("241001111"), 2024)
        self.assertEqual(infer_admit_year_from_student_id("26100123"), 2026)
        self.assertIsNone(infer_admit_year_from_student_id("910001"))

        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2026/2027", "term": "Fall"},
        )
        self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2026/2027",
                "items": [
                    {"college": "ENG", "level": "UG", "cohort": "2024", "price_per_hr": 5000.0},
                    {"college": "ENG", "level": "UG", "cohort": "<2023", "price_per_hr": 4100.0},
                ],
            },
        )

        # Register 24100999 with NO admit_year -> automatically inferred as 2024
        r_reg = self.client.post(
            "/api/registration/",
            headers=editor_hdr,
            json={
                "id": 24100999,
                "name": "Auto Cohort 2024",
                "level": "UG",
                "college": "ENG",
                "nationality": "Egyptian",
            },
        )
        self.assertEqual(r_reg.status_code, 200, r_reg.content)
        with SessionLocal() as db:
            st = db.get(Student, 24100999)
            self.assertEqual(st.admit_year, 2024)
            # Also seed an older student 19100888 with admit_year=None (e.g. legacy row)
            db.add(Student(id=19100888, name="Legacy Null Admit", college="ENG", level="UG", nationality="Egyptian", admit_year=None, price_per_hr=0.0))
            db.commit()

        p_new = self.client.get("/api/operations/preview/24100999?term=Fall&year=2026", headers=editor_hdr).json()
        self.assertEqual(p_new["price_per_hr"], 5000.0)

        p_old = self.client.get("/api/operations/preview/19100888?term=Fall&year=2026", headers=editor_hdr).json()
        self.assertEqual(p_old["price_per_hr"], 4100.0)

    def test_08_other_fees_payment_auto_creates_matching_invoice(self):
        self.assertTrue(is_other_fees_mapping("Other Fees"))
        self.assertTrue(is_other_fees_mapping("Other fees"))
        self.assertTrue(is_other_fees_mapping("other_fee"))
        self.assertFalse(is_other_fees_mapping("Tuition"))

        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        with SessionLocal() as db:
            db.add_all([
                Student(id=960001, name="Bus Fee Student", college="ENG", level="UG", nationality="Egyptian", price_per_hr=0.0),
                Student(id=960002, name="Tuition Pay Student", college="ENG", level="UG", nationality="Egyptian", price_per_hr=0.0),
            ])
            db.commit()

        # 1) Bulk Payments upload with one Other Fees row + one Tuition row
        r_bulk = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Bulk Payments", "use_active_period": "true"},
            files={"file": ("payments.xlsx", _excel_bytes([
                {
                    "ID": 960001,
                    "Bank Name": "Fawry",
                    "Bank Ref": "FWY-9601",
                    "Amount": 2500.0,
                    "Mapping": "Other Fees",
                    "Item Name": "Bus Subscription",
                    "Date": "2026-09-15",
                    "Term": "Fall",
                    "Year": 2026,
                },
                {
                    "ID": 960002,
                    "Bank Name": "CIB",
                    "Bank Ref": "CIB-9602",
                    "Amount": 10000.0,
                    "Mapping": "Tuition",
                    "Item Name": "Tuition Fees",
                    "Date": "2026-09-15",
                    "Term": "Fall",
                    "Year": 2026,
                },
            ]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        self.assertEqual(r_bulk.status_code, 200, r_bulk.content)
        jb = r_bulk.json()
        self.assertEqual(jb["success_count"], 2)
        self.assertEqual(jb["auto_other_fees_count"], 1)

        with SessionLocal() as db:
            txs_1 = db.query(Transaction).filter_by(student_id=960001).all()
            self.assertEqual(len(txs_1), 2)
            fee_tx = next(t for t in txs_1 if t.transaction_type == "Bulk Other Fees")
            pay_tx = next(t for t in txs_1 if t.transaction_type == "Bulk Payments")
            self.assertEqual(fee_tx.debit, 2500.0)
            self.assertEqual(fee_tx.credit, 0.0)
            self.assertEqual(fee_tx.description, "Bus Subscription")
            self.assertEqual(pay_tx.credit, 2500.0)
            self.assertAlmostEqual(sum(t.debit - t.credit for t in txs_1), 0.0)

            txs_2 = db.query(Transaction).filter_by(student_id=960002).all()
            self.assertEqual(len(txs_2), 1)
            self.assertEqual(txs_2[0].transaction_type, "Bulk Payments")
            self.assertAlmostEqual(sum(t.debit - t.credit for t in txs_2), -10000.0)

        # 2) Fawry Live Sync post with mapping="Other fees"
        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            """
            INSERT OR IGNORE INTO student_master (student_id, full_name, college)
            VALUES (?, ?, ?)
            """,
            ["960003", "Sync Fee Student", "BBA"],
        )
        fawry_backend.execute_write(
            """
            INSERT INTO transactions (
                reference_number, payment_date, student_id, total_amount, net_amount,
                payment_status, item_name, item_price, mapping, bank, id_status, is_settled
            ) VALUES (
                ?, ?, ?, ?, ?, 'PAID', ?, ?, ?, ?, 'Valid', 1
            )
            """,
            ["FWY-AUTO-9603", "2026-09-20", "960003", 600.0, 600.0, "Transcript Issuance Fee", 600.0, "Other fees", "Fawry"],
        )
        fawry_bridge.invalidate_student_cache()

        r_prev = self.client.get(
            "/api/fawry-sync/preview?mapping=Other%20Fees&settled_only=true",
            headers=editor_hdr,
        )
        self.assertEqual(r_prev.status_code, 200, r_prev.content)
        refs = [p["reference_number"] for p in r_prev.json()["pending"]]
        self.assertIn("FWY-AUTO-9603", refs)

        r_sync = self.client.post(
            "/api/fawry-sync/post",
            headers=admin_hdr,
            json={"term": "Fall", "year": 2026, "reference_numbers": ["FWY-AUTO-9603"]},
        )
        self.assertEqual(r_sync.status_code, 200, r_sync.content)
        js = r_sync.json()
        self.assertEqual(js["posted_count"], 1)
        self.assertEqual(js["auto_other_fees_count"], 1)

        with SessionLocal() as db:
            # Only the fee CHARGE is an A/R ledger row; the payment stays in Fawry
            # and A/R keeps a link (term/year/currency) to it.
            txs_3 = db.query(Transaction).filter_by(student_id=960003).all()
            self.assertEqual(len(txs_3), 1)
            fee_3 = txs_3[0]
            self.assertEqual(fee_3.transaction_type, "Other Fees")
            self.assertEqual(fee_3.debit, 600.0)
            self.assertEqual(fee_3.description, "Transcript Issuance Fee")
            link_3 = db.query(PaymentLink).filter_by(student_id=960003).one()
            self.assertEqual(link_3.fawry_ref, "FWY-AUTO-9603")
            self.assertEqual(link_3.fee_invoice_ref, fee_3.reference_no)
            self.assertEqual(link_3.batch_id, fee_3.batch_id)
            self.assertEqual((link_3.term, link_3.academic_year, link_3.currency), ("Fall", 2026, "EGP"))

        stmt_3 = self.client.get("/api/statement/search?sid=960003", headers=editor_hdr).json()
        types_3 = sorted(r["Type"] for r in stmt_3["transactions"])
        self.assertEqual(types_3, ["Other Fees", "Payment Receipt"])
        pay_row = next(r for r in stmt_3["transactions"] if r["Type"] == "Payment Receipt")
        self.assertEqual(pay_row["Credit"], 600.0)
        self.assertTrue(pay_row["Description"].lower().startswith("other fees | bank: "), pay_row["Description"])
        self.assertEqual(stmt_3["currency_totals"], [
            {"currency": "EGP", "total_debit": 600.0, "total_credit": 600.0, "net_balance": 0.0}
        ])
        self.assertEqual(stmt_3["total_count"], 2)

        # Search by the payment's A/R reference finds the linked payment (and its student).
        stmt_ref = self.client.get(
            f"/api/statement/search?sys={pay_row['Ref No']}", headers=editor_hdr
        ).json()
        self.assertEqual([r["Ref No"] for r in stmt_ref["transactions"]], [pay_row["Ref No"]])
        self.assertEqual(stmt_ref["transactions"][0]["Student ID"], 960003)
        self.assertEqual(
            self.client.get("/api/statement/excel?sid=960003", headers=editor_hdr).status_code, 200
        )

        # Batch Management lists the linked payment batch with its live Fawry amount.
        batches = self.client.get("/api/batches/active", headers=admin_hdr).json()
        pay_batch = next(b for b in batches if b["batch_id"] == link_3.batch_id and b["type"] == "Payment Receipt")
        self.assertEqual((pay_batch["records"], pay_batch["total_credit"]), (1, 600.0))

    def test_09_department_to_system_code_translation(self):
        # 1) All 57 departments from the university mapping CSV + short-name aliases
        csv_mappings = [
            ("Engineering and Applied Sciences", "ENG"),
            ("Business Administration", "BBA"),
            ("Management of Technology", "MOT"),
            ("Information Technology and Computer Scie", "IT_CS"),
            ("Biotechnology", "BIO_TECH"),
            ("MENG-Thermal Science and Energy", "ENG"),
            ("Biomedical Informatics", "IT_CS"),
            ("Architecture and Urban Design", "ENG"),
            ("Electronics & Computer Engineering-ECE", "ENG"),
            ("Civil & Infrastructure Engineering & Mgt", "ENG"),
            ("MENG- Mechatronics", "ENG"),
            ("Computer Science", "IT_CS"),
            ("Artificial Intelligence", "IT_CS"),
            ("Management of Technology Diploma", "MOT"),
            ("Informatics", "IT_CS"),
            ("Exec Master of Business Administration", "BBA"),
            ("Industrial Engineering", "ENG"),
            ("Information Security", "IT_CS"),
            ("BioInformatics Professional Diploma", "IT_CS"),
            ("Biotechnology-Applied", "BIO_TECH"),
            ("BBA-Management&Entrepreneurship20", "BBA"),
            ("MSD Master of Engineering", "ENG"),
            ("Software Engineering", "IT_CS"),
            ("Electronics & Computer Engineering-CE", "ENG"),
            ("Big Data and Data Science Professiona", "IT_CS"),
            ("Master of Science in Banking & Finance", "BBA"),
            ("Mechatronics Engineering", "ENG"),
            ("Microelectronic System Design-MSc", "ENG"),
            ("Ph.D:Software Engineering", "IT_CS"),
            ("Ph.D:InformationSecurity", "IT_CS"),
            ("Ph.D:Informatics", "IT_CS"),
            ("Information Security Professional Diplom", "IT_CS"),
            ("Fintech Diploma", "BBA"),
            ("Executive Education", "EXEC"),
            ("Electronics&ComputerEngineering-23", "ENG"),
            ("MechanicalEngineering-23", "ENG"),
            ("Business and Big Data Analytics Diploma", "IT_CS"),
            ("MOT Diploma Wastewater Treatment Tech.", "MOT"),
            ("Food Safety Management Prof. Diploma", "BIO_TECH"),
            ("Computational Drug Discovery&Development", "IT_CS"),
            ("Architecture&UrbanDesign-23", "ENG"),
            ("Management Of Technology-PhD", "MOT"),
            ("Civil&ConstructionEngineering-23", "ENG"),
            ("ECE-Electronics&CommunicationEngineeri23", "ENG"),
            ("ECE-ComputerEngineering-23", "ENG"),
            ("IndustrialEngineering-23", "ENG"),
            ("Professional Master in MOT", "MOT"),
            ("Informatics-Professional Master", "IT_CS"),
            ("Data and Environmental Engineering", "EEE"),
            ("Smart Energy Systems Engineering", "ENG"),
            ("Business Administration-20", "BBA"),
            ("Computer_Science-25", "IT_CS"),
            ("Artificial_Intelligence-25", "IT_CS"),
            ("CS-Cyber_Security-25", "IT_CS"),
            ("BBA-Integrated Marketing Communication20", "BBA"),
            ("Biomedical_Informatics-25", "IT_CS"),
            ("Graduate School of Education", "EDU"),
            # Short-name aliases
            ("ITCS", "IT_CS"),
            ("BIOTECH", "BIO_TECH"),
            ("EEE", "EEE"),
        ]
        for raw_dept, expected_code in csv_mappings:
            self.assertEqual(
                map_college_code(raw_dept, STANDARD_COLLEGE_CODES),
                expected_code,
                f"Failed mapping {raw_dept!r}",
            )

        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        # 2) Registration endpoint translates raw department names to canonical system codes
        r_reg1 = self.client.post(
            "/api/registration/",
            headers=editor_hdr,
            json={
                "id": 970001,
                "name": "Dept Register One",
                "level": "PG",
                "college": "Business and Big Data Analytics Diploma",
                "nationality": "Egyptian",
            },
        )
        self.assertEqual(r_reg1.status_code, 200, r_reg1.content)
        fs1 = fawry_bridge.get_student(970001, force_refresh=True)
        self.assertIsNotNone(fs1)
        self.assertEqual(fs1.college, "IT_CS")

        r_reg2 = self.client.post(
            "/api/registration/",
            headers=editor_hdr,
            json={
                "id": 970002,
                "name": "Dept Register Two",
                "level": "UG",
                "college": "Data and Environmental Engineering",
                "nationality": "Egyptian",
            },
        )
        self.assertEqual(r_reg2.status_code, 200, r_reg2.content)
        fs2 = fawry_bridge.get_student(970002, force_refresh=True)
        self.assertIsNotNone(fs2)
        self.assertEqual(fs2.college, "EEE")

        # 3) Explorer profile update translates raw department name before saving
        r_upd = self.client.put(
            "/api/explorer/profile/970001",
            headers=editor_hdr,
            json={
                "name": "Dept Register One",
                "college": "Computational Drug Discovery&Development",
                "level": "PG",
            },
        )
        self.assertEqual(r_upd.status_code, 200, r_upd.content)
        fs1_after = fawry_bridge.get_student(970001, force_refresh=True)
        self.assertEqual(fs1_after.college, "IT_CS")

        # 4) Admin fix endpoint translates legacy raw department names on Student rows
        with SessionLocal() as db:
            legacy = Student(
                id=970003,
                name="Legacy Dept Student",
                college="Electronics & Computer Engineering-ECE",
                level="UG",
                nationality="Egyptian",
            )
            db.add(legacy)
            db.commit()

        r_fix = self.client.post("/api/admin/fixes/college-names", headers=admin_hdr)
        self.assertEqual(r_fix.status_code, 200, r_fix.content)
        with SessionLocal() as db:
            fixed_st = db.get(Student, 970003)
            self.assertEqual(fixed_st.college, "ENG")

        # 5) Tuition rate resolution normalizes raw/alias college names to canonical system codes
        r_pol = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2026/2027",
                "items": [
                    {
                        "college": "ITCS",
                        "level": "PG",
                        "cohort": "ALL",
                        "price_per_hr": 4100.0,
                        "price_per_hr_usd": 220.0,
                    }
                ],
            },
        )
        self.assertEqual(r_pol.status_code, 200, r_pol.content)
        with SessionLocal() as db:
            pmap = load_policy_map_for_year(db, "2026/2027")
            dummy_raw = Student(
                id=2697004,
                name="Policy Alias Student",
                college="Computer Science",
                level="PG",
                nationality="Egyptian",
                admit_year=2026,
            )
            dummy_alias = Student(
                id=2697005,
                name="Policy Short Alias Student",
                college="ITCS",
                level="PG",
                nationality="Egyptian",
                admit_year=2026,
            )
            res_raw = resolve_student_tuition_rates(dummy_raw, "2026/2027", pmap)
            res_alias = resolve_student_tuition_rates(dummy_alias, "2026/2027", pmap)
            self.assertEqual(res_raw["regular_rate"], 4100.0)
            self.assertEqual(res_alias["regular_rate"], 4100.0)

    def test_10_infer_pg_ug_level_from_fawry_program(self):
        self.assertEqual(
            infer_student_level(None, "(PG) Graduate / Master / Exec Master of Business Administration"),
            "PG",
        )
        self.assertEqual(
            infer_student_level(None, "(UG) Undergraduate / Business Administration"),
            "UG",
        )
        self.assertEqual(infer_student_level(None, "Exec Master of Business Administration"), "PG")
        self.assertEqual(infer_student_level(None, "Ph.D:Software Engineering"), "PG")
        self.assertEqual(infer_student_level(None, "Bachelor of Science in Computer Science"), "UG")
        # The (PG)/(UG) tag in Student Payments' program is the shared source of the
        # level, so it beats A/R's stored copy (both apps must show the same level).
        self.assertEqual(
            infer_student_level("UG", "(PG) Graduate / Master / Exec Master of Business Administration"),
            "PG",
        )
        # A stored level still applies when the program has no tag.
        self.assertEqual(infer_student_level("UG", "Business Administration"), "UG")

        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        r_act = self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2026/2027", "term": "Fall"},
        )
        self.assertEqual(r_act.status_code, 200, r_act.content)

        # Configure ONLY a PG policy for BBA (no UG policy for BBA in this test check)
        # First clear any BBA policies for 2026/2027 in DB so we prove it truly resolves PG and NOT UG
        from models import TuitionPricePolicy
        with SessionLocal() as db:
            db.query(TuitionPricePolicy).filter_by(academic_year="2026/2027", college="BBA").delete()
            db.commit()

        r_pol = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2026/2027",
                "items": [
                    {
                        "college": "BBA",
                        "level": "PG",
                        "cohort": "ALL",
                        "price_per_hr": 3500.0,
                        "price_per_hr_usd": 250.0,
                    }
                ],
            },
        )
        self.assertEqual(r_pol.status_code, 200, r_pol.content)

        # Seed Fawry Master student with NO local Student row and a PG program string
        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            """
            INSERT OR REPLACE INTO student_master (student_id, full_name, college, program)
            VALUES (?, ?, ?, ?)
            """,
            [
                "232000016",
                "Yomna Ragab Abdo Ahmad",
                "BBA",
                "(PG) Graduate / Master / Exec Master of Business Administration",
            ],
        )
        fawry_bridge.invalidate_student_cache()

        # 1) Explorer profile shows inferred level PG and effective PG rate 3500
        r_prof = self.client.get("/api/explorer/profile/232000016", headers=editor_hdr)
        self.assertEqual(r_prof.status_code, 200, r_prof.content)
        prof = r_prof.json()
        self.assertEqual(prof["student"]["level"], "PG")
        self.assertEqual(prof["student"]["effective_rate"], 3500.0)

        # Updating nationality to Non-Egyptian via Explorer switches rate to USD (250.0)
        r_nat = self.client.put(
            "/api/explorer/profile/232000016",
            headers=editor_hdr,
            json={
                "name": "Yomna Ragab Abdo Ahmad",
                "college": "BBA",
                "level": "PG",
                "nationality": "Non-Egyptian",
                "admit_year": 2023,
            },
        )
        self.assertEqual(r_nat.status_code, 200, r_nat.content)
        r_prof_usd = self.client.get("/api/explorer/profile/232000016", headers=editor_hdr)
        self.assertEqual(r_prof_usd.status_code, 200, r_prof_usd.content)
        self.assertEqual(r_prof_usd.json()["student"]["nationality"], "Non-Egyptian")
        self.assertEqual(r_prof_usd.json()["student"]["effective_rate"], 250.0)

        # Restore nationality to Egyptian for the remaining EGP billing checks
        r_nat_back = self.client.put(
            "/api/explorer/profile/232000016",
            headers=editor_hdr,
            json={
                "name": "Yomna Ragab Abdo Ahmad",
                "college": "BBA",
                "level": "PG",
                "nationality": "Egyptian",
            },
        )
        self.assertEqual(r_nat_back.status_code, 200, r_nat_back.content)

        # 2) Operations preview shows inferred level PG and PG rate 3500
        r_prev = self.client.get("/api/operations/preview/232000016?term=Fall&year=2026", headers=editor_hdr)
        self.assertEqual(r_prev.status_code, 200, r_prev.content)
        prev = r_prev.json()
        self.assertEqual(prev["level"], "PG")
        self.assertEqual(prev["price_per_hr"], 3500.0)

        # 3) Bulk Invoices (Tuition) upload bills 6 CH * 3500 = 21000 with 0 failed rows
        df = pd.DataFrame([
            {
                "ID": 232000016,
                "Hours": 6,
                "Remedial_Hours": 0,
                "Date": "2026-12-05",
                "Term": "Fall",
                "Year": 2026,
            }
        ])
        buf = io.BytesIO()
        df.to_excel(buf, index=False)
        buf.seek(0)
        r_up = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Bulk Invoices (Tuition)", "use_active_period": "false"},
            files={
                "file": (
                    "pg_tuition.xlsx",
                    buf.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(r_up.status_code, 200, r_up.content)
        res = r_up.json()
        self.assertEqual(res["failed_count"], 0, res.get("failed_rows"))
        self.assertEqual(res["success_count"], 1)

        with SessionLocal() as db:
            st = db.get(Student, 232000016)
            self.assertIsNotNone(st)
            self.assertEqual(st.level, "PG")
            tx = db.query(Transaction).filter_by(student_id=232000016, transaction_type="Bulk Invoices (Tuition)").first()
            self.assertIsNotNone(tx)
            self.assertAlmostEqual(tx.debit, 21000.0)

    def test_11_bulk_update_student_master_data(self):
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        r_tpl = self.client.get("/api/bulk/template/Update%20Student%20Master%20Data", headers=editor_hdr)
        self.assertEqual(r_tpl.status_code, 200, r_tpl.content)

        with SessionLocal() as db:
            db.add_all([
                Student(id=980001, name="Bulk Lvl One", college="BBA", level="UG", nationality="Egyptian", mobile="01011111111"),
                Student(id=980002, name="Bulk Lvl Two", college="ENG", level=None, nationality="Egyptian"),
                Student(id=980003, name="Bulk Lvl Three", college="ENG", level="PG", nationality="Egyptian"),
            ])
            db.commit()

        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college, mobile, program) VALUES (?, ?, ?, ?, ?)",
            ["980004", "Bulk Lvl Master Only", "BBA", "01099999999", ""],
        )
        fawry_bridge.invalidate_student_cache()

        # Partial bulk update: updates only non-empty columns provided (Level, Nationality, Mobile, Personal Email, College)
        df = pd.DataFrame([
            {"Student ID": 980001, "Level": "PG", "Nationality": "Non-Egyptian", "Mobile": "01222222222", "College": ""},
            {"Student ID": 980002, "Level": "(PG)", "Nationality": "", "Mobile": "", "College": "Computer Science"},
            {"Student ID": 980003, "Level": "UG", "Nationality": "", "Mobile": "01555555555", "College": ""},
            {"Student ID": 980004, "Level": "PG", "Nationality": "Non-Egyptian", "Mobile": "01088888888", "College": ""},
            {"Student ID": 980001, "Level": "BADLVL", "Nationality": "", "Mobile": "", "College": ""},
            {"Student ID": 980002, "Level": "", "Nationality": "", "Mobile": "", "College": ""},
            {"Student ID": 999999999, "Level": "PG", "Nationality": "", "Mobile": "", "College": ""},
        ])
        buf = io.BytesIO()
        df.to_excel(buf, index=False)
        buf.seek(0)

        r_up = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Update Student Master Data", "use_active_period": "true"},
            files={
                "file": (
                    "update_master.xlsx",
                    buf.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(r_up.status_code, 200, r_up.content)
        js = r_up.json()
        self.assertEqual(js["success_count"], 4)
        self.assertEqual(js["failed_count"], 3)

        # Backwards-compatible "Update Student Level" alias also works
        df_alias = pd.DataFrame([{"Student ID": 980003, "Level": "PG"}])
        buf_alias = io.BytesIO()
        df_alias.to_excel(buf_alias, index=False)
        buf_alias.seek(0)
        r_alias = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Update Student Level", "use_active_period": "true"},
            files={
                "file": (
                    "alias.xlsx",
                    buf_alias.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(r_alias.status_code, 200, r_alias.content)
        self.assertEqual(r_alias.json()["success_count"], 1)

        with SessionLocal() as db:
            self.assertEqual(db.query(Student).filter_by(id=980001).count(), 1)
            s1 = db.get(Student, 980001)
            self.assertEqual(s1.level, "PG")
            self.assertEqual(s1.nationality, "Non-Egyptian")
            s2 = db.get(Student, 980002)
            self.assertEqual(s2.level, "PG")
            self.assertEqual(s2.nationality, "Egyptian")
            s3 = db.get(Student, 980003)
            self.assertEqual(s3.level, "PG")
            s4 = db.get(Student, 980004)
            self.assertEqual(s4.level, "PG")
            self.assertEqual(s4.nationality, "Non-Egyptian")

        # Verify Fawry master received normalized identity fields while leaving full_name untouched
        fs2 = fawry_bridge.get_student(980002, force_refresh=True)
        if fs2:
            self.assertEqual(fs2.college, "IT_CS")
        fs4 = fawry_bridge.get_student(980004, force_refresh=True)
        self.assertIsNotNone(fs4)
        self.assertEqual(fs4.full_name, "Bulk Lvl Master Only")
        self.assertEqual(fs4.mobile, "01088888888")
        self.assertEqual(fs4.college, "BBA")

    def test_12_accounting_summary_price_and_remedial_columns(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2026/2027", "term": "Fall"},
        )
        r_pol = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2026/2027",
                "items": [
                    {
                        "college": "EEE",
                        "level": "UG",
                        "cohort": "ALL",
                        "price_per_hr": 4400.0,
                        "price_per_hr_usd": 220.0,
                    },
                    {
                        "college": "BIO_TECH",
                        "level": "PG",
                        "cohort": "ALL",
                        "price_per_hr": 3500.0,
                        "price_per_hr_usd": 250.0,
                        "remedial_price_per_hr": 3000.0,
                        "remedial_price_per_hr_usd": 200.0,
                    },
                ],
            },
        )
        self.assertEqual(r_pol.status_code, 200, r_pol.content)

        with SessionLocal() as db:
            db.add_all([
                Student(id=990001, name="No Remedial EEE", college="EEE", level="UG", nationality="Egyptian", price_per_hr=0.0),
                Student(id=990002, name="With Remedial PG", college="BIO_TECH", level="PG", nationality="Egyptian", price_per_hr=0.0),
                Student(id=990003, name="With Remedial NonEg PG", college="BIO_TECH", level="PG", nationality="Non-Egyptian", price_per_hr=0.0),
            ])
            db.commit()

        # Upload billing hours for all three students in Fall 2026
        df = pd.DataFrame([
            {"ID": 990001, "Hours": 5, "Remedial_Hours": 0, "Date": "2026-12-05", "Term": "Fall", "Year": 2026},
            {"ID": 990002, "Hours": 6, "Remedial_Hours": 3, "Date": "2026-12-05", "Term": "Fall", "Year": 2026},
            {"ID": 990003, "Hours": 6, "Remedial_Hours": 2, "Date": "2026-12-05", "Term": "Fall", "Year": 2026},
        ])
        buf = io.BytesIO()
        df.to_excel(buf, index=False)
        buf.seek(0)
        r_up = self.client.post(
            "/api/bulk/upload",
            headers=editor_hdr,
            data={"b_type": "Bulk Invoices (Tuition)", "use_active_period": "false"},
            files={
                "file": (
                    "report_remedial.xlsx",
                    buf.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(r_up.status_code, 200, r_up.content)
        self.assertEqual(r_up.json()["failed_count"], 0, r_up.json().get("failed_rows"))

        # 1) When filtered to a group with NO remedial hours, Price/Hr is populated and remedial columns stay hidden
        r_no_rem = self.client.get(
            "/api/reports/generate?format=Accounting Summary&colleges=EEE&terms=Fall&years=2026",
            headers=editor_hdr,
        )
        self.assertEqual(r_no_rem.status_code, 200, r_no_rem.content)
        rep_no = r_no_rem.json()
        self.assertNotIn("Remedial Price/Hr", rep_no["columns"])
        self.assertNotIn("Remedial Credit Hours", rep_no["columns"])
        row_eee = next(r for r in rep_no["data"] if r.get("ID") == 990001)
        self.assertEqual(row_eee["Price/Hr"], 4400.0)
        self.assertEqual(row_eee["Reg. Hours"], 5.0)
        self.assertEqual(row_eee["Tuition Billed"], 22000.0)

        # 2) When any student in the report has remedial hours, Remedial Price/Hr and Remedial Credit Hours are included
        r_rem = self.client.get(
            "/api/reports/generate?format=Accounting Summary&colleges=BIO_TECH&terms=Fall&years=2026",
            headers=editor_hdr,
        )
        self.assertEqual(r_rem.status_code, 200, r_rem.content)
        rep_rem = r_rem.json()
        self.assertIn("Remedial Price/Hr", rep_rem["columns"])
        self.assertIn("Remedial Credit Hours", rep_rem["columns"])
        by_id = {r["ID"]: r for r in rep_rem["data"] if r.get("ID") != ""}

        eg_rem = by_id[990002]
        self.assertEqual(eg_rem["Price/Hr"], 3500.0)
        self.assertEqual(eg_rem["Reg. Hours"], 6.0)
        self.assertEqual(eg_rem["Remedial Price/Hr"], 3000.0)
        self.assertEqual(eg_rem["Remedial Credit Hours"], 3.0)
        self.assertEqual(eg_rem["Tuition Billed"], 30000.0)

        intl_rem = by_id[990003]
        self.assertEqual(intl_rem["Currency"], "USD")
        self.assertEqual(intl_rem["Price/Hr"], 250.0)
        self.assertEqual(intl_rem["Reg. Hours"], 6.0)
        self.assertEqual(intl_rem["Remedial Price/Hr"], 200.0)
        self.assertEqual(intl_rem["Remedial Credit Hours"], 2.0)
        self.assertEqual(intl_rem["Tuition Billed"], 1900.0)

        # 3) Excel export endpoint succeeds with the same remedial columns
        r_xlsx = self.client.get(
            "/api/reports/excel?format=Accounting Summary&colleges=BIO_TECH&terms=Fall&years=2026",
            headers=editor_hdr,
        )
        self.assertEqual(r_xlsx.status_code, 200, r_xlsx.content)
        df_xlsx = pd.read_excel(io.BytesIO(r_xlsx.content))
        self.assertIn("Remedial Price/Hr", df_xlsx.columns)
        self.assertIn("Remedial Credit Hours", df_xlsx.columns)

    def test_13_transaction_currency_per_row(self):
        """Non-Egyptian: tuition + scholarships in USD, fees EGP, payments as stated;
        statement keeps separate balances per currency and clearance checks each."""
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")

        self.client.put("/api/lookups/usd-rate", headers=admin_hdr, json={"usd_to_egp": 50.0})
        self.client.put(
            "/api/lookups/active-period",
            headers=admin_hdr,
            json={"academic_year": "2027/2028", "term": "Fall"},
        )
        r_pol = self.client.put(
            "/api/policies/pricing",
            headers=admin_hdr,
            json={
                "academic_year": "2027/2028",
                "items": [{"college": "EEE", "level": "UG", "price_per_hr": 2000.0, "price_per_hr_usd": 100.0}],
            },
        )
        self.assertEqual(r_pol.status_code, 200, r_pol.content)

        sid = 991001
        with SessionLocal() as db:
            db.add(Student(id=sid, name="Currency Intl", college="EEE", level="UG", nationality="Jordanian", price_per_hr=0.0))
            db.commit()

        def upload(b_type, rows):
            r = self.client.post(
                "/api/bulk/upload",
                headers=editor_hdr,
                data={"b_type": b_type, "use_active_period": "true"},
                files={"file": ("cur.xlsx", _excel_bytes(rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()

        # 3 CH @ 100 USD -> 300 USD tuition
        upload("Bulk Invoices (Tuition)", [{"ID": sid, "Hours": 3, "Remedial_Hours": 0, "Date": "2027-09-10"}])
        with SessionLocal() as db:
            inv = db.query(Transaction).filter_by(student_id=sid, transaction_type="Bulk Invoices (Tuition)").one()
            self.assertEqual(inv.currency, "USD")
            self.assertEqual(inv.debit, 300.0)
            term_v, year_v = inv.term, inv.academic_year

        # 50% scholarship -> retroactive 150 USD discount
        upload("Bulk Scholarships", [{"ID": sid, "Scholarship Name": "Merit Scholarship", "Percentage": 50.0,
                                      "Date": "2027-09-11", "Term": term_v, "Year": year_v}])
        # Other fee with no Currency column -> EGP
        upload("Bulk Other Fees", [{"ID": sid, "Fee Amount": 1500.0, "Description": "Bus", "Date": "2027-09-12",
                                    "Term": term_v, "Year": year_v}])
        # Payments: 100 USD, 1500 EGP (blank currency), and an invalid currency row
        res = upload("Bulk Payments", [
            {"ID": sid, "Bank Name": "CIB", "Bank Ref": "CUR-USD", "Amount": 100.0, "Currency": "usd",
             "Mapping": "Tuition", "Item Name": "", "Date": "2027-09-13", "Term": term_v, "Year": year_v},
            {"ID": sid, "Bank Name": "CIB", "Bank Ref": "CUR-EGP", "Amount": 1500.0, "Currency": "",
             "Mapping": "Tuition", "Item Name": "", "Date": "2027-09-13", "Term": term_v, "Year": year_v},
            {"ID": sid, "Bank Name": "CIB", "Bank Ref": "CUR-EUR", "Amount": 10.0, "Currency": "EUR",
             "Mapping": "Tuition", "Item Name": "", "Date": "2027-09-13", "Term": term_v, "Year": year_v},
        ])
        self.assertEqual(res["success_count"], 2)
        self.assertEqual(res["failed_count"], 1)
        self.assertIn("Unsupported currency", res["failed_rows"][0]["Error Reason"])

        with SessionLocal() as db:
            by_type = {}
            for tx in db.query(Transaction).filter_by(student_id=sid).all():
                by_type.setdefault(tx.transaction_type, set()).add(tx.currency)
        self.assertEqual(by_type["Bulk Other Fees"], {"EGP"})
        self.assertEqual(by_type["Bulk Payments"], {"USD", "EGP"})
        self.assertTrue(
            by_type.get("Discount", set()) | by_type.get("Bulk Scholarships", set()) <= {"USD"},
            by_type,
        )

        r_stmt = self.client.get(f"/api/statement/search?sid={sid}", headers=editor_hdr)
        self.assertEqual(r_stmt.status_code, 200, r_stmt.content)
        body = r_stmt.json()
        totals = {t["currency"]: t for t in body["currency_totals"]}
        self.assertEqual(list(totals), ["EGP", "USD"])
        self.assertEqual(totals["EGP"]["total_debit"], 1500.0)
        self.assertEqual(totals["EGP"]["total_credit"], 1500.0)
        self.assertEqual(totals["EGP"]["net_balance"], 0.0)
        self.assertEqual(totals["USD"]["total_debit"], 300.0)
        self.assertEqual(totals["USD"]["total_credit"], 250.0)
        self.assertEqual(totals["USD"]["net_balance"], 50.0)
        self.assertTrue(all(row["Currency"] in ("EGP", "USD") for row in body["transactions"]))

        # PDF / Excel statements show one block per currency (EGP first), each with its totals
        r_pdf = self.client.get(f"/api/statement/pdf?sid={sid}", headers=editor_hdr)
        self.assertEqual(r_pdf.status_code, 200)
        r_xl = self.client.get(f"/api/statement/excel?sid={sid}", headers=editor_hdr)
        self.assertEqual(r_xl.status_code, 200)
        sheet = pd.read_excel(io.BytesIO(r_xl.content))
        currencies = list(sheet["Currency"])
        blocks = [c for i, c in enumerate(currencies) if i == 0 or currencies[i - 1] != c]
        self.assertEqual(blocks, ["EGP", "USD"], currencies)
        descriptions = [str(d) for d in sheet["Description"]]
        egp_end = currencies.index("USD") - 1
        self.assertTrue(descriptions[egp_end].startswith("TOTALS (EGP)"), descriptions)
        self.assertTrue(descriptions[-1].startswith("TOTALS (USD) | Balance 50.00"), descriptions)
        self.assertTrue(all(float(y).is_integer() for y in sheet["Year"].dropna() if str(y).strip()))

        # EGP is settled but 50 USD is still owed -> no clearance
        r_clear = self.client.get(f"/api/explorer/clearance/{sid}", headers=editor_hdr)
        self.assertEqual(r_clear.status_code, 400, r_clear.content)
        self.assertIn("50.00 USD", r_clear.json()["detail"])

        # Dashboard converts per transaction: 300 USD tuition -> 15,000 EGP; EGP fee not inflated
        r_dash = self.client.get(f"/api/dashboard/metrics?college=EEE&term={term_v}&year={year_v}", headers=editor_hdr)
        self.assertEqual(r_dash.status_code, 200, r_dash.content)
        m = r_dash.json()["metrics"]
        self.assertEqual(m["gross_billed"], 300.0 * 50 + 1500.0)
        self.assertEqual(m["total_payments"], 100.0 * 50 + 1500.0)

    def test_14_fawry_payments_are_linked_and_read_live(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 961001
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "Live Link Student", "EDU"],
        )

        def add_fawry(ref, amount, date="2026-10-05"):
            fb.execute_write(
                """
                INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount,
                    payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
                VALUES (?, ?, ?, ?, ?, 'PAID', 'Tuition', ?, 'Tuition', 'CIB', 'Valid', 1)
                """,
                [ref, date, str(sid), amount, amount, amount],
            )

        add_fawry("LIVE-1", 1000.0)
        fawry_bridge.invalidate_student_cache()

        # A 1,000 EGP charge in A/R
        r_fee = self.client.post("/api/operations/transaction", headers=editor_hdr, json={
            "action_type": "Other Fees", "student_id": sid, "date": "2026-10-01",
            "term": "Fall", "year": 2026, "fee_amount": 1000.0, "description": "Lab",
        })
        self.assertEqual(r_fee.status_code, 200, r_fee.content)

        r_post = self.client.post("/api/fawry-sync/post", headers=admin_hdr,
                                  json={"term": "Fall", "year": 2026, "reference_numbers": ["LIVE-1"]})
        self.assertEqual(r_post.status_code, 200, r_post.content)
        batch_id = r_post.json()["batch_id"]
        with SessionLocal() as db:
            self.assertEqual(db.query(Transaction).filter_by(student_id=sid, transaction_type="Payment Receipt").count(), 0)
            self.assertEqual(db.query(PaymentLink).filter_by(student_id=sid).count(), 1)

        def egp_totals():
            body = self.client.get(f"/api/statement/search?sid={sid}", headers=editor_hdr).json()
            return {t["currency"]: t for t in body["currency_totals"]}["EGP"]

        self.assertEqual(egp_totals()["net_balance"], 0.0)

        # Reports and dashboard include the linked payment
        rep = self.client.get("/api/reports/generate?format=Accounting Summary&terms=Fall&years=2026",
                              headers=editor_hdr).json()
        row = next(r for r in rep["data"] if r.get("ID") == sid)
        self.assertEqual(row["Payments"], 1000.0)
        self.assertEqual(row["Balance"], 0.0)
        log = self.client.get("/api/reports/generate?format=Full Detailed Log&terms=Fall&years=2026",
                              headers=editor_hdr).json()
        self.assertTrue(any(r.get("Student ID") == sid and r.get("Credit") == 1000.0 for r in log["data"]))

        # Correcting the amount in Fawry is reflected immediately (no stale copy)
        fb.execute_write("UPDATE transactions SET item_price = 900, total_amount = 900 WHERE reference_number = 'LIVE-1'")
        self.assertEqual(egp_totals()["total_credit"], 900.0)
        self.assertEqual(egp_totals()["net_balance"], 100.0)

        # Voiding it in Fawry removes it from A/R
        fb.execute_write("UPDATE transactions SET id_status = 'Invalid' WHERE reference_number = 'LIVE-1'")
        self.assertEqual(egp_totals()["total_credit"], 0.0)
        fb.execute_write("UPDATE transactions SET id_status = 'Valid', item_price = 1000, total_amount = 1000 WHERE reference_number = 'LIVE-1'")

        # Batch list shows the link batch; deleting it unlinks (Fawry row untouched)
        batches = self.client.get("/api/batches/active", headers=admin_hdr).json()
        b = next(x for x in batches if x["batch_id"] == batch_id)
        self.assertEqual(b["records"], 1)
        self.assertEqual(b["total_credit"], 1000.0)
        self.assertEqual(self.client.delete(f"/api/batches/{batch_id}", headers=admin_hdr).status_code, 200)
        with SessionLocal() as db:
            self.assertEqual(db.query(PaymentLink).filter_by(student_id=sid).count(), 0)
        prev = self.client.get("/api/fawry-sync/preview?mapping=Tuition&settled_only=true", headers=editor_hdr).json()
        self.assertIn("LIVE-1", [p["reference_number"] for p in prev["pending"]])

        # Migration converts legacy copied rows that still match Fawry; leaves mismatches
        add_fawry("LEGACY-OK", 500.0)
        add_fawry("LEGACY-DIFF", 700.0)
        import datetime as _dt
        with SessionLocal() as db:
            for ref_no, fref, amt in (("PAY-LEG001", "LEGACY-OK", 500.0), ("PAY-LEG002", "LEGACY-DIFF", 650.0)):
                db.add(Transaction(reference_no=ref_no, batch_id="FAWRY-SYNC-LEGACY", student_id=sid,
                                   transaction_type="Payment Receipt", description="legacy copy",
                                   pc_receipt_number=f"FAWRY:{fref}", debit=0.0, credit=amt, currency="EGP",
                                   entry_date=_dt.date(2026, 10, 6), term="Fall", academic_year=2026))
            db.commit()
        import migrate_fawry_payment_links as mig
        review = os.path.join(tempfile.mkdtemp(), "review.csv")
        with patch_argv(["migrate", "--review-file", review]):
            self.assertEqual(mig.main(), 0)
        with SessionLocal() as db:
            self.assertIsNone(db.query(Transaction).filter_by(reference_no="PAY-LEG001").first())
            link = db.query(PaymentLink).filter_by(fawry_ref="LEGACY-OK").one()
            self.assertEqual(link.reference_no, "PAY-LEG001")
            self.assertIsNotNone(db.query(Transaction).filter_by(reference_no="PAY-LEG002").first())
        with open(review, encoding="utf-8") as fh:
            self.assertIn("amount differs", fh.read())

    def test_15_fawry_preview_filters_and_pasted_refs(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        sid_a, sid_b = 962001, 962002
        fb = get_auth_store()._backend
        for sid, name in ((sid_a, "Filter Student A"), (sid_b, "Filter Student B")):
            fb.execute_write(
                "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
                [str(sid), name, "EDU"],
            )

        def add(ref, sid, amount, item, bank, mobile, date="2026-10-07"):
            fb.execute_write(
                """
                INSERT INTO transactions (reference_number, payment_date, student_id, customer_mobile, total_amount,
                    net_amount, payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
                VALUES (?, ?, ?, ?, ?, ?, 'PAID', ?, ?, 'Tuition', ?, 'Valid', 1)
                """,
                [ref, date, str(sid), mobile, amount, amount, item, amount, bank],
            )

        add("FLT-1", sid_a, 1000.0, "Tuition Fall", "CIB", "01000000001")
        add("FLT-2", sid_a, 250.0, "Bus Fees", "QNB", "01000000001")
        add("FLT-3", sid_b, 4000.0, "Tuition Fall", "CIB", "01222222222")
        fawry_bridge.invalidate_student_cache()

        def refs(**body):
            body.setdefault("mapping", "Tuition")
            r = self.client.post("/api/fawry-sync/preview", headers=admin_hdr, json=body)
            self.assertEqual(r.status_code, 200, r.content)
            return r.json(), sorted(p["reference_number"] for p in r.json()["pending"] if p["reference_number"].startswith("FLT-"))

        self.assertEqual(refs(student_ids=[str(sid_a)])[1], ["FLT-1", "FLT-2"])
        self.assertEqual(refs(search="0122222")[1], ["FLT-3"])            # mobile
        self.assertEqual(refs(search="bus")[1], ["FLT-2"])                # item
        self.assertEqual(refs(bank="cib")[1], ["FLT-1", "FLT-3"])
        self.assertEqual(refs(item_name="tuition", min_amount=2000)[1], ["FLT-3"])
        self.assertEqual(refs(max_amount=500, student_ids=[str(sid_a)])[1], ["FLT-2"])

        # Pasted reference list: matches, plus a report of unknown / already linked refs
        r_post = self.client.post("/api/fawry-sync/post", headers=admin_hdr,
                                  json={"term": "Fall", "year": 2026, "reference_numbers": ["FLT-1"]})
        self.assertEqual(r_post.status_code, 200, r_post.content)
        body, got = refs(reference_numbers=["FLT-1", "FLT-3", "NOPE-9"])
        self.assertEqual(got, ["FLT-3"])
        self.assertEqual(body["already_synced_refs"], ["FLT-1"])
        self.assertEqual(body["unmatched_refs"], ["NOPE-9"])

        # GET keeps working for the old client
        r_get = self.client.get("/api/fawry-sync/preview?mapping=Tuition", headers=admin_hdr)
        self.assertEqual(r_get.status_code, 200, r_get.content)

    def test_16_sponsor_accounts(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        import datetime as _dt

        # Operators can read but not create sponsors
        self.assertEqual(self.client.post("/api/sponsors", headers=editor_hdr, json={"name": "Acme Corp"}).status_code, 403)
        r = self.client.post("/api/sponsors", headers=admin_hdr,
                             json={"name": "Acme Corp", "sponsor_type": "Corporate", "contact_name": "HR"})
        self.assertEqual(r.status_code, 200, r.content)
        sp_id = r.json()["id"]
        self.assertEqual(self.client.post("/api/sponsors", headers=admin_hdr, json={"name": "acme corp"}).status_code, 409)

        sid = 963001
        with SessionLocal() as db:
            st_type = db.query(ScholarshipType).filter_by(name="Sponsor Share").first()
            if st_type is None:
                st_type = ScholarshipType(name="Sponsor Share")
                db.add(st_type)
                db.flush()
            db.add(Student(id=sid, name="Sponsored Student", level="PG", college="MOT",
                           is_sponsored=True, sponsor_name="Acme Corp", price_per_hr=0.0))
            db.add(Transaction(reference_no="SCH-SP0001", batch_id="T16", student_id=sid,
                               scholarship_type_id=st_type.id, transaction_type="Bulk Scholarships",
                               description="Sponsor Share (40.0%)", debit=0.0, credit=5000.0, currency="EGP",
                               entry_date=_dt.date(2026, 10, 1), term="Fall", academic_year=2026))
            db.commit()

        unb = self.client.get(f"/api/sponsors/{sp_id}/unbilled-shares?term=Fall&academic_year=2026", headers=editor_hdr).json()
        self.assertEqual([x["source_ref"] for x in unb["rows"]], ["SCH-SP0001"])
        self.assertEqual(unb["totals"], {"EGP": 5000.0})

        r = self.client.post(f"/api/sponsors/{sp_id}/bill-shares", headers=admin_hdr, json={"term": "Fall", "academic_year": 2026})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["posted_count"], 1)
        # The same share can never be billed twice
        self.assertEqual(self.client.post(f"/api/sponsors/{sp_id}/bill-shares", headers=admin_hdr,
                                          json={"term": "Fall", "academic_year": 2026}).status_code, 400)

        def bal():
            lst = self.client.get("/api/sponsors", headers=editor_hdr).json()
            return next(s for s in lst if s["id"] == sp_id)["balances"]["EGP"]["balance"]

        self.assertEqual(bal(), 5000.0)
        self.assertEqual(self.client.post(f"/api/sponsors/{sp_id}/payments", headers=admin_hdr, json={
            "amount": 3000, "currency": "EGP", "entry_date": "2026-11-01", "external_ref": "CHQ-77"}).status_code, 200)
        self.assertEqual(bal(), 2000.0)
        self.assertEqual(self.client.post(f"/api/sponsors/{sp_id}/charges", headers=admin_hdr, json={
            "student_id": sid, "amount": 1000, "currency": "EGP", "term": "Fall", "academic_year": 2026,
            "entry_date": "2026-11-02"}).status_code, 200)
        r_adj = self.client.post(f"/api/sponsors/{sp_id}/adjustments", headers=admin_hdr, json={
            "amount": -500, "currency": "EGP", "entry_date": "2026-11-03", "description": "Agreed discount"})
        self.assertEqual(r_adj.status_code, 200, r_adj.content)
        self.assertEqual(bal(), 2500.0)

        det = self.client.get(f"/api/sponsors/{sp_id}", headers=editor_hdr).json()
        self.assertEqual(len(det["entries"]), 4)
        row = next(s for s in det["students"] if s["student_id"] == sid)
        self.assertEqual(row["charged"], 6000.0)  # adjustment above has no student
        self.assertEqual(row["paid"], 0.0)
        self.assertTrue(row["currently_linked"])

        # The student's own statement is untouched by sponsor postings
        stmt = self.client.get(f"/api/statement/search?sid={sid}", headers=editor_hdr).json()
        self.assertEqual({t["currency"]: t for t in stmt["currency_totals"]}["EGP"]["net_balance"], -5000.0)

        # Renaming keeps students linked; statement export works; only admins delete entries
        self.assertEqual(self.client.put(f"/api/sponsors/{sp_id}", headers=admin_hdr,
                                         json={"name": "Acme Corporation", "sponsor_type": "Corporate"}).status_code, 200)
        with SessionLocal() as db:
            self.assertEqual(db.get(Student, sid).sponsor_name, "Acme Corporation")
        x = self.client.get(f"/api/sponsors/{sp_id}/statement.xlsx", headers=editor_hdr)
        self.assertEqual(x.status_code, 200, x.content[:200])
        ref = r_adj.json()["reference_no"]
        self.assertEqual(self.client.delete(f"/api/sponsors/transactions/{ref}", headers=editor_hdr).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/sponsors/transactions/{ref}", headers=admin_hdr).status_code, 200)
        self.assertEqual(bal(), 3000.0)

    def test_17_pg_history_migration_and_fawry_guard(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        import datetime as _dt
        import migrate_pg_legacy as mig
        from models import Sponsor, SponsorTransaction, SystemConfig

        sid = 964001
        D = _dt.datetime

        def row(fy, party, sponsor, when, term, cat, desc, ref, debit, credit):
            return {"Fiscal Year": fy, "FY Start": int(fy[:4]), "Party": party, "Student ID": sid,
                    "Full Name": "Mig Student", "Sponsor Name": sponsor, "Date": when, "Sort": 1, "Term": term,
                    "Category": cat, "Description": desc, "Reference": ref, "Currency": "EGP",
                    "Debit": debit, "Credit": credit}

        ledger = pd.DataFrame([
            row("2025-2026", "Student", None, D(2025, 10, 1), "Fall 2025", "Tuition",
                "Tuition Fall 2025 - 6 cr. hrs (2 remedial)", None, 18000.0, 0.0),
            row("2025-2026", "Student", "Globex", D(2025, 10, 1), "Fall 2025", "Sponsor Share",
                "Covered by sponsor Globex 40% - Fall 2025", None, 0.0, 7200.0),
            row("2025-2026", "Sponsor", "Globex", D(2025, 10, 1), "Fall 2025", "Sponsor Share",
                "Student 964001 - Fall 2025 (40% of 18,000)", None, 7200.0, 0.0),
            row("2025-2026", "Student", None, D(2025, 11, 1), None, "Payment",
                "Payment Tuition - Fawry", "9799000001", 0.0, 5000.0),
            row("2025-2026", "Student", None, D(2026, 2, 1), None, "Payment",
                "Payment Tuition - History", "abc123hash1", 0.0, 1000.0),
            row("2026-2027", "Student", None, D(2026, 10, 1), "Fall 2026", "Tuition",
                "Tuition Fall 2026 - 3 cr. hrs", None, 9000.0, 0.0),
        ])
        students = pd.DataFrame([{"Student ID": sid, "Full Name": "Mig Student", "College": "ITCS", "Degree": "Master",
                                  "Department": "x", "Nationality": "EG", "Status": "Active", "Source": "x",
                                  "Student Currency": "EGP"}])
        src = os.path.join(tempfile.mkdtemp(), "PG AR Reports.xlsx")
        with pd.ExcelWriter(src, engine="openpyxl") as xw:
            ledger.to_excel(xw, sheet_name="Ledger", index=False)
            students.to_excel(xw, sheet_name="PG Students", index=False)
        review = os.path.join(tempfile.mkdtemp(), "review.xlsx")

        with patch_argv(["mig", "--source", src, "--review-file", review, "--dry-run"]):
            self.assertEqual(mig.main(), 0)
        with SessionLocal() as db:
            self.assertEqual(db.query(Transaction).filter_by(student_id=sid).count(), 0)

        with patch_argv(["mig", "--source", src, "--review-file", review]):
            self.assertEqual(mig.main(), 0)
        with SessionLocal() as db:
            rows = db.query(Transaction).filter_by(student_id=sid).all()
            self.assertEqual(len(rows), 4)  # the Fall 2026 row is not migrated
            self.assertAlmostEqual(sum(r.debit - r.credit for r in rows), 18000 - 7200 - 5000 - 1000)
            inv = next(r for r in rows if r.transaction_type == "Invoice")
            self.assertEqual((inv.term, inv.academic_year, inv.hours_change, inv.remedial_hours_change),
                             ("Fall", 2025, 6.0, 2.0))
            pays = sorted(r.pc_receipt_number for r in rows if r.transaction_type == "Payment Receipt")
            self.assertEqual(pays, ["PGMIG:9799000001", "PGMIG:abc123hash1"])
            self.assertEqual({r.term for r in rows if r.transaction_type == "Payment Receipt"}, {"Fall", "Spring"})
            st = db.get(Student, sid)
            self.assertEqual((st.name, st.college, st.sponsor_name), ("Mig Student", "IT_CS", "Globex"))
            sp = db.query(Sponsor).filter_by(name="Globex").one()
            charge = db.query(SponsorTransaction).filter_by(sponsor_id=sp.id).one()
            share = next(r for r in rows if r.transaction_type == "Discount")
            self.assertEqual((charge.debit, charge.source_ref), (7200.0, share.reference_no))
            self.assertEqual(db.get(SystemConfig, "LEGACY_CUTOVER_DATE").value, "2026-09-01")

        # Running it again is refused
        with patch_argv(["mig", "--source", src, "--review-file", review]):
            self.assertEqual(mig.main(), 1)

        # Fawry Live Sync must not link migrated history again
        fb = get_auth_store()._backend
        fb.execute_write("INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
                         [str(sid), "Mig Student", "ITCS"])
        for ref, day in (("9799000001", "2025-11-01"),   # same reference as a migrated payment
                         ("9799000002", "2026-02-01"),   # before the cut-over, old system had it under a bank ref
                         ("9799000003", "2026-10-05")):  # after the cut-over: allowed
            fb.execute_write(
                "INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount, "
                "payment_status, item_name, item_price, mapping, bank, id_status, is_settled) "
                "VALUES (?, ?, ?, 1000, 1000, 'PAID', 'Tuition', 1000, 'Tuition', 'NUADIB64', 'Valid', 1)",
                [ref, day, str(sid)],
            )
        fawry_bridge.invalidate_student_cache()
        prev = self.client.post("/api/fawry-sync/preview", headers=admin_hdr, json={
            "mapping": "All", "student_ids": [str(sid)],
            "reference_numbers": ["9799000001", "9799000002", "9799000003"]}).json()
        self.assertEqual([p["reference_number"] for p in prev["pending"]], ["9799000003"])
        self.assertEqual(prev["migrated_count"], 2)
        self.assertEqual(prev["migrated_refs"], ["9799000001", "9799000002"])
        self.assertEqual(prev["unmatched_refs"], [])
        r = self.client.post("/api/fawry-sync/post", headers=admin_hdr, json={
            "term": "Fall", "year": 2026, "reference_numbers": ["9799000001", "9799000002", "9799000003"]})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["posted_count"], 1)
        with SessionLocal() as db:
            self.assertEqual(db.query(PaymentLink).filter_by(student_id=sid).count(), 1)

    def test_18_fall2026_alignment_with_old_system(self):
        import datetime as _dt
        import align_fall2026 as al

        with SessionLocal() as db:
            types = {}
            for name in ("Sponsor Share", "NU Share", "Individual/Merit"):
                t = db.query(ScholarshipType).filter_by(name=name).first()
                if t is None:
                    t = ScholarshipType(name=name)
                    db.add(t)
                    db.flush()
                types[name] = t.id
            for sid in (965001, 965002, 965003):
                db.add(Student(id=sid, name=f"Align {sid}", level="PG", college="BBA", price_per_hr=0.0))
            d = _dt.date(2026, 12, 5)
            rows = [
                # 965001: tuition too high in new system
                ("INV-AL0001", 965001, None, 21000.0, 0.0, 6.0),
                # 965002: wrong scholarship type / amount
                ("INV-AL0002", 965002, None, 31500.0, 0.0, 9.0),
                ("SCH-AL0003", 965002, types["Individual/Merit"], 0.0, 3150.0, 0.0),
                # 965003: already matches
                ("INV-AL0004", 965003, None, 9000.0, 0.0, 3.0),
            ]
            for ref, sid, tid, dr, cr, h in rows:
                db.add(Transaction(reference_no=ref, batch_id="T18", student_id=sid, scholarship_type_id=tid,
                                   transaction_type="Invoice" if ref.startswith("INV") else "Discount",
                                   description="x", debit=dr, credit=cr, currency="EGP", hours_change=h,
                                   entry_date=d, term="Fall", academic_year=2026))
            db.commit()

        def lr(sid, cat, desc, dr, cr, sponsor=None):
            return {"Fiscal Year": "2026-2027", "FY Start": 2026, "Party": "Student", "Student ID": sid,
                    "Full Name": "x", "Sponsor Name": sponsor, "Date": _dt.datetime(2026, 10, 1), "Sort": 1,
                    "Term": "Fall 2026", "Category": cat, "Description": desc, "Reference": None,
                    "Currency": "EGP", "Debit": dr, "Credit": cr, "Self Settled": False}

        ledger = pd.DataFrame([
            lr(965001, "Tuition", "Tuition Fall 2026 - 6 cr. hrs", 19999.98, 0.0),
            lr(965001, "Other Fees", "MOT Registration Fee - Fall 2026", 1000.0, 0.0),
            lr(965002, "Tuition", "Tuition Fall 2026 - 9 cr. hrs", 31500.0, 0.0),
            lr(965002, "Scholarship", "NU share 15% (sponsor agreement Raya) - Fall 2026", 0.0, 4725.0),
            lr(965002, "Sponsor Share", "Covered by sponsor Raya 85% - Fall 2026", 0.0, 26775.0),
            lr(965003, "Tuition", "Tuition Fall 2026 - 3 cr. hrs", 9000.0, 0.0),
        ])
        src = os.path.join(tempfile.mkdtemp(), "PG AR Reports.xlsx")
        with pd.ExcelWriter(src, engine="openpyxl") as xw:
            ledger.to_excel(xw, sheet_name="Ledger", index=False)
        review = os.path.join(tempfile.mkdtemp(), "align.xlsx")

        with patch_argv(["al", "--source", src, "--review-file", review, "--dry-run", "--entry-date", "2026-12-09"]):
            self.assertEqual(al.main(), 0)
        with SessionLocal() as db:
            self.assertEqual(db.query(Transaction).filter_by(batch_id="PGALIGN-Fall-2026").count(), 0)

        with patch_argv(["al", "--source", src, "--review-file", review, "--entry-date", "2026-12-09"]):
            self.assertEqual(al.main(), 0)
        with SessionLocal() as db:
            def net(sid, pfx):
                rs = db.query(Transaction).filter(Transaction.student_id == sid,
                                                  Transaction.reference_no.like(f"{pfx}-%")).all()
                return round(sum(r.debit - r.credit for r in rs), 2)
            self.assertEqual(net(965001, "INV"), 19999.98)
            self.assertEqual(net(965001, "FEE"), 1000.0)
            self.assertEqual(net(965002, "SCH"), -31500.0)
            by_type = {}
            for r in db.query(Transaction).filter(Transaction.student_id == 965002,
                                                  Transaction.reference_no.like("SCH-%")).all():
                by_type[r.scholarship_type_id] = by_type.get(r.scholarship_type_id, 0) + r.credit - r.debit
            self.assertEqual(by_type, {types["Individual/Merit"]: 0.0, types["NU Share"]: 4725.0,
                                       types["Sponsor Share"]: 26775.0})
            self.assertEqual(db.query(Transaction).filter_by(batch_id="PGALIGN-Fall-2026", student_id=965003).count(), 0)
            self.assertEqual(db.get(Student, 965002).sponsor_name, "Raya")
        with patch_argv(["al", "--source", src, "--review-file", review]):
            self.assertEqual(al.main(), 1)

    def test_19_fawry_multi_item_payment_is_one_payment_for_all_items(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 966001
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "Multi Item Student", "ENG"],
        )
        # MULTI-1 is one Fawry payment holding two items (total_amount repeats the
        # whole payment on each item row); MULTI-2 is a single-item payment.
        for ref, item, mapping, price, total in (
            ("MULTI-1", "ITCS EGP Cohort 2025", "Tuition", 45540, 46040),
            ("MULTI-1", "SU Fees", "Other Fees", 500, 46040),
            ("MULTI-2", "ITCS EGP Cohort 2025", "Tuition", 700, 700),
        ):
            fb.execute_write(
                """
                INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount,
                    payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
                VALUES (?, '2026-11-28', ?, ?, ?, 'PAID', ?, ?, ?, 'NUADIB64', 'Valid', 1)
                """,
                [ref, str(sid), total, total, item, price, mapping],
            )
        fawry_bridge.invalidate_student_cache()

        def preview(**body):
            body = {"settled_only": True, **body}
            r = self.client.post("/api/fawry-sync/preview", headers=editor_hdr, json=body)
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()

        # Listed once per payment, for the total of all its items.
        body = preview(mapping="Tuition", student_ids=[str(sid)])
        by_ref = {p["reference_number"]: p for p in body["pending"]}
        self.assertEqual(sorted(by_ref), ["MULTI-1", "MULTI-2"])
        self.assertEqual(by_ref["MULTI-1"]["amount"], 46040.0)
        self.assertEqual(by_ref["MULTI-1"]["item_name"], "ITCS EGP Cohort 2025 + SU Fees")
        self.assertEqual([i["amount"] for i in by_ref["MULTI-1"]["items"]], [45540.0, 500.0])
        self.assertEqual(body["total_pending_amount"], 46740.0)
        # A payment with an Other Fees item is also found under Other Fees, still as a whole.
        self.assertEqual([(p["reference_number"], p["amount"]) for p in preview(mapping="Other Fees", student_ids=[str(sid)])["pending"]],
                         [("MULTI-1", 46040.0)])
        # Searching for one reference returns just that payment.
        self.assertEqual([p["reference_number"] for p in preview(mapping="Tuition", search="MULTI-2")["pending"]], ["MULTI-2"])

        # Posting links the payment once and invoices only its Other Fees item.
        r = self.client.post("/api/fawry-sync/post", headers=admin_hdr,
                             json={"term": "Fall", "year": 2026, "reference_numbers": ["MULTI-1"]})
        self.assertEqual(r.status_code, 200, r.content)
        js = r.json()
        self.assertEqual((js["posted_count"], js["auto_other_fees_count"], js["total_amount"]), (1, 1, 46040.0))
        with SessionLocal() as db:
            fee = db.query(Transaction).filter_by(student_id=sid, transaction_type="Other Fees").one()
            self.assertEqual((fee.description, fee.debit), ("SU Fees", 500.0))
            link = db.query(PaymentLink).filter_by(fawry_ref="MULTI-1").one()
            self.assertEqual(link.fee_invoice_ref, fee.reference_no)

        stmt = self.client.get(f"/api/statement/search?sid={sid}", headers=editor_hdr).json()
        pay = next(t for t in stmt["transactions"] if t["Type"] == "Payment Receipt")
        self.assertEqual(pay["Credit"], 46040.0)
        # The description leads with the payment's mapping(s) instead of "Fawry".
        self.assertEqual(pay["Description"],
                         "Tuition + Other Fees | Bank: NUADIB64 | Ref: MULTI-1 | ITCS EGP Cohort 2025 + SU Fees")
        self.assertEqual(stmt["currency_totals"][0]["total_credit"], 46040.0)
        self.assertEqual(stmt["currency_totals"][0]["total_debit"], 500.0)

        # Already-linked payments drop out of the preview.
        self.assertEqual([p["reference_number"] for p in preview(mapping="Tuition", student_ids=[str(sid)])["pending"]], ["MULTI-2"])

    def test_20_audit_finds_and_fixes_missing_fee_invoices(self):
        import audit_fawry_fee_invoices as audit_mod
        from datetime import date

        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        fb = get_auth_store()._backend
        sid_a, sid_b, sid_c = 967001, 967002, 967003
        rows = [
            # A: tuition first, SU fee second -> the old posting made no fee invoice.
            ("AUD-A", sid_a, "ENGR EGP Cohort 2024", "Tuition", 43000),
            ("AUD-A", sid_a, "SU Fees", "Other Fees", 500),
            # B: fee invoice made and referenced by the link.
            ("AUD-B", sid_b, "Transcript Fee", "Other Fees", 300),
            # C: migrated link (no fee_invoice_ref) whose fee invoice sits in its batch.
            ("AUD-C", sid_c, "Bus Fees", "Other Fees", 250),
        ]
        for ref, sid, item, mapping, price in rows:
            fb.execute_write(
                "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
                [str(sid), f"Audit Student {sid}", "ENG"],
            )
            fb.execute_write(
                """
                INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount,
                    payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
                VALUES (?, '2026-11-15', ?, ?, ?, 'PAID', ?, ?, ?, 'CIB', 'Valid', 1)
                """,
                [ref, str(sid), price, price, item, price, mapping],
            )
        fawry_bridge.invalidate_student_cache()

        with SessionLocal() as db:
            for sid in (sid_a, sid_b, sid_c):
                if not db.get(Student, sid):
                    db.add(Student(id=sid, name=f"Audit Student {sid}"))
            db.add(Transaction(reference_no="FEE-AUDB01", batch_id="AUD-BATCH-B", student_id=sid_b,
                               transaction_type="Other Fees", description="Transcript Fee", debit=300.0, credit=0.0,
                               currency="EGP", entry_date=date(2026, 11, 15), term="Fall", academic_year=2026))
            db.add(Transaction(reference_no="FEE-AUDC01", batch_id="AUD-BATCH-C", student_id=sid_c,
                               transaction_type="Other Fees", description="Bus Fees", debit=250.0, credit=0.0,
                               currency="EGP", entry_date=date(2026, 11, 15), term="Fall", academic_year=2026))
            for ref, sid, batch, fee_ref in (("AUD-A", sid_a, "AUD-BATCH-A", None),
                                             ("AUD-B", sid_b, "AUD-BATCH-B", "FEE-AUDB01"),
                                             ("AUD-C", sid_c, "AUD-BATCH-C", None)):
                db.add(PaymentLink(fawry_ref=ref, reference_no=f"PAY-{ref}", student_id=sid, term="Fall",
                                   academic_year=2026, currency="EGP", fee_invoice_ref=fee_ref, batch_id=batch))
            db.commit()

        def run_audit():
            with SessionLocal() as db:
                links = db.query(PaymentLink).filter(PaymentLink.fawry_ref.like("AUD-%")).order_by(PaymentLink.id).all()
                rows_by_ref = audit_mod.group_fawry_rows(
                    fawry_bridge.fetch_fawry_payments_by_refs([l.fawry_ref for l in links]))
                return audit_mod.build_audit(db, links, rows_by_ref)

        audit = run_audit()
        self.assertEqual([(m.link.fawry_ref, m.item_name, m.amount) for m in audit.missing],
                         [("AUD-A", "SU Fees", 500.0)])
        self.assertEqual([r["Fawry Ref"] for r in audit.multi_item], ["AUD-A"])
        self.assertEqual(audit.multi_item[0]["Payment Total (A/R now shows)"], 43500.0)

        # Before the fix student A shows a 43,500 credit with no fee charge.
        stmt = self.client.get(f"/api/statement/search?sid={sid_a}", headers=editor_hdr).json()
        self.assertEqual(stmt["currency_totals"][0]["net_balance"], -43500.0)

        review = os.path.join(tempfile.mkdtemp(), "review.xlsx")
        with SessionLocal() as db:
            links = db.query(PaymentLink).filter(PaymentLink.fawry_ref.like("AUD-%")).order_by(PaymentLink.id).all()
            audit = audit_mod.build_audit(db, links, audit_mod.group_fawry_rows(
                fawry_bridge.fetch_fawry_payments_by_refs([l.fawry_ref for l in links])))
            audit_mod.write_report(audit, review)
            batch_id = audit_mod.apply_missing(db, audit)
        self.assertEqual(pd.read_excel(review, sheet_name="Missing fee invoices")["Missing Fee Amount"].tolist(), [500.0])
        self.assertTrue(batch_id.startswith("FEEFIX-"))

        with SessionLocal() as db:
            fee = db.query(Transaction).filter_by(batch_id=batch_id).one()
            self.assertEqual((fee.student_id, fee.description, fee.debit, fee.term, fee.academic_year),
                             (sid_a, "SU Fees", 500.0, "Fall", 2026))
            self.assertEqual(db.query(PaymentLink).filter_by(fawry_ref="AUD-A").one().fee_invoice_ref, fee.reference_no)
        stmt = self.client.get(f"/api/statement/search?sid={sid_a}", headers=editor_hdr).json()
        self.assertEqual(stmt["currency_totals"][0]["net_balance"], -43000.0)
        self.assertEqual(run_audit().missing, [])

    def test_21_batch_ids_made_in_the_same_second_differ(self):
        from helpers import new_batch_id

        ids = [new_batch_id("FAWRY-SYNC") for _ in range(50)]
        self.assertEqual(len(set(ids)), 50)
        self.assertRegex(ids[0], r"^FAWRY-SYNC-\d{6}-\d{6}-[0-9A-F]{6}$")

    def test_22_reconciliation_lists_linked_payments_gone_from_fawry(self):
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        fb = get_auth_store()._backend
        sid = 968001
        fb.execute_write(
            "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "Gone Payment Student", "ENG"],
        )
        for ref in ("GONE-OK", "GONE-VOID", "GONE-DEL"):
            fb.execute_write(
                """
                INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount,
                    payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
                VALUES (?, '2026-11-20', ?, 800, 800, 'PAID', 'Tuition', 800, 'Tuition', 'CIB', 'Valid', 1)
                """,
                [ref, str(sid)],
            )
        fawry_bridge.invalidate_student_cache()
        with SessionLocal() as db:
            for ref in ("GONE-OK", "GONE-VOID", "GONE-DEL"):
                db.add(PaymentLink(fawry_ref=ref, reference_no=f"PAY-{ref}", student_id=sid, term="Fall",
                                   academic_year=2026, currency="EGP", batch_id="GONE-BATCH", created_by="tester"))
            db.commit()

        def gone_refs():
            r = self.client.get("/api/reconciliation/missing-fawry-payments", headers=editor_hdr)
            self.assertEqual(r.status_code, 200, r.content)
            return {i["fawry_ref"]: i for i in r.json()["items"] if i["student_id"] == sid}

        self.assertEqual(gone_refs(), {})

        fb.execute_write("UPDATE transactions SET id_status = 'Invalid' WHERE reference_number = 'GONE-VOID'")
        fb.execute_write("DELETE FROM transactions WHERE reference_number = 'GONE-DEL'")
        gone = gone_refs()
        self.assertEqual(sorted(gone), ["GONE-DEL", "GONE-VOID"])
        self.assertEqual(gone["GONE-VOID"]["fawry_status"], "Invalid / PAID")
        self.assertEqual(gone["GONE-DEL"]["fawry_status"], "Not in Fawry any more")
        self.assertEqual(gone["GONE-VOID"]["student_name"], "Gone Payment Student")
        self.assertEqual((gone["GONE-VOID"]["reference_no"], gone["GONE-VOID"]["batch_id"]), ("PAY-GONE-VOID", "GONE-BATCH"))

        with SessionLocal() as db:
            db.query(PaymentLink).filter(PaymentLink.fawry_ref.like("GONE-%")).delete(synchronize_session=False)
            db.commit()

    def test_23_power_campus_preview_and_rate_upload_read_only_file_rows(self):
        from datetime import date
        from models import ScholarshipMapping

        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid, unknown = 969001, 969098
        with SessionLocal() as db:
            merit_id = db.query(ScholarshipType).filter_by(name="Merit Scholarship").one().id
            if not db.get(Student, sid):
                db.add(Student(id=sid, name="PC Preview Student", college="ENG", level="UG", price_per_hr=1000.0))
            if not db.query(ScholarshipMapping).filter_by(charge_code="PCMERIT50").first():
                db.add(ScholarshipMapping(charge_code="PCMERIT50", scholarship_type_id=merit_id))
            db.add_all([
                # Tuition already invoiced in A/R for Spring 2026 (two invoices: 6,000 + 4,000)
                Transaction(reference_no="INV-PC0001", student_id=sid, transaction_type="Invoice", description="Tuition",
                            debit=6000.0, credit=0.0, currency="EGP", entry_date=date(2026, 2, 1), term="Spring", academic_year=2026),
                Transaction(reference_no="INV-PC0002", student_id=sid, transaction_type="Invoice", description="Tuition",
                            debit=4000.0, credit=0.0, currency="EGP", entry_date=date(2026, 2, 2), term="Spring", academic_year=2026),
                # Fall tuition must not count toward a Spring scholarship
                Transaction(reference_no="INV-PC0003", student_id=sid, transaction_type="Invoice", description="Tuition",
                            debit=9000.0, credit=0.0, currency="EGP", entry_date=date(2025, 10, 1), term="Fall", academic_year=2026),
                # A receipt already imported from PowerCampus
                Transaction(reference_no="PAY-PC0001", student_id=sid, transaction_type="Payment Receipt", description="Bank",
                            debit=0.0, credit=100.0, currency="EGP", entry_date=date(2026, 2, 3), term="Spring",
                            academic_year=2026, pc_receipt_number="RC-PC-DUP"),
            ])
            db.commit()

        cols = ["PEOPLE_ORG_ID", "AMOUNT", "SUMMARY_TYPE", "CHARGE_CREDIT_TYPE", "VOID_FLAG", "CRG_CRD_DESC",
                "CHARGE_CREDIT_CODE", "ACADEMIC_TERM", "ACADEMIC_YEAR", "CHARGECREDITNUMBER", "RECEIPT_NUMBER", "ENTRY_DATE"]
        rows = [
            [sid, 5000, "SCHL", "C", "N", "Merit", "PCMERIT50", "SPR", 2026, "CC-PC-1", "", "2026-02-10"],
            [sid, 100, "BANK", "R", "N", "Ref 1", "CIB", "SPR", 2026, "", "RC-PC-DUP", "2026-02-11"],
            [sid, 200, "BANK", "R", "N", "Ref 2", "CIB", "SPR", 2026, "", "RC-PC-NEW", "2026-02-12"],
            [unknown, 300, "BANK", "R", "N", "Ref 3", "CIB", "SPR", 2026, "", "RC-PC-X", "2026-02-12"],
        ]
        csv_bytes = pd.DataFrame(rows, columns=cols).to_csv(index=False).encode()
        r = self.client.post("/api/bulk/power-campus/preview", headers=editor_hdr, data={"filters": "{}"},
                             files={"file": ("pc.csv", csv_bytes, "text/csv")})
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        valid = {v["amount"]: v for v in body["valid_rows"]}
        self.assertEqual(sorted(valid), [200.0, 5000.0])
        self.assertEqual(valid[200.0]["pc_receipt_number"], "RC-PC-NEW")
        # 5,000 against the 10,000 Spring tuition already in A/R = 50%
        self.assertEqual(valid[5000.0]["scholarship_percentage"], 50.0)
        self.assertEqual(valid[5000.0]["scholarship_type_id"], merit_id)
        reasons = sorted(s["Error Reason"] for s in body["skipped_rows"])
        self.assertEqual(len(reasons), 2)
        self.assertTrue(reasons[0].startswith("Duplicate: RECEIPT_NUMBER"), reasons)
        self.assertIn(str(unknown), reasons[1])

        # Rate update touches only the students in the file
        r = self.client.post("/api/bulk/upload", headers=editor_hdr, data={"b_type": "Update Student Rates"},
                             files={"file": ("rates.xlsx", _excel_bytes([{"ID": sid, "New_Price_Per_Hr": 1250.0},
                                                                         {"ID": unknown, "New_Price_Per_Hr": 1250.0}]),
                                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["success_count"], r.json()["failed_count"]), (1, 1))
        with SessionLocal() as db:
            self.assertEqual(db.get(Student, sid).price_per_hr, 1250.0)

    def test_24_batched_student_stubs_and_master_inserts(self):
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            ["971001", "Existing Master", "ENG"],
        )
        fawry_bridge.invalidate_student_cache()
        inserted = fawry_bridge.insert_student_master_strict_many([
            {"student_id": 971001, "full_name": "Must Not Overwrite", "college": "ENG"},
            {"student_id": 971002, "full_name": "New Master One", "college": "ENG"},
            {"student_id": 971003, "full_name": "New Master Two", "college": "ENG", "email": " two@nu.edu.eg "},
        ])
        self.assertEqual(inserted, {971002, 971003})
        self.assertEqual(fawry_bridge.get_student(971001, force_refresh=True).full_name, "Existing Master")
        self.assertEqual(fawry_bridge.get_student(971003, force_refresh=True).full_name, "New Master Two")

        # Stubs: one already in A/R, two only in Fawry, one unknown anywhere
        with SessionLocal() as db:
            if not db.get(Student, 971001):
                db.add(Student(id=971001, name=None, college=None, level="UG", price_per_hr=900.0))
                db.commit()
        with SessionLocal() as db:
            present = fawry_bridge.ensure_ar_student_stubs(db, [971001, 971002, 971003, 971099, 971002])
            db.commit()
        self.assertEqual(present, {971001, 971002, 971003})
        with SessionLocal() as db:
            self.assertEqual(db.get(Student, 971001).price_per_hr, 900.0)
            self.assertIsNotNone(db.get(Student, 971002))
            self.assertIsNone(db.get(Student, 971099))

    def test_25_reconciliation_analyze_reads_only_export_students(self):
        from datetime import date

        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        fb = get_auth_store()._backend
        for sid, nm in ((972003, "Fawry Only Student"), (972004, "Local Only Master Name")):
            fb.execute_write("INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
                             [str(sid), nm, "ENG"])
        fawry_bridge.invalidate_student_cache()
        with SessionLocal() as db:
            for sid in (972001, 972002, 972004):
                if not db.get(Student, sid):
                    db.add(Student(id=sid, name=f"Recon {sid}", college="ENG", level="UG", price_per_hr=1000.0))
            db.flush()
            for n, (sid, amt) in enumerate(((972001, 5000.0), (972002, 5000.0), (972004, 700.0))):
                db.add(Transaction(reference_no=f"INV-RC{n:04d}", student_id=sid, transaction_type="Invoice", description="Tuition",
                                   debit=amt, credit=0.0, currency="EGP", entry_date=date(2030, 2, 1), term="Spring", academic_year=2030))
            db.add(DisputeLog(student_id=972002, is_disputed=True, notes="Waiting on bank", updated_by="tester"))
            db.commit()

        export = pd.DataFrame([
            {"PEOPLE_ORG_ID": 972001, "FIRST_NAME": "A", "LAST_NAME": "One", "CHARGE_CREDIT_TYPE": "C", "AMOUNT": 5000,
             "ENTRY_DATE": "2030-02-01", "CRG_CRD_DESC": "Tuition", "CHARGE_CREDIT_CODE": "TUIT", "ACADEMIC_TERM": "SPRING", "ACADEMIC_YEAR": 2030},
            {"PEOPLE_ORG_ID": 972002, "FIRST_NAME": "B", "LAST_NAME": "Two", "CHARGE_CREDIT_TYPE": "C", "AMOUNT": 5500,
             "ENTRY_DATE": "2030-02-01", "CRG_CRD_DESC": "Tuition", "CHARGE_CREDIT_CODE": "TUIT", "ACADEMIC_TERM": "SPRING", "ACADEMIC_YEAR": 2030},
            {"PEOPLE_ORG_ID": 972003, "FIRST_NAME": "C", "LAST_NAME": "Three", "CHARGE_CREDIT_TYPE": "C", "AMOUNT": 800,
             "ENTRY_DATE": "2030-02-01", "CRG_CRD_DESC": "Tuition", "CHARGE_CREDIT_CODE": "TUIT", "ACADEMIC_TERM": "SPRING", "ACADEMIC_YEAR": 2030},
            {"PEOPLE_ORG_ID": 972099, "FIRST_NAME": "X", "LAST_NAME": "Unknown", "CHARGE_CREDIT_TYPE": "C", "AMOUNT": 900,
             "ENTRY_DATE": "2030-02-01", "CRG_CRD_DESC": "Tuition", "CHARGE_CREDIT_CODE": "TUIT", "ACADEMIC_TERM": "SPRING", "ACADEMIC_YEAR": 2030},
        ]).to_csv(index=False).encode()
        form = {
            "target_term": "Spring", "target_year": "2030", "recon_mode": "PowerCampus", "cohort_scope": "Active Local Student Cohort Only",
            "id_col": "PEOPLE_ORG_ID", "fname_col": "FIRST_NAME", "lname_col": "LAST_NAME", "type_col": "CHARGE_CREDIT_TYPE",
            "amount_col": "AMOUNT", "date_col": "ENTRY_DATE", "desc_col": "CRG_CRD_DESC", "code_col": "CHARGE_CREDIT_CODE",
            "term_col": "ACADEMIC_TERM", "year_col": "ACADEMIC_YEAR",
        }
        r = self.client.post("/api/reconciliation/analyze", headers=editor_hdr, data=form,
                             files={"file": ("pc.csv", export, "text/csv")})
        self.assertEqual(r.status_code, 200, r.content)
        j = r.json()
        self.assertEqual([m["student_id"] for m in j["matched"]], ["972001"])
        self.assertEqual([(m["student_id"], m["discrepancy"], m["is_disputed"], m["dispute_notes"]) for m in j["mismatched"]],
                         [("972002", 500.0, True, "Waiting on bank")])
        # Fawry-only student stays in the "active local" cohort; the unknown ID is dropped
        self.assertEqual([m["student_id"] for m in j["missing_local"]], ["972003"])
        missing_ext = {m["student_id"]: m for m in j["missing_ext"]}
        self.assertIn("972004", missing_ext)
        self.assertEqual(missing_ext["972004"]["name"], "Local Only Master Name")

    def test_26_postings_keep_lookups_cache_unless_a_new_year_appears(self):
        from models import note_transaction_years

        get_static_lookups.cache_clear()
        _, _, years = get_static_lookups()
        self.assertEqual(get_static_lookups.cache_info().currsize, 1)
        known = years[0]

        note_transaction_years([known, {"academic_year": known}, None, "bad"])
        self.assertEqual(get_static_lookups.cache_info().currsize, 1, "same-year posting must keep the cache")

        note_transaction_years([max(years) + 50])
        self.assertEqual(get_static_lookups.cache_info().currsize, 0, "a new year must clear the cache")

        # Nothing cached: nothing to do (and no query)
        note_transaction_years([known])
        self.assertEqual(get_static_lookups.cache_info().currsize, 0)

    def test_27_api_responses_carry_server_timing_and_a_log_line(self):
        import re as _re
        import request_timing

        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        with self.assertLogs(request_timing.request_logger, level="INFO") as logs:
            r = self.client.get("/api/statement/search?sid=972001", headers=editor_hdr)
        self.assertEqual(r.status_code, 200, r.content)
        timing = r.headers.get("server-timing", "")
        self.assertRegex(timing, r"^app;dur=\d+(\.\d+)?")
        db_count = _re.search(r'db;desc="A/R DB x(\d+)"', timing)
        self.assertIsNotNone(db_count, timing)
        self.assertGreater(int(db_count.group(1)), 0)
        self.assertIn('fawry;desc="Fawry x', timing)  # counted on the background thread too
        self.assertRegex(r.headers.get("x-response-time", ""), r"^\d+ms$")

        rec = logs.records[-1]
        self.assertEqual((rec.http_method, rec.route, rec.status), ("GET", "/api/statement/search", 200))
        self.assertGreater(rec.db_queries, 0)

        # Route templates keep student IDs out of the log
        with self.assertLogs(request_timing.request_logger, level="INFO") as logs:
            self.client.get("/api/explorer/profile/972001", headers=editor_hdr)
        self.assertEqual(logs.records[-1].route, "/api/explorer/profile/{student_id}")

        # Non-API paths are left alone
        self.assertNotIn("server-timing", self.client.get("/health").headers)

    def test_28_daily_fawry_check_finds_unposted_days_and_vanished_links(self):
        from datetime import date
        from unittest.mock import patch

        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        fb = get_auth_store()._backend
        sid = 973001

        def fawry_row(ref, day, price, student=str(sid), mapping="Tuition", settled=1, item="Tuition"):
            fb.execute_write(
                """
                INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount,
                    payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
                VALUES (?, ?, ?, ?, ?, 'PAID', ?, ?, ?, 'CIB', 'Valid', ?)
                """,
                [ref, day, student, price, price, item, price, mapping, settled],
            )

        fawry_row("DC-POSTED", "2031-03-01 10:00:00", 1000)
        fawry_row("DC-MISS", "2031-03-01 11:00:00", 300)
        fawry_row("DC-MISS", "2031-03-01 11:00:00", 200, item="Lab")       # two items, one payment
        fawry_row("DC-COPY", "2031-03-02", 700)                            # legacy copied row
        fawry_row("DC-UNSETTLED", "2031-03-01", 999, settled=0)            # not settled yet: ignored
        fawry_row("DC-FEES", "2031-03-01", 999, mapping="Other Fees")      # not tuition: ignored
        fawry_row("DC-RECENT", "2031-03-19", 999)                          # inside the grace days
        fawry_row("DC-NOID", "2031-03-03", 400, student="ABC")             # can't be posted

        def check():
            r = self.client.get("/api/reconciliation/daily-check?as_of=2031-03-20", headers=editor_hdr)
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()

        before = check()
        with SessionLocal() as db:
            db.add(PaymentLink(fawry_ref="DC-POSTED", reference_no="PAY-DC-POSTED", student_id=sid, term="Spring",
                               academic_year=2030, currency="EGP", batch_id="DC-BATCH", created_by="tester"))
            db.add(PaymentLink(fawry_ref="DC-VANISHED", reference_no="PAY-DC-VANISHED", student_id=sid, term="Spring",
                               academic_year=2030, currency="EGP", batch_id="DC-BATCH", created_by="tester"))
            db.add(Transaction(reference_no="PAY-DC-COPY", student_id=sid, transaction_type="Payment Receipt",
                               description="copied", debit=0.0, credit=700.0, currency="EGP",
                               entry_date=date(2031, 3, 2), term="Spring", academic_year=2030,
                               pc_receipt_number="FAWRY:DC-COPY", batch_id="DC-BATCH"))
            db.commit()
        try:
            j = check()
            self.assertEqual((j["start_date"], j["end_date"]), ("2031-02-16", "2031-03-17"))
            self.assertFalse(j["ok"])
            self.assertEqual([d["date"] for d in j["days"]], ["2031-03-01", "2031-03-02"])
            day1 = j["days"][0]
            self.assertEqual((day1["fawry_count"], day1["fawry_amount"]), (2, 1500.0))
            self.assertEqual((day1["posted_count"], day1["posted_amount"]), (1, 1000.0))
            self.assertEqual((day1["unposted_count"], day1["unposted_amount"]), (1, 500.0))
            self.assertEqual((j["days"][1]["posted_count"], j["days"][1]["unposted_count"]), (1, 0))
            self.assertEqual([d["date"] for d in j["unposted_days"]], ["2031-03-01"])
            self.assertEqual((j["unposted_count"], j["unposted_amount"]), (1, 500.0))
            self.assertEqual(j["no_student_id_count"], 1)
            self.assertEqual(j["vanished_count"], before["vanished_count"] + 1)
            self.assertNotIn(str(sid), json.dumps(j))  # totals only, no student data

            # The scheduled form: off without a server token, then token-checked
            r = self.client.get("/api/reconciliation/daily-check/scheduled", headers={"X-Check-Token": "x"})
            self.assertEqual(r.status_code, 404)
            with patch.dict(os.environ, {"DAILY_CHECK_TOKEN": "right-token"}):
                r = self.client.get("/api/reconciliation/daily-check/scheduled", headers={"X-Check-Token": "wrong"})
                self.assertEqual(r.status_code, 401)
                r = self.client.get("/api/reconciliation/daily-check/scheduled", headers={"X-Check-Token": "right-token"})
                self.assertEqual(r.status_code, 200, r.content)
                self.assertIn("ok", r.json())
                self.assertNotIn("days", r.json())

            # Each scheduled run is stored (totals only) for the Reconciliation page;
            # a back-dated manual check (as_of) is a what-if and is not stored.
            last = self.client.get("/api/reconciliation/daily-check/last", headers=editor_hdr)
            self.assertEqual(last.status_code, 200, last.content)
            sched = last.json()["scheduled"]
            self.assertIsNotNone(sched)
            self.assertEqual(sched["source"], "scheduled")
            self.assertIn("run_at", sched)
            self.assertIn("unposted_count", sched)
            self.assertNotIn(str(sid), json.dumps(last.json()))
            self.assertIsNone(last.json()["manual"])

            with patch("api.reconciliation.fawry_daily_check.run_check", side_effect=RuntimeError("db down")):
                with patch.dict(os.environ, {"DAILY_CHECK_TOKEN": "right-token"}):
                    r = self.client.get("/api/reconciliation/daily-check/scheduled", headers={"X-Check-Token": "right-token"})
                self.assertEqual(r.status_code, 503)
            failed = self.client.get("/api/reconciliation/daily-check/last", headers=editor_hdr).json()["scheduled"]
            self.assertFalse(failed["ok"])
            self.assertIn("error", failed)
        finally:
            with SessionLocal() as db:
                db.query(PaymentLink).filter(PaymentLink.batch_id == "DC-BATCH").delete(synchronize_session=False)
                db.query(Transaction).filter(Transaction.batch_id == "DC-BATCH").delete(synchronize_session=False)
                db.commit()

    def test_29_full_detailed_log_screen_view_is_capped_but_excel_is_not(self):
        from unittest.mock import patch
        import api.reports as reports

        from datetime import date

        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 974001
        with SessionLocal() as db:
            if not db.get(Student, sid):
                db.add(Student(id=sid, name="Report Cap Student", college="ENG", level="UG", price_per_hr=1000.0))
            db.add_all([
                Transaction(reference_no=f"INV-CAP{i}", student_id=sid, transaction_type="Invoice", description="Tuition",
                            debit=100.0 * (i + 1), credit=0.0, currency="EGP", entry_date=date(2032, 2, 1 + i),
                            term="Spring", academic_year=2032, batch_id="CAP-BATCH")
                for i in range(5)
            ])
            db.commit()
        self.addCleanup(self._delete_batch_rows, "CAP-BATCH")
        url = "/api/reports/generate?format=Full Detailed Log&years=2032"
        full = self.client.get(url, headers=editor_hdr).json()
        n = full["total_rows"]
        self.assertEqual(n, 5)
        self.assertEqual(len(full["data"]), n)
        self.assertNotIn("truncated", full)

        with patch.object(reports, "VIEW_ROW_LIMIT", 3):
            capped = self.client.get(url, headers=editor_hdr).json()
            xlsx = self.client.get(url.replace("/generate", "/excel"), headers=editor_hdr)
        self.assertTrue(capped["truncated"])
        self.assertEqual((capped["row_limit"], capped["total_rows"], len(capped["data"])), (3, n, 3))
        self.assertEqual(capped["data"], full["data"][:3])
        expected_debit = round(sum(float(r["Debit (EGP)"] or 0) for r in full["data"]), 2)
        self.assertAlmostEqual(capped["totals"]["Debit (EGP)"], expected_debit, places=2)
        self.assertEqual(xlsx.status_code, 200)
        self.assertEqual(len(pd.read_excel(io.BytesIO(xlsx.content))), n)

        # Summary reports are never capped
        with patch.object(reports, "VIEW_ROW_LIMIT", 1):
            summary = self.client.get("/api/reports/generate?format=Accounting Summary&years=2032", headers=editor_hdr).json()
        self.assertNotIn("truncated", summary)

    @staticmethod
    def _delete_batch_rows(batch_id):
        with SessionLocal() as db:
            db.query(Transaction).filter(Transaction.batch_id == batch_id).delete(synchronize_session=False)
            db.commit()

    def test_30_cookie_session_direct_ticket_and_proxy_ip(self):
        from http.cookies import SimpleCookie
        from types import SimpleNamespace
        from unittest.mock import patch
        from api.auth import SESSION_COOKIE
        from security import get_client_ip

        email = "cookie_user@nu.edu.eg"
        auth_store = get_auth_store()
        if auth_store.get_login_by_email(email) is None:
            auth_store.create_user(email, hash_pw("CookiePass123!"), "operator", "test_seed")

        # Login in cookie mode: the token goes into an httpOnly cookie, not the body
        r = self.client.post("/api/auth/token", data={"username": email, "password": "CookiePass123!"},
                             headers={"X-AR-Session": "cookie"})
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual((body["access_token"], body["token_type"]), ("", "cookie"))
        self.assertGreater(body["expires_at"], 0)
        jar = SimpleCookie()
        jar.load(r.headers["set-cookie"])
        morsel = jar[SESSION_COOKIE]
        self.assertTrue(morsel["httponly"])
        self.assertEqual((morsel["path"], morsel["samesite"].lower()), ("/api", "strict"))
        self.assertFalse(morsel["secure"])  # plain http in tests
        cookie = {"Cookie": f"{SESSION_COOKIE}={morsel.value}"}

        # The cookie works with the app header, and not without it
        me = self.client.get("/api/auth/me", headers={**cookie, "X-AR-Client": "1"})
        self.assertEqual(me.status_code, 200, me.content)
        self.assertEqual(me.json()["username"], email)
        self.assertEqual(self.client.get("/api/auth/me", headers=cookie).status_code, 401)

        # Behind Cloud Run's https front end the cookie is Secure
        r2 = self.client.post("/api/auth/token", data={"username": email, "password": "CookiePass123!"},
                              headers={"X-AR-Session": "cookie", "X-Forwarded-Proto": "https"})
        self.assertIn("secure", r2.headers["set-cookie"].lower())

        # Direct ticket: works as Bearer for long calls, never as the cookie, can't mint another
        t = self.client.post("/api/auth/direct-ticket", headers={**cookie, "X-AR-Client": "1"})
        self.assertEqual(t.status_code, 200, t.content)
        ticket = t.json()["ticket"]
        self.assertEqual(t.json()["expires_in"], 600)
        bearer = {"Authorization": f"Bearer {ticket}"}
        self.assertEqual(self.client.get("/api/auth/me", headers=bearer).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={ticket}",
                                                                   "X-AR-Client": "1"}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/direct-ticket", headers=bearer).status_code, 403)

        # Logout clears the cookie and revokes the session (and its tickets)
        out = self.client.post("/api/auth/logout", headers={**cookie, "X-AR-Client": "1"})
        self.assertEqual(out.status_code, 200, out.content)
        cleared = SimpleCookie()
        cleared.load(out.headers["set-cookie"])
        self.assertEqual(cleared[SESSION_COOKIE].value, "")
        self.assertEqual(self.client.get("/api/auth/me", headers={**cookie, "X-AR-Client": "1"}).status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me", headers=bearer).status_code, 401)

        # Without the cookie header the old Bearer login still works (tests, scripts)
        legacy = self.client.post("/api/auth/token", data={"username": email, "password": "CookiePass123!"})
        self.assertTrue(legacy.json()["access_token"])
        self.assertNotIn("set-cookie", legacy.headers)

        # Client IP: one more proxy hop is trusted only with Vercel's secret header
        def req(headers):
            return SimpleNamespace(headers={k.lower(): v for k, v in headers.items()}, client=None)

        xff = {"X-Forwarded-For": "203.0.113.7, 76.76.21.1"}
        with patch.dict(os.environ, {"ORIGIN_SECRET": "s3cret", "TRUSTED_PROXY_COUNT": "1"}):
            self.assertEqual(get_client_ip(req(xff)), "76.76.21.1")
            self.assertEqual(get_client_ip(req({**xff, "X-Origin-Secret": "wrong"})), "76.76.21.1")
            self.assertEqual(get_client_ip(req({**xff, "X-Origin-Secret": "s3cret"})), "203.0.113.7")
        with patch.dict(os.environ, {"ORIGIN_SECRET": "", "TRUSTED_PROXY_COUNT": "1"}):
            self.assertEqual(get_client_ip(req({**xff, "X-Origin-Secret": ""})), "76.76.21.1")

    def test_31_root_routes_answer_without_a_redirect(self):
        # Behind the /api proxy a slash redirect would point at Cloud Run's own host
        # and lose the session cookie, so these must answer directly.
        hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        for path in ("/api/lookups", "/api/lookups/", "/api/policies", "/api/policies/"):
            self.assertEqual(self.client.get(path, headers=hdr).status_code, 200, path)

    def test_32_bm_usd_deposits_post_as_tuition_links(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 963201
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR IGNORE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "BM Deposit Student", "EEE"],
        )
        deposits = [
            # ref, value_date, transaction_date, amount, student_id, id_status
            ("BMT-OK-1", "2033-02-10", "2033-02-09", 1500.0, str(sid), "Valid"),
            ("BMT-OK-2", None, "2033-02-12", 250.5, str(sid), "Valid"),
            ("BMT-NOID", "2033-02-11", None, 900.0, "", "Not Found"),
            ("BMT-UNMATCHED", "2033-02-11", None, 700.0, "999999", "Invalid"),
        ]
        for ref, vd, td, amt, s, st in deposits:
            fb.execute_write(
                """INSERT OR REPLACE INTO foreign_transactions
                   (reference_number, value_date, transaction_date, amount, currency, student_id,
                    extracted_name, deposit_method, description, id_status)
                   VALUES (?, ?, ?, ?, 'USD', ?, 'BM NAME', 'Cash Deposit', 'Cash deposit desc', ?)""",
                [ref, vd, td, amt, s, st],
            )

        prev = self.client.post("/api/fawry-sync/preview", headers=editor_hdr, json={
            "source": "bm", "start_date": "2033-02-01", "end_date": "2033-02-28"})
        self.assertEqual(prev.status_code, 200, prev.content)
        body = prev.json()
        rows = {r["reference_number"]: r for r in body["pending"]}
        self.assertEqual(set(rows), {"BMT-OK-1", "BMT-OK-2", "BMT-NOID", "BMT-UNMATCHED"})
        self.assertTrue(rows["BMT-OK-1"]["postable"])
        self.assertEqual(rows["BMT-OK-2"]["payment_date"], "2033-02-12")  # no value date -> transaction date
        self.assertFalse(rows["BMT-NOID"]["postable"])
        self.assertIn("No student ID", rows["BMT-NOID"]["block_reason"])
        self.assertFalse(rows["BMT-UNMATCHED"]["postable"])
        self.assertEqual(body["total_pending_by_currency"], {"USD": 1750.5})
        self.assertEqual(body["unmatched_student_count"], 2)
        self.assertTrue(all(r["currency"] == "USD" and r["mapping"] == "Tuition" for r in body["pending"]))

        post = self.client.post("/api/fawry-sync/post", headers=admin_hdr, json={
            "source": "bm", "term": "Spring", "year": 2033,
            "reference_numbers": ["BMT-OK-1", "BMT-OK-2", "BMT-NOID", "BMT-UNMATCHED"]})
        self.assertEqual(post.status_code, 200, post.content)
        res = post.json()
        self.assertEqual(res["posted_count"], 2)
        self.assertEqual(res["skipped_count"], 2)
        self.assertEqual(res["totals_by_currency"], {"USD": 1750.5})
        self.assertTrue(res["batch_id"].startswith("BM-SYNC"))

        # Posting again changes nothing; the preview now counts them as synced.
        again = self.client.post("/api/fawry-sync/post", headers=admin_hdr, json={
            "source": "bm", "term": "Spring", "year": 2033, "reference_numbers": ["BMT-OK-1"]})
        self.assertEqual(again.json()["posted_count"], 0)
        prev2 = self.client.post("/api/fawry-sync/preview", headers=editor_hdr, json={
            "source": "bm", "start_date": "2033-02-01", "end_date": "2033-02-28"}).json()
        self.assertEqual(prev2["already_synced_count"], 2)
        # A Fawry preview never shows BM deposits.
        fawry_prev = self.client.post("/api/fawry-sync/preview", headers=editor_hdr, json={
            "start_date": "2033-02-01", "end_date": "2033-02-28", "mapping": "All", "settled_only": False}).json()
        self.assertFalse(any(r["reference_number"].startswith("BMT-") for r in fawry_prev["pending"]))

        # The statement shows them as USD tuition credits, read live.
        stmt = self.client.get(f"/api/statement/search?sid={sid}", headers=editor_hdr).json()
        usd = {t["currency"]: t for t in stmt["currency_totals"]}["USD"]
        self.assertEqual(usd["total_credit"], 1750.5)
        descs = [t["Description"] for t in stmt["transactions"]]
        self.assertTrue(any(d.startswith("Tuition | Bank: Banque Misr | Ref: BMT-OK-1") for d in descs), descs)
        self.assertEqual(self.client.get(f"/api/statement/pdf?sid={sid}", headers=editor_hdr).status_code, 200)

        # Linked BM deposits count as present for the missing-payments check...
        missing = self.client.get("/api/reconciliation/missing-fawry-payments", headers=editor_hdr).json()
        self.assertFalse(any(i["fawry_ref"].startswith("BM:BMT-") for i in missing["items"]))
        # ...until the deposit loses its student match in the payments database.
        fb.execute_write("UPDATE foreign_transactions SET id_status = 'Invalid' WHERE reference_number = 'BMT-OK-2'")
        missing = self.client.get("/api/reconciliation/missing-fawry-payments", headers=editor_hdr).json()
        gone = [i for i in missing["items"] if i["fawry_ref"] == "BM:BMT-OK-2"]
        self.assertEqual(len(gone), 1)
        self.assertIn("BM deposit", gone[0]["fawry_status"])
        stmt = self.client.get(f"/api/statement/search?sid={sid}", headers=editor_hdr).json()
        self.assertEqual({t["currency"]: t for t in stmt["currency_totals"]}["USD"]["total_credit"], 1500.0)

        # Deleting the batch unlinks them.
        self.assertEqual(self.client.delete(f"/api/batches/{res['batch_id']}", headers=admin_hdr).status_code, 200)
        prev3 = self.client.post("/api/fawry-sync/preview", headers=editor_hdr, json={
            "source": "bm", "start_date": "2033-02-01", "end_date": "2033-02-28"}).json()
        self.assertEqual(prev3["already_synced_count"], 0)

    def test_33_daily_check_covers_bm_deposits(self):
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 973301
        fb = get_auth_store()._backend
        for ref, vd, td, amt, s, st in [
            ("DCBM-POSTED", "2034-05-02", None, 1000.0, str(sid), "Valid"),
            ("DCBM-MISS", None, "2034-05-03", 400.0, str(sid), "Valid"),    # transaction date only
            ("DCBM-NOID", "2034-05-03", None, 250.0, "", "Not Found"),      # reported, not a failure
            ("DCBM-RECENT", "2034-05-19", None, 999.0, str(sid), "Valid"),  # inside the grace days
        ]:
            fb.execute_write(
                """INSERT OR REPLACE INTO foreign_transactions
                   (reference_number, value_date, transaction_date, amount, currency, student_id, id_status)
                   VALUES (?, ?, ?, ?, 'USD', ?, ?)""",
                [ref, vd, td, amt, s, st],
            )
        with SessionLocal() as db:
            db.add(PaymentLink(fawry_ref="BM:DCBM-POSTED", reference_no="PAY-DCBM-1", student_id=sid, term="Spring",
                               academic_year=2034, currency="USD", batch_id="DCBM-BATCH", created_by="tester"))
            db.commit()
        try:
            j = self.client.get("/api/reconciliation/daily-check?as_of=2034-05-20", headers=editor_hdr).json()
            bm = j["bm"]
            self.assertFalse(j["ok"])
            self.assertEqual(bm["currency"], "USD")
            self.assertEqual((bm["deposit_count"], bm["deposit_amount"]), (2, 1400.0))
            self.assertEqual((bm["unposted_count"], bm["unposted_amount"]), (1, 400.0))
            self.assertEqual([d["date"] for d in bm["unposted_days"]], ["2034-05-03"])
            self.assertEqual((bm["unmatched_count"], bm["unmatched_amount"]), (1, 250.0))
            self.assertNotIn(str(sid), json.dumps(j))  # totals only, no student data

            # Posting the missing one clears the BM gap; the unmatched one alone doesn't fail it.
            with SessionLocal() as db:
                db.add(PaymentLink(fawry_ref="BM:DCBM-MISS", reference_no="PAY-DCBM-2", student_id=sid, term="Spring",
                                   academic_year=2034, currency="USD", batch_id="DCBM-BATCH", created_by="tester"))
                db.commit()
            j = self.client.get("/api/reconciliation/daily-check?as_of=2034-05-20", headers=editor_hdr).json()
            self.assertEqual(j["bm"]["unposted_count"], 0)
            self.assertEqual(j["bm"]["unmatched_count"], 1)
            self.assertEqual(j["unposted_count"], 0)
            self.assertEqual(j["ok"], j["vanished_count"] == 0)
        finally:
            with SessionLocal() as db:
                db.query(PaymentLink).filter(PaymentLink.batch_id == "DCBM-BATCH").delete()
                db.commit()

    def test_34_linked_payment_only_reports_bm_search_dashboard_and_batch_currency(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 973401
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "Linked Only BM Student", "CS"],
        )
        fb.execute_write(
            """INSERT OR REPLACE INTO foreign_transactions
               (reference_number, value_date, transaction_date, amount, currency, student_id,
                extracted_name, deposit_method, description, id_status)
               VALUES (?, ?, ?, ?, 'USD', ?, 'Linked Only BM Student', 'Wire', 'Tuition wire', 'Valid')""",
            ["BM-REP-1", "2036-03-10", "2036-03-10", 800.0, str(sid)],
        )
        with SessionLocal() as db:
            db.add(PaymentLink(
                fawry_ref="BM:BM-REP-1", reference_no="PAY-REP-1", student_id=sid,
                term="Spring", academic_year=2036, currency="USD",
                batch_id="BM-SYNC-REP34", created_by="tester",
            ))
            db.commit()
        try:
            # Period Closing includes student with only a linked payment in the date range
            pc = self.client.get(
                "/api/reports/generate?format=Period%20Closing%20(Activity%20Summary)"
                "&terms=Spring&years=2036&start_date=2036-03-01&end_date=2036-03-31",
                headers=editor_hdr,
            )
            self.assertEqual(pc.status_code, 200, pc.content)
            pc_rows = [r for r in pc.json()["data"] if r.get("ID") == sid]
            self.assertEqual(len(pc_rows), 1)
            self.assertEqual((pc_rows[0]["Currency"], pc_rows[0]["Payments Received"]), ("USD", 800.0))

            # Accounting Summary includes student with linked payment even with 0 local transactions
            acc = self.client.get(
                "/api/reports/generate?format=Accounting%20Summary&terms=Spring&years=2036",
                headers=editor_hdr,
            )
            self.assertEqual(acc.status_code, 200, acc.content)
            acc_rows = [r for r in acc.json()["data"] if r.get("ID") == sid]
            self.assertEqual(len(acc_rows), 1)
            self.assertEqual((acc_rows[0]["Currency"], acc_rows[0]["Payments"]), ("USD", 800.0))

            # Statement bank filter finds BM deposits by bank name and by BM ref
            for needle in ("Banque Misr", "BM-REP-1"):
                stmt = self.client.get(
                    f"/api/statement/search?sid={sid}&bank={urlencode({'x': needle})[2:]}",
                    headers=editor_hdr,
                )
                self.assertEqual(stmt.status_code, 200, stmt.content)
                self.assertEqual(len(stmt.json()["transactions"]), 1)
                self.assertEqual(stmt.json()["transactions"][0]["Ref No"], "PAY-REP-1")

            # Dashboard ar_ids includes students who only have payment_links
            dash = self.client.get("/api/dashboard/metrics?term=Spring&year=2036", headers=editor_hdr)
            self.assertEqual(dash.status_code, 200, dash.content)
            self.assertGreater(dash.json()["metrics"]["total_payments"], 0.0)

            # Batch export includes Currency column for linked BM payments
            exp = self.client.get("/api/batches/export/BM-SYNC-REP34", headers=admin_hdr)
            self.assertEqual(exp.status_code, 200, exp.content)
            df_exp = pd.read_excel(io.BytesIO(exp.content))
            self.assertIn("Currency", df_exp.columns)
            self.assertEqual(df_exp.iloc[0]["Currency"], "USD")
        finally:
            with SessionLocal() as db:
                db.query(PaymentLink).filter(PaymentLink.batch_id == "BM-SYNC-REP34").delete()
                db.commit()

    def test_35_unsupported_bm_currency_and_trimmed_refs(self):
        admin_hdr = self._auth_header("policy_admin@nu.edu.eg", "AdminPass123!")
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        sid = 973501
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "Trimmed Ref Student", "ENG"],
        )
        fb.execute_write(
            """INSERT OR REPLACE INTO foreign_transactions
               (reference_number, value_date, transaction_date, amount, currency, student_id, id_status)
               VALUES (?, ?, ?, ?, 'EUR', ?, 'Valid')""",
            ["BM-EUR-1", "2035-06-02", "2035-06-02", 500.0, str(sid)],
        )
        fb.execute_write(
            """INSERT OR REPLACE INTO foreign_transactions
               (reference_number, value_date, transaction_date, amount, currency, student_id, id_status)
               VALUES (?, ?, ?, ?, 'USD', ?, 'Valid')""",
            ["  TRIM-BM-1  ", "2035-06-02", "2035-06-02", 300.0, str(sid)],
        )
        prev = self.client.post("/api/fawry-sync/preview", headers=editor_hdr, json={
            "source": "bm", "start_date": "2035-06-01", "end_date": "2035-06-30",
        }).json()
        by_ref = {r["reference_number"]: r for r in prev["pending"]}
        self.assertFalse(by_ref["BM-EUR-1"]["postable"])
        self.assertIn("Unsupported currency", by_ref["BM-EUR-1"]["block_reason"])
        self.assertTrue(by_ref["TRIM-BM-1"]["postable"])

        # Post trimmed ref and confirm it links and clears daily check (EUR is counted as unmatched/blocked, not unposted)
        post = self.client.post("/api/fawry-sync/post", headers=admin_hdr, json={
            "source": "bm", "term": "Summer", "year": 2035,
            "reference_numbers": ["TRIM-BM-1", "BM-EUR-1"],
        })
        self.assertEqual(post.status_code, 200, post.content)
        self.assertEqual(post.json()["posted_count"], 1)
        batch_id = post.json()["batch_id"]
        try:
            dc = self.client.get("/api/reconciliation/daily-check?as_of=2035-06-20", headers=editor_hdr).json()
            self.assertEqual(dc["bm"]["unposted_count"], 0)
            self.assertGreaterEqual(dc["bm"]["unmatched_count"], 1)
        finally:
            if batch_id:
                self.client.delete(f"/api/batches/{batch_id}", headers=admin_hdr)

    def test_36_dashboard_ar_analytics_payload(self):
        editor_hdr = self._auth_header("policy_editor@nu.edu.eg", "EditorPass123!")
        s_hold = 973601
        s_credit = 973602
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(s_hold), "Dash Hold Student", "CS"],
        )
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(s_credit), "Dash Credit Student", "BUS"],
        )
        fawry_bridge.invalidate_student_cache()
        fb.execute_write(
            """INSERT OR REPLACE INTO foreign_transactions
               (reference_number, value_date, transaction_date, amount, currency, student_id, id_status)
               VALUES (?, ?, ?, ?, 'USD', ?, 'Valid')""",
            ["DASH-BM-1", "2037-04-05", "2037-04-05", 200.0, str(s_hold)],
        )
        with SessionLocal() as db:
            sch_type = db.query(ScholarshipType).filter(ScholarshipType.name == "Dash Merit").first()
            if sch_type is None:
                sch_type = ScholarshipType(name="Dash Merit")
                db.add(sch_type)
                db.flush()
            sp = Sponsor(name="Dash Test Sponsor", sponsor_type="Corporate", is_active=True)
            db.add(sp)
            db.flush()
            db.add(SponsorTransaction(
                reference_no="SPC-DASH-1", sponsor_id=sp.id, student_id=s_hold,
                transaction_type="Sponsor Charge", description="Sponsor tuition",
                debit=4500.0, credit=0.0, currency="EGP",
                entry_date=_dt.date(2037, 4, 2), term="Spring", academic_year=2037,
            ))
            db.add(Student(id=s_hold, level="UG", is_sponsored=True, sponsor_name="Dash Test Sponsor"))
            db.add(Student(id=s_credit, level="PG"))
            db.add(FinancialStatusHistory(
                student_id=s_hold, status="Financial Hold", comment="Overdue",
                term="Spring", academic_year=2037, created_by="tester",
            ))
            db.add(DisputeLog(student_id=s_hold, is_disputed=True, notes="Check fee", updated_by="tester"))
            db.add_all([
                Transaction(
                    reference_no="INV-DASH-1", student_id=s_hold, transaction_type="Invoice",
                    description="Tuition", debit=20000.0, credit=0.0, currency="EGP",
                    entry_date=_dt.date(2037, 4, 1), term="Spring", academic_year=2037,
                ),
                Transaction(
                    reference_no="SCH-DASH-1", student_id=s_hold, scholarship_type_id=sch_type.id,
                    transaction_type="Discount", description="Dash Merit 25%",
                    debit=0.0, credit=5000.0, currency="EGP",
                    entry_date=_dt.date(2037, 4, 1), term="Spring", academic_year=2037,
                ),
                Transaction(
                    reference_no="PAY-DASH-L1", student_id=s_credit,
                    transaction_type="Payment Receipt", description="Advance",
                    debit=0.0, credit=3000.0, currency="EGP",
                    entry_date=_dt.date(2037, 4, 3), term="Spring", academic_year=2037,
                ),
            ])
            db.add(PaymentLink(
                fawry_ref="BM:DASH-BM-1", reference_no="PAY-DASH-BM1", student_id=s_hold,
                term="Spring", academic_year=2037, currency="USD",
                batch_id="BM-SYNC-DASH36", created_by="tester",
            ))
            db.commit()
        try:
            res = self.client.get("/api/dashboard/metrics?term=Spring&year=2037", headers=editor_hdr)
            self.assertEqual(res.status_code, 200, res.content)
            d = res.json()

            self.assertGreaterEqual(d["metrics"]["total_students"], 2)
            self.assertEqual(d["account_standing"]["partial"]["count"], 1)
            self.assertEqual(d["account_standing"]["credit"]["count"], 1)
            self.assertGreaterEqual(d["controls"]["holds_count"], 1)
            self.assertGreaterEqual(d["controls"]["disputes_count"], 1)
            self.assertGreater(d["controls"]["holds_balance"], 0)
            self.assertEqual(d["payment_channels"]["bm"]["count"], 1)
            self.assertEqual(d["payment_channels"]["bm"]["amount_usd"], 200.0)
            self.assertEqual(d["payment_channels"]["ledger"]["amount_egp"], 3000.0)

            curs = {c["currency"]: c for c in d["currency_summary"]}
            self.assertIn("EGP", curs)
            self.assertIn("USD", curs)
            self.assertEqual(curs["USD"]["payments"], 200.0)

            debtors = {x["student_id"]: x for x in d["top_debtors"]}
            self.assertIn(s_hold, debtors)
            self.assertTrue(debtors[s_hold]["has_hold"])
            self.assertTrue(debtors[s_hold]["is_disputed"])
            self.assertEqual(debtors[s_hold]["name"], "Dash Hold Student")

            sch_names = {s["name"] for s in d["scholarship_breakdown"]}
            self.assertIn("Dash Merit", sch_names)
            self.assertTrue(any(m["month"] == "2037-04" for m in d["monthly_cashflow"]))
            self.assertTrue(any(sp["name"] == "Dash Test Sponsor" for sp in d["sponsors_summary"]["top_sponsors"]))
            self.assertTrue(all("Collection_Rate" in b and "Students_Owing" in b for b in d["breakdown"]))
        finally:
            with SessionLocal() as db:
                db.query(PaymentLink).filter(PaymentLink.batch_id == "BM-SYNC-DASH36").delete()
                db.query(Transaction).filter(Transaction.reference_no.in_(["INV-DASH-1", "SCH-DASH-1", "PAY-DASH-L1"])).delete(synchronize_session=False)
                db.query(DisputeLog).filter(DisputeLog.student_id == s_hold).delete()
                db.query(FinancialStatusHistory).filter(FinancialStatusHistory.student_id == s_hold).delete()
                db.query(SponsorTransaction).filter(SponsorTransaction.reference_no == "SPC-DASH-1").delete()
                db.query(Sponsor).filter(Sponsor.name == "Dash Test Sponsor").delete()
                db.commit()
