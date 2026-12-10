import asyncio
import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

# Ensure isolated temp SQLite DBs if this file runs first
if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_dual_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_dual_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_dual_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = "test-secret-dual-workspace-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import create_engine  # noqa: E402

import main  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from api.fawry_sync import _already_posted_refs, _bm_posted_refs  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from models import (  # noqa: E402
    PaymentLink,
    ScholarshipType,
    Student,
    TuitionPricePolicy,
    get_engine,
    get_static_lookups,
    init_db,
    is_workspace_configured,
    open_workspace_session,
    register_workspace_engine,
    workspace_context,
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


class _AsgiClient:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, headers=None, body: bytes = b"") -> _Response:
        raw_headers = [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in (headers or {}).items()]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path.split("?", 1)[0],
            "query_string": path.split("?", 1)[1].encode("latin1") if "?" in path else b"",
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }
        status_code = 500
        resp_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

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


class DualWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = _AsgiClient(main.app)
        cls._prev_pg_engine = get_engine("pg")
        cls._prev_ug_engine = get_engine("ug")

        pg_file = tempfile.NamedTemporaryFile(prefix="dual_iso_pg_", suffix=".db", delete=False)
        cls._pg_tmp_path = pg_file.name
        pg_file.close()
        ug_file = tempfile.NamedTemporaryFile(prefix="dual_iso_ug_", suffix=".db", delete=False)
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
        cls.admin_email = "dual_admin@nu.edu.eg"
        cls.admin_pw = "DualAdmin!2026"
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
        assert r.status_code == 200, r.content
        cls.admin_token = r.json()["access_token"]

    @classmethod
    def tearDownClass(cls):
        register_workspace_engine("pg", cls._prev_pg_engine)
        register_workspace_engine("ug", cls._prev_ug_engine)
        get_static_lookups.cache_clear()
        get_dynamic_configs.cache_clear()
        try:
            cls._pg_eng.dispose()
        except Exception:
            pass
        try:
            cls._ug_eng.dispose()
        except Exception:
            pass
        for path in (cls._pg_tmp_path, cls._ug_tmp_path):
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass

    def _hdr(self, ws: str, token: str | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token or self.admin_token}",
            "X-AR-Workspace": ws,
        }

    def test_01_both_workspaces_configured_and_invalid_header_rejected(self):
        self.assertTrue(is_workspace_configured("pg"))
        self.assertTrue(is_workspace_configured("ug"))
        bad = self.client.get("/api/lookups", headers={"Authorization": f"Bearer {self.admin_token}", "X-AR-Workspace": "phd"})
        self.assertEqual(bad.status_code, 400)

    def test_02_complete_data_and_config_isolation(self):
        # Create the same student ID independently in PG and UG
        with open_workspace_session("pg") as pg_db:
            if not pg_db.get(Student, 8801001):
                pg_db.add(Student(id=8801001, name="PG Student Only", level="PG", college="MBA", nationality="Egyptian"))
            if not pg_db.query(ScholarshipType).filter_by(name="PG Research Fellowship").first():
                pg_db.add(ScholarshipType(name="PG Research Fellowship"))
            pg_db.commit()

        with open_workspace_session("ug") as ug_db:
            if not ug_db.get(Student, 8801001):
                ug_db.add(Student(id=8801001, name="UG Student Only", level="UG", college="ENG", nationality="Egyptian", admit_year=2024))
            if not ug_db.query(ScholarshipType).filter_by(name="UG Honor Grant").first():
                ug_db.add(ScholarshipType(name="UG Honor Grant"))
            ug_db.commit()

        get_static_lookups.cache_clear()

        pg_lookups = self.client.get("/api/lookups", headers=self._hdr("pg")).json()
        ug_lookups = self.client.get("/api/lookups", headers=self._hdr("ug")).json()
        self.assertIn("PG Research Fellowship", pg_lookups["scholarships"])
        self.assertNotIn("UG Honor Grant", pg_lookups["scholarships"])
        self.assertIn("UG Honor Grant", ug_lookups["scholarships"])
        self.assertNotIn("PG Research Fellowship", ug_lookups["scholarships"])

        # Changing active period in one workspace syncs the shared calendar across BOTH PG & UG
        r_set = self.client.put(
            "/api/lookups/active-period",
            json_body={"academic_year": "2026/2027", "term": "Fall"},
            headers=self._hdr("ug"),
        )
        self.assertEqual(r_set.status_code, 200)
        with workspace_context("ug"):
            ug_cfg = get_dynamic_configs()
            self.assertEqual(ug_cfg["ACTIVE_ACADEMIC_YEAR"], "2026/2027")
            self.assertEqual(ug_cfg["ACTIVE_TERM"], "Fall")
        with workspace_context("pg"):
            pg_cfg = get_dynamic_configs()
            self.assertEqual(pg_cfg["ACTIVE_ACADEMIC_YEAR"], "2026/2027")
            self.assertEqual(pg_cfg["ACTIVE_TERM"], "Fall")

        # USD rate remains workspace-independent while calendar period is shared
        r_fx = self.client.put(
            "/api/lookups/usd-rate",
            json_body={"usd_to_egp": 52.5},
            headers=self._hdr("ug"),
        )
        self.assertEqual(r_fx.status_code, 200)
        self.assertEqual(self.client.get("/api/lookups", headers=self._hdr("ug")).json()["usd_to_egp"], 52.5)
        self.assertNotEqual(self.client.get("/api/lookups", headers=self._hdr("pg")).json()["usd_to_egp"], 52.5)

        # Same student ID holds completely separate student records in PG vs UG
        pg_prof = self.client.get("/api/explorer/profile/8801001", headers=self._hdr("pg")).json()
        ug_prof = self.client.get("/api/explorer/profile/8801001", headers=self._hdr("ug")).json()
        self.assertEqual(pg_prof["student"]["name"], "PG Student Only")
        self.assertEqual(ug_prof["student"]["name"], "UG Student Only")

    def test_03_separated_pg_and_ug_user_roles(self):
        # 1. UG-only operator
        res_c1 = self.client.post(
            "/api/admin/users",
            json_body={
                "username": "ug_only_op@nu.edu.eg",
                "password": "UserPass!123",
                "pg_role": "none",
                "ug_role": "operator",
                "payments_role": "none",
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(res_c1.status_code, 200, res_c1.content)
        tok1 = self.client.post("/api/auth/token", data={"username": "ug_only_op@nu.edu.eg", "password": "UserPass!123"})
        self.assertEqual(tok1.status_code, 200, tok1.content)
        body1 = tok1.json()
        self.assertEqual(body1["pg_role"], "none")
        self.assertEqual(body1["ug_role"], "operator")
        self.assertEqual(body1["available_workspaces"], ["ug"])
        t1 = body1["access_token"]

        self.assertEqual(self.client.get("/api/lookups", headers=self._hdr("ug", t1)).status_code, 200)
        self.assertEqual(self.client.get("/api/lookups", headers=self._hdr("pg", t1)).status_code, 403)
        # /me works regardless of active header
        self.assertEqual(self.client.get("/api/auth/me", headers=self._hdr("pg", t1)).status_code, 200)

        # 2. Split-role user: viewer in PG, admin in UG
        res_c2 = self.client.post(
            "/api/admin/users",
            json_body={
                "username": "split_pg_ug@nu.edu.eg",
                "password": "UserPass!123",
                "pg_role": "viewer",
                "ug_role": "admin",
                "payments_role": "none",
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(res_c2.status_code, 200, res_c2.content)
        tok2 = self.client.post("/api/auth/token", data={"username": "split_pg_ug@nu.edu.eg", "password": "UserPass!123"})
        self.assertEqual(tok2.status_code, 200)
        t2 = tok2.json()["access_token"]

        self.assertEqual(self.client.get("/api/admin/users", headers=self._hdr("pg", t2)).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/users", headers=self._hdr("ug", t2)).status_code, 200)

    def test_04_ug_pricing_strips_remedial_rates(self):
        # Save in UG workspace — remedial fields must be stripped to None
        r_ug = self.client.put(
            "/api/policies/pricing",
            json_body={
                "academic_year": "2025/2026",
                "items": [{
                    "college": "ENG",
                    "level": "UG",
                    "cohort": "2024",
                    "price_per_hr": 2100.0,
                    "remedial_price_per_hr": 999.0,
                    "remedial_price_per_hr_usd": 50.0,
                }],
            },
            headers=self._hdr("ug"),
        )
        self.assertEqual(r_ug.status_code, 200, r_ug.content)
        with open_workspace_session("ug") as ug_db:
            row = ug_db.query(TuitionPricePolicy).filter_by(academic_year="2025/2026", college="ENG", level="UG", cohort="2024").first()
            self.assertIsNotNone(row)
            self.assertEqual(row.price_per_hr, 2100.0)
            self.assertIsNone(row.remedial_price_per_hr)
            self.assertIsNone(row.remedial_price_per_hr_usd)

        # Save PG policy in PG workspace — remedial rates preserved
        r_pg = self.client.put(
            "/api/policies/pricing",
            json_body={
                "academic_year": "2025/2026",
                "items": [{
                    "college": "ENG",
                    "level": "PG",
                    "cohort": "ALL",
                    "price_per_hr": 3000.0,
                    "remedial_price_per_hr": 1500.0,
                }],
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(r_pg.status_code, 200, r_pg.content)
        with open_workspace_session("pg") as pg_db:
            row_pg = pg_db.query(TuitionPricePolicy).filter_by(academic_year="2025/2026", college="ENG", level="PG", cohort="ALL").first()
            self.assertIsNotNone(row_pg)
            self.assertEqual(row_pg.remedial_price_per_hr, 1500.0)

    def test_05_cross_workspace_fawry_and_bm_deduplication(self):
        with open_workspace_session("pg") as pg_db:
            if not pg_db.query(PaymentLink).filter_by(fawry_ref="FAW-XWS-001").first():
                pg_db.add(PaymentLink(
                    fawry_ref="FAW-XWS-001",
                    reference_no="PAY-990001",
                    student_id=8801001,
                    term="Spring",
                    academic_year=2026,
                    currency="EGP",
                ))
                pg_db.commit()

        with open_workspace_session("ug") as ug_db:
            if not ug_db.query(PaymentLink).filter_by(fawry_ref="BM:BM-XWS-002").first():
                ug_db.add(PaymentLink(
                    fawry_ref="BM:BM-XWS-002",
                    reference_no="PAY-990002",
                    student_id=8801001,
                    term="Spring",
                    academic_year=2026,
                    currency="USD",
                ))
                ug_db.commit()

        # From UG, Fawry ref linked in PG is reported as already posted
        with workspace_context("ug"), open_workspace_session("ug") as ug_db:
            self.assertIn("FAW-XWS-001", _already_posted_refs(ug_db, ["FAW-XWS-001"]))

        # From PG, BM ref linked in UG is reported as already posted
        with workspace_context("pg"), open_workspace_session("pg") as pg_db:
            self.assertIn("BM-XWS-002", _bm_posted_refs(pg_db, ["BM-XWS-002"]))


if __name__ == "__main__":
    unittest.main()
