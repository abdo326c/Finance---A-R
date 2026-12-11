import asyncio
import gzip
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

# Ensure isolated temp SQLite DBs if this file runs first
if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_fsmart_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_fsmart_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_fsmart_auth_", suffix=".db", delete=False)
    _AUTH_DB.close()
    os.environ["TURSO_DATABASE_URL"] = ""
    os.environ["TURSO_AUTH_TOKEN"] = ""
    os.environ["UG_TURSO_DATABASE_URL"] = ""
    os.environ["UG_TURSO_AUTH_TOKEN"] = ""
    os.environ["AUTH_TURSO_DATABASE_URL"] = ""
    os.environ["AUTH_TURSO_AUTH_TOKEN"] = ""
    os.environ["DB_URL"] = f"sqlite:///{_PG_DB.name}"
    os.environ["UG_DB_URL"] = f"sqlite:///{_UG_DB.name}"
    os.environ["AUTH_DB_URL"] = f"sqlite:///{_AUTH_DB.name}"
    os.environ["JWT_SECRET"] = "test-secret-fawry-smart-alloc-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import create_engine  # noqa: E402

import fawry_bridge  # noqa: E402
import main  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from linked_payments import query_links, resolve_links  # noqa: E402
from models import (  # noqa: E402
    PaymentLink,
    Student,
    SystemConfig,
    Transaction,
    get_engine,
    get_static_lookups,
    init_db,
    open_workspace_session,
    register_workspace_engine,
)


class _Response:
    def __init__(self, status_code: int, headers: list[tuple[bytes, bytes]], body: bytes):
        self.status_code = status_code
        self.headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in headers}
        if self.headers.get("content-encoding") == "gzip":
            self.content = gzip.decompress(body)
        else:
            self.content = body

    def json(self):
        return json.loads(self.content.decode("utf-8"))

    @property
    def text(self):
        return self.content.decode("utf-8", errors="replace")


class _AsgiClient:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, headers=None, body: bytes = b""):
        raw_path, _, query = path.partition("?")
        hdrs = [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in (headers or {}).items()]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "path": raw_path,
            "raw_path": raw_path.encode("latin1"),
            "query_string": query.encode("latin1"),
            "headers": hdrs,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
        }
        sent = False
        chunks: list[bytes] = []
        status_code = 500
        resp_headers: list[tuple[bytes, bytes]] = []

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(msg):
            nonlocal status_code, resp_headers
            if msg["type"] == "http.response.start":
                status_code = msg["status"]
                resp_headers = msg.get("headers", [])
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        return _Response(status_code, resp_headers, b"".join(chunks))

    def get(self, path: str, headers=None):
        return self.request("GET", path, headers=headers)

    def post(self, path: str, json_body=None, data=None, headers=None):
        hdrs = dict(headers or {})
        if json_body is not None:
            hdrs.setdefault("Content-Type", "application/json")
            body = json.dumps(json_body).encode("utf-8")
        elif isinstance(data, dict):
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
            body = urlencode(data).encode("utf-8")
        else:
            body = b""
        return self.request("POST", path, headers=hdrs, body=body)

    def put(self, path: str, json_body=None, headers=None):
        hdrs = dict(headers or {})
        hdrs.setdefault("Content-Type", "application/json")
        return self.request("PUT", path, headers=hdrs, body=json.dumps(json_body or {}).encode("utf-8"))

    def delete(self, path: str, headers=None):
        return self.request("DELETE", path, headers=headers)


class FawrySmartAllocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = _AsgiClient(main.app)
        cls._prev_pg_engine = get_engine("pg")
        cls._prev_ug_engine = get_engine("ug")

        pg_file = tempfile.NamedTemporaryFile(prefix="fsa_pg_", suffix=".db", delete=False)
        cls._pg_tmp_path = pg_file.name
        pg_file.close()
        ug_file = tempfile.NamedTemporaryFile(prefix="fsa_ug_", suffix=".db", delete=False)
        cls._ug_tmp_path = ug_file.name
        ug_file.close()

        cls._pg_eng = create_engine(f"sqlite:///{cls._pg_tmp_path}", connect_args={"check_same_thread": False})
        cls._ug_eng = create_engine(f"sqlite:///{cls._ug_tmp_path}", connect_args={"check_same_thread": False})
        register_workspace_engine("pg", cls._pg_eng)
        register_workspace_engine("ug", cls._ug_eng)

        get_static_lookups.cache_clear()
        get_dynamic_configs.cache_clear()
        init_db()

        cls.auth_store = get_auth_store()
        cls.admin_email = "fsa_admin@nu.edu.eg"
        cls.admin_pw = "FsaAdmin!2026"
        if not cls.auth_store.get_login_by_email(cls.admin_email):
            cls.auth_store.create_user(
                cls.admin_email,
                hash_pw(cls.admin_pw),
                "admin",
                "system",
                ar_role="admin",
                pg_role="admin",
                ug_role="admin",
                payments_role="admin",
            )
        r = cls.client.post("/api/auth/token", data={"username": cls.admin_email, "password": cls.admin_pw})
        assert r.status_code == 200, r.text
        cls.admin_token = r.json()["access_token"]

        cls._seed_data()

    @classmethod
    def tearDownClass(cls):
        register_workspace_engine("pg", cls._prev_pg_engine)
        register_workspace_engine("ug", cls._prev_ug_engine)
        get_static_lookups.cache_clear()
        get_dynamic_configs.cache_clear()
        for eng in (cls._pg_eng, cls._ug_eng):
            try:
                eng.dispose()
            except Exception:
                pass
        for path in (cls._pg_tmp_path, cls._ug_tmp_path):
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass

    @classmethod
    def _seed_data(cls):
        d = date(2026, 9, 10)
        with open_workspace_session("pg") as db:
            # Set Active Period to Fall 2026/2027 (tx_year=2026)
            for k, v in [("ACTIVE_ACADEMIC_YEAR", "2026/2027"), ("ACTIVE_TERM", "Fall")]:
                row = db.get(SystemConfig, k)
                if row:
                    row.value = v
                else:
                    db.add(SystemConfig(key=k, value=v))

            db.add(Student(id=950001, name="Omar Integration Bank", college="IT_CS", level="PG", nationality="Egyptian"))
            db.add(Student(id=950002, name="Laila Oldest First", college="ENG", level="PG", nationality="Egyptian"))
            db.add(Student(id=950003, name="Karim Multi Pay", college="BUS", level="PG", nationality="Egyptian"))
            db.add(Student(id=950004, name="Nour Mixed Fee", college="IT_CS", level="PG", nationality="Egyptian"))

            txs = [
                # 950001: Owes 3000 on Spring 2026 (prior) AND 5000 on Fall 2026 (active).
                Transaction(reference_no="FSA-1A", student_id=950001, transaction_type="Invoice", debit=3000, credit=0, currency="EGP", entry_date=date(2026, 2, 1), term="Spring", academic_year=2026),
                Transaction(reference_no="FSA-1B", student_id=950001, transaction_type="Invoice", debit=5000, credit=0, currency="EGP", entry_date=d, term="Fall", academic_year=2026),

                # 950002: Owes 4000 on Fall 2025 AND 5000 on Spring 2026 (two prior semesters).
                Transaction(reference_no="FSA-2A", student_id=950002, transaction_type="Invoice", debit=4000, credit=0, currency="EGP", entry_date=date(2025, 9, 15), term="Fall", academic_year=2025),
                Transaction(reference_no="FSA-2B", student_id=950002, transaction_type="Invoice", debit=5000, credit=0, currency="EGP", entry_date=date(2026, 2, 15), term="Spring", academic_year=2026),

                # 950003: Owes 3000 on Fall 2025 and 4000 on Spring 2026; receives TWO ADCB136 payments sequentially.
                Transaction(reference_no="FSA-3A", student_id=950003, transaction_type="Invoice", debit=3000, credit=0, currency="EGP", entry_date=date(2025, 9, 15), term="Fall", academic_year=2025),
                Transaction(reference_no="FSA-3B", student_id=950003, transaction_type="Invoice", debit=4000, credit=0, currency="EGP", entry_date=date(2026, 2, 15), term="Spring", academic_year=2026),

                # 950004: Owes 2000 on Fall 2025 and 3000 on Fall 2026; pays Tuition (2000) + Other Fees (500) on ADCB136
                Transaction(reference_no="FSA-4A", student_id=950004, transaction_type="Invoice", debit=2000, credit=0, currency="EGP", entry_date=date(2025, 9, 15), term="Fall", academic_year=2025),
                Transaction(reference_no="FSA-4B", student_id=950004, transaction_type="Invoice", debit=3000, credit=0, currency="EGP", entry_date=d, term="Fall", academic_year=2026),
            ]
            for t in txs:
                db.add(t)
            db.commit()

    def _hdr(self, ws: str = "pg") -> dict[str, str]:
        return {"Authorization": f"Bearer {self.admin_token}", "X-AR-Workspace": ws}

    def _fawry_rows(self):
        return [
            # REF-ADIB-1: 7000 EGP on ADIB64 -> settles Active Fall 2026 (5000) FIRST, remaining 2000 to Spring 2026
            {
                "reference_number": "REF-ADIB-1",
                "student_id": 950001,
                "payment_date": "2026-10-05",
                "bank": "NUADIB64",
                "item_name": "Tuition",
                "mapping": "Tuition",
                "item_price": 7000.0,
                "total_amount": 7000.0,
                "is_settled": True,
                "erp_batch_number": "B1",
            },
            # REF-ADCB-1: 6000 EGP on ADCB136 -> settles Oldest Fall 2025 (4000) FIRST, remaining 2000 to Spring 2026
            {
                "reference_number": "REF-ADCB-1",
                "student_id": 950002,
                "payment_date": "2026-10-06",
                "bank": "NUADCB136",
                "item_name": "Tuition",
                "mapping": "Tuition",
                "item_price": 6000.0,
                "total_amount": 6000.0,
                "is_settled": True,
                "erp_batch_number": "B2",
            },
            # REF-SEQ-1 & REF-SEQ-2 for 950003 on ADCB136 -> 3000 clears Fall 2025, next 3500 goes to Spring 2026
            {
                "reference_number": "REF-SEQ-1",
                "student_id": 950003,
                "payment_date": "2026-10-01",
                "bank": "ADCB136",
                "item_name": "Tuition",
                "mapping": "Tuition",
                "item_price": 3000.0,
                "total_amount": 3000.0,
                "is_settled": True,
                "erp_batch_number": "B3",
            },
            {
                "reference_number": "REF-SEQ-2",
                "student_id": 950003,
                "payment_date": "2026-10-03",
                "bank": "ADCB136",
                "item_name": "Tuition",
                "mapping": "Tuition",
                "item_price": 3500.0,
                "total_amount": 3500.0,
                "is_settled": True,
                "erp_batch_number": "B3",
            },
            # REF-MIX-1: multi-item Tuition (2000) + Other Fees (500) on ADCB136 -> pairs into Fall 2025
            {
                "reference_number": "REF-MIX-1",
                "student_id": 950004,
                "payment_date": "2026-10-07",
                "bank": "NUADCB136",
                "item_name": "Tuition",
                "mapping": "Tuition",
                "item_price": 2000.0,
                "total_amount": 2500.0,
                "is_settled": True,
                "erp_batch_number": "B4",
            },
            {
                "reference_number": "REF-MIX-1",
                "student_id": 950004,
                "payment_date": "2026-10-07",
                "bank": "NUADCB136",
                "item_name": "Transcript Fee",
                "mapping": "Other Fees",
                "item_price": 500.0,
                "total_amount": 2500.0,
                "is_settled": True,
                "erp_batch_number": "B4",
            },
        ]

    def _fawry_patches(self, rows):
        dir_map = {
            950001: SimpleNamespace(student_id=950001, full_name="Omar Integration Bank", name="Omar Integration Bank", college="IT_CS", program="PG", level="PG", nationality="Egyptian", email=None),
            950002: SimpleNamespace(student_id=950002, full_name="Laila Oldest First", name="Laila Oldest First", college="ENG", program="PG", level="PG", nationality="Egyptian", email=None),
            950003: SimpleNamespace(student_id=950003, full_name="Karim Multi Pay", name="Karim Multi Pay", college="BUS", program="PG", level="PG", nationality="Egyptian", email=None),
            950004: SimpleNamespace(student_id=950004, full_name="Nour Mixed Fee", name="Nour Mixed Fee", college="IT_CS", program="PG", level="PG", nationality="Egyptian", email=None),
        }

        def fetch_filtered(**kwargs):
            wanted = kwargs.get("refs")
            if wanted:
                s = set(wanted)
                return [r for r in rows if r["reference_number"] in s]
            return list(rows)

        def fetch_by_refs(refs):
            s = {str(x) for x in refs}
            return [r for r in rows if r["reference_number"] in s]

        return patch.multiple(
            fawry_bridge,
            is_fawry_connected=lambda: True,
            get_closed_periods=lambda: [],
            get_student_master_count=lambda: len(dir_map),
            fetch_fawry_payments=fetch_filtered,
            fetch_fawry_payments_by_refs=fetch_by_refs,
            get_students_by_ids=lambda ids: {int(k): v for k, v in dir_map.items() if int(k) in {int(i) for i in ids}},
            assert_periods_unlocked=lambda dates: None,
            fetch_bm_deposits_by_refs=lambda refs, **kw: [],
        )

    def test_01_preview_and_post_smart_bank_allocation(self):
        rows = self._fawry_rows()
        with self._fawry_patches(rows):
            prev = self.client.post(
                "/api/fawry-sync/preview",
                json_body={"source": "fawry", "mapping": "All", "limit": 50},
                headers=self._hdr("pg"),
            )
            self.assertEqual(prev.status_code, 200, prev.text)
            pdata = prev.json()
            self.assertEqual(pdata["active_term_banks"], ["ADIB64"])
            by_ref = {p["reference_number"]: p for p in pdata["pending"]}

            # ADIB64 settles active Fall 2026 first (5000), remainder to Spring 2026 (2000)
            self.assertEqual(by_ref["REF-ADIB-1"]["allocation_rule"], "active_first")
            self.assertEqual(
                by_ref["REF-ADIB-1"]["allocations"],
                [
                    {"term": "Fall", "academic_year": 2026, "amount": 5000.0},
                    {"term": "Spring", "academic_year": 2026, "amount": 2000.0},
                ],
            )

            # ADCB136 settles oldest Fall 2025 first (4000), remainder to Spring 2026 (2000)
            self.assertEqual(by_ref["REF-ADCB-1"]["allocation_rule"], "oldest_first")
            self.assertEqual(
                by_ref["REF-ADCB-1"]["allocations"],
                [
                    {"term": "Fall", "academic_year": 2025, "amount": 4000.0},
                    {"term": "Spring", "academic_year": 2026, "amount": 2000.0},
                ],
            )

            # Sequential ADCB136 payments for 950003: #1 clears Fall 2025, #2 goes to Spring 2026
            self.assertEqual(
                by_ref["REF-SEQ-1"]["allocations"],
                [{"term": "Fall", "academic_year": 2025, "amount": 3000.0}],
            )
            self.assertEqual(
                by_ref["REF-SEQ-2"]["allocations"],
                [{"term": "Spring", "academic_year": 2026, "amount": 3500.0}],
            )

            # Mixed Tuition (2000) + Other Fees (500) on ADCB136: Tuition -> Fall 2025, Other Fees -> Active Fall 2026
            self.assertEqual(
                by_ref["REF-MIX-1"]["allocations"],
                [
                    {"term": "Fall", "academic_year": 2025, "amount": 2000.0},
                    {"term": "Fall", "academic_year": 2026, "amount": 500.0},
                ],
            )

            # Post all 5 via allocation_mode="auto"
            post = self.client.post(
                "/api/fawry-sync/post",
                json_body={
                    "source": "fawry",
                    "term": "Fall",
                    "year": 2026,
                    "allocation_mode": "auto",
                    "reference_numbers": ["REF-ADIB-1", "REF-ADCB-1", "REF-SEQ-1", "REF-SEQ-2", "REF-MIX-1"],
                },
                headers=self._hdr("pg"),
            )
            self.assertEqual(post.status_code, 200, post.text)
            post_body = post.json()
            self.assertEqual(post_body["posted_count"], 5)
            self.assertEqual(post_body["split_count"], 3)
            self.assertEqual(post_body["auto_other_fees_count"], 1)
            batch_id = post_body["batch_id"]

            # Verify linked_payments term-filtered resolution & identity-map safety on same Session
            with open_workspace_session("pg") as db:
                fall25_lps = resolve_links(query_links(db, student_ids=[950002], terms=["Fall"], years=[2025]))
                self.assertEqual(len(fall25_lps), 1)
                self.assertEqual(fall25_lps[0].credit, 4000.0)
                self.assertIn("[Part 1/2]", fall25_lps[0].description)

                spring26_lps = resolve_links(query_links(db, student_ids=[950002], terms=["Spring"], years=[2026]))
                self.assertEqual(len(spring26_lps), 1)
                self.assertEqual(spring26_lps[0].credit, 2000.0)
                self.assertIn("[Part 2/2]", spring26_lps[0].description)

                # Subsequent unfiltered query in same Session returns ALL 2 slices (sum = 6000)
                all_lps = resolve_links(query_links(db, student_ids=[950002]))
                self.assertEqual(len(all_lps), 2)
                self.assertEqual(round(sum(lp.credit for lp in all_lps), 2), 6000.0)

                # Auto Other Fees invoice for 950004 was placed in active Fall 2026 on its payment date
                fee_tx = db.query(Transaction).filter_by(student_id=950004, transaction_type="Other Fees").one()
                self.assertEqual(
                    (fee_tx.term, fee_tx.academic_year, fee_tx.debit, fee_tx.entry_date),
                    ("Fall", 2026, 500.0, date(2026, 10, 7)),
                )

            # Verify Dashboard per-term metrics reflect exact split collected totals (Fall 2025 = 4000+3000+2000 = 9000)
            dash = self.client.get("/api/dashboard/metrics?term=Fall&year=2025", headers=self._hdr("pg"))
            self.assertEqual(dash.status_code, 200, dash.text)
            self.assertAlmostEqual(dash.json()["metrics"]["total_payments"], 9000.0, places=2)

            # Reversing batch cleanly deletes all split links & fee invoices
            del_res = self.client.delete(f"/api/batches/{batch_id}", headers=self._hdr("pg"))
            self.assertEqual(del_res.status_code, 200, del_res.text)
            with open_workspace_session("pg") as db:
                self.assertEqual(db.query(PaymentLink).filter_by(batch_id=batch_id).count(), 0)

    def test_02_update_integration_banks_for_future_banque_misr(self):
        # Add "Banque Misr" to active_term_banks and verify PG+UG sync + allocation rule flip
        upd = self.client.put(
            "/api/fawry-sync/allocation-config",
            json_body={"active_term_banks": ["ADIB64", "Banque Misr"]},
            headers=self._hdr("pg"),
        )
        self.assertEqual(upd.status_code, 200, upd.text)
        self.assertEqual(upd.json()["active_term_banks"], ["ADIB64", "Banque Misr"])

        # UG workspace should now also see the updated integration banks
        ug_status = self.client.get("/api/fawry-sync/status", headers=self._hdr("ug"))
        self.assertEqual(ug_status.status_code, 200)
        self.assertEqual(ug_status.json()["active_term_banks"], ["ADIB64", "Banque Misr"])

        bm_row = [
            {
                "reference_number": "REF-BM-FUT-1",
                "student_id": 950001,
                "payment_date": "2026-10-10",
                "bank": "Banque Misr Online",
                "item_name": "Tuition",
                "mapping": "Tuition",
                "item_price": 6000.0,
                "total_amount": 6000.0,
                "is_settled": True,
                "erp_batch_number": "B9",
            }
        ]
        with self._fawry_patches(bm_row):
            prev = self.client.post(
                "/api/fawry-sync/preview",
                json_body={"source": "fawry", "mapping": "All"},
                headers=self._hdr("pg"),
            )
            self.assertEqual(prev.status_code, 200)
            item = prev.json()["pending"][0]
            self.assertEqual(item["allocation_rule"], "active_first")
            self.assertEqual(
                item["allocations"],
                [
                    {"term": "Fall", "academic_year": 2026, "amount": 5000.0},
                    {"term": "Spring", "academic_year": 2026, "amount": 1000.0},
                ],
            )


if __name__ == "__main__":
    unittest.main()
