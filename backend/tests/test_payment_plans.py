import asyncio
import gzip
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

# Ensure isolated temp SQLite DBs if this file runs first
if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_pp_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_pp_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_pp_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = "test-secret-payment-plans-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import create_engine  # noqa: E402

import main  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from models import (  # noqa: E402
    FinancialStatusHistory,
    PaymentPlanFeeLog,
    PowerCampusHoldState,
    Student,
    StudentStatus,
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


class PaymentPlansTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = _AsgiClient(main.app)
        cls._prev_pg_engine = get_engine("pg")
        cls._prev_ug_engine = get_engine("ug")

        pg_file = tempfile.NamedTemporaryFile(prefix="pp_iso_pg_", suffix=".db", delete=False)
        cls._pg_tmp_path = pg_file.name
        pg_file.close()
        ug_file = tempfile.NamedTemporaryFile(prefix="pp_iso_ug_", suffix=".db", delete=False)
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
        cls.admin_email = "pp_admin@nu.edu.eg"
        cls.admin_pw = "PPAdmin!2026"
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

        cls._seed_fixtures()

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
    def _seed_fixtures(cls):
        d0 = date(2026, 9, 10)
        with open_workspace_session("pg") as db:
            students = [
                Student(id=910001, name="Ali Paid", college="IT_CS", level="PG", nationality="Egyptian", is_sponsored=False),
                Student(id=910002, name="Sara Overdue", college="IT_CS", level="PG", nationality="Egyptian", is_sponsored=False),
                Student(id=910003, name="Omar Grace", college="ENG", level="PG", nationality="Egyptian", is_sponsored=False),
                Student(id=910004, name="Mona Sponsored", college="ENG", level="PG", nationality="Egyptian", is_sponsored=True, sponsor_name="Valeo"),
                Student(id=910005, name="John International", college="ENG", level="PG", nationality="American", is_sponsored=False),
                Student(id=910006, name="Tarek PriorDebt", college="BUS", level="PG", nationality="Egyptian", is_sponsored=False),
                Student(id=910007, name="Test Ignore", college="IT_CS", level="PG", nationality="Egyptian", is_sponsored=False),
            ]
            for s in students:
                db.add(s)
            db.add(StudentStatus(student_id=910007, term="Fall", academic_year=2026, status="Test"))

            txs = [
                # 910001: 10000 gross + 2000 Credit Hours Adj - 2000 Discount = 10000 Net; 1000 Other Fee; 11000 Paid -> 10000 toward tuition -> PAID
                Transaction(reference_no="PP-T1", student_id=910001, transaction_type="Invoice", debit=10000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T2", student_id=910001, transaction_type="Credit Hours Adjustment", debit=2000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T3", student_id=910001, transaction_type="Discount", debit=0, credit=2000, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T4", student_id=910001, transaction_type="Other Fees", debit=1000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T5", student_id=910001, transaction_type="Payment Receipt", debit=0, credit=11000, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),

                # 910002: 10000 tuition net, 5000 Other Fees (never added to tuition required!), paid 0 -> Inst1 (4000) overdue!
                Transaction(reference_no="PP-T6", student_id=910002, transaction_type="Invoice", debit=10000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T7", student_id=910002, transaction_type="Other Fees", debit=5000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),

                # 910003: 10000 tuition, paid 4000 (Inst1 paid!), Inst2 due Oct 15 + 7 grace (paid 0 -> grace on Oct 20!)
                Transaction(reference_no="PP-T8", student_id=910003, transaction_type="Invoice", debit=10000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T9", student_id=910003, transaction_type="Payment Receipt", debit=0, credit=4000, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),

                # 910004: Sponsored, owes 10000, unpaid -> excluded from hold & fees!
                Transaction(reference_no="PP-T10", student_id=910004, transaction_type="Invoice", debit=10000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),

                # 910005: USD student, 2000 USD tuition, paid 800 USD -> Inst1 (40% = 800 USD) PAID; Inst2 due Oct 15
                Transaction(reference_no="PP-T11", student_id=910005, transaction_type="Invoice", debit=2000, credit=0, currency="USD", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T12", student_id=910005, transaction_type="Payment Receipt", debit=0, credit=800, currency="USD", entry_date=d0, term="Fall", academic_year=2026),

                # 910006: Paid Fall Inst1 + Inst2 (10000), BUT has prior Spring 2026 arrears of 1500 EGP -> triggers prior arrears hold!
                Transaction(reference_no="PP-T13", student_id=910006, transaction_type="Invoice", debit=1500, credit=0, currency="EGP", entry_date=date(2026, 2, 1), term="Spring", academic_year=2025),
                Transaction(reference_no="PP-T14", student_id=910006, transaction_type="Invoice", debit=10000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
                Transaction(reference_no="PP-T15", student_id=910006, transaction_type="Payment Receipt", debit=0, credit=10000, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),

                # 910007: Test student should be excluded completely
                Transaction(reference_no="PP-T16", student_id=910007, transaction_type="Invoice", debit=5000, credit=0, currency="EGP", entry_date=d0, term="Fall", academic_year=2026),
            ]
            for t in txs:
                db.add(t)
            db.commit()

    def _hdr(self, ws: str = "pg") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.admin_token}",
            "X-AR-Workspace": ws,
        }

    def test_01_validation_and_plan_creation(self):
        bad_pct = self.client.post(
            "/api/payment-plans",
            json_body={
                "name": "Bad Plan",
                "term": "Fall",
                "academic_year": "2026/2027",
                "installments": [
                    {"seq": 1, "label": "Inst 1", "percentage": 40, "due_date": "2026-10-01", "grace_days": 5},
                    {"seq": 2, "label": "Inst 2", "percentage": 50, "due_date": "2026-11-01", "grace_days": 5},
                ],
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(bad_pct.status_code, 400)

        res = self.client.post(
            "/api/payment-plans",
            json_body={
                "name": "Fall 2026/2027 3-Installment Plan",
                "term": "Fall",
                "academic_year": "2026",
                "is_active": True,
                "tolerance_egp": 50.0,
                "tolerance_usd": 5.0,
                "late_fee_enabled": True,
                "late_fee_type": "fixed",
                "late_fee_amount_egp": 500.0,
                "late_fee_amount_usd": 25.0,
                "hold_enabled": True,
                "hold_fee_enabled": True,
                "hold_fee_amount_egp": 200.0,
                "hold_fee_amount_usd": 10.0,
                "exclude_sponsored": True,
                "include_prior_arrears": True,
                "installments": [
                    {"seq": 1, "label": "Down Payment", "percentage": 40, "due_date": "2026-10-01", "grace_days": 5},
                    {"seq": 2, "label": "Midterm Installment", "percentage": 30, "due_date": "2026-10-15", "grace_days": 7},
                    {"seq": 3, "label": "Final Installment", "percentage": 30, "due_date": "2026-11-20", "grace_days": 5},
                ],
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["academic_year"], "2026/2027")
        self.assertEqual(len(data["installments"]), 3)
        PaymentPlansTests._plan_id = data["id"]

        # Duplicate semester rejected
        dup = self.client.post(
            "/api/payment-plans",
            json_body={
                "name": "Dup Plan",
                "term": "Fall",
                "academic_year": "2026/2027",
                "installments": [{"seq": 1, "label": "Full", "percentage": 100, "due_date": "2026-10-01", "grace_days": 0}],
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(dup.status_code, 409)

        # UG workspace should remain empty (strict workspace isolation)
        ug_list = self.client.get("/api/payment-plans", headers=self._hdr("ug"))
        self.assertEqual(ug_list.status_code, 200)
        self.assertEqual(ug_list.json(), [])

    def test_02_tuition_only_fifo_statuses_and_prior_arrears(self):
        # Evaluate as of 2026-10-20:
        # Inst 1 deadline = Oct 6 (overdue on Oct 20)
        # Inst 2 deadline = Oct 22 (in grace period on Oct 20!)
        # Inst 3 deadline = Nov 25 (upcoming on Oct 20!)
        res = self.client.get(
            f"/api/payment-plans/{self._plan_id}/tracker?as_of_date=2026-10-20",
            headers=self._hdr("pg"),
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        by_sid = {r["student_id"]: r for r in body["students"]}

        # Test student excluded
        self.assertNotIn(910007, by_sid)

        # 910001: net tuition = 10000 + 2000 - 2000 = 10000, paid 11000 with 1000 Other Fees -> 10000 tuition paid -> paid
        s1 = by_sid[910001]
        self.assertEqual(s1["net_tuition"], 10000.0)
        self.assertEqual(s1["tuition_payments"], 10000.0)
        self.assertEqual(s1["overall_status"], "paid")
        self.assertEqual(s1["powercampus_action"], "clear")

        # 910002: net tuition = 10000 (5000 Other Fees excluded from required!), overdue = Inst 1 (4000) -> apply_hold
        s2 = by_sid[910002]
        self.assertEqual(s2["net_tuition"], 10000.0)
        self.assertEqual(s2["overdue_amount"], 4000.0)
        self.assertEqual(s2["overall_status"], "overdue")
        self.assertEqual(s2["powercampus_action"], "apply_hold")

        # 910003: paid 4000 -> Inst 1 paid, Inst 2 (3000) in grace period -> grace, NOT held
        s3 = by_sid[910003]
        self.assertEqual(s3["installments"][0]["status"], "paid")
        self.assertEqual(s3["installments"][1]["status"], "grace")
        self.assertEqual(s3["overall_status"], "grace")
        self.assertEqual(s3["powercampus_action"], "clear")

        # 910004: sponsored -> overdue status tracked, but exempt from hold
        s4 = by_sid[910004]
        self.assertTrue(s4["is_sponsored"])
        self.assertEqual(s4["powercampus_action"], "clear")

        # 910005: USD student -> Inst 1 (800 USD) paid, Inst 2 (600 USD) in grace
        s5 = by_sid[910005]
        self.assertEqual(s5["currency"], "USD")
        self.assertEqual(s5["installments"][0]["status"], "paid")
        self.assertEqual(s5["installments"][1]["status"], "grace")

        # 910006: Fall paid 100%, prior arrears 1500 EGP -> triggers apply_hold!
        s6 = by_sid[910006]
        self.assertEqual(s6["prior_arrears"], 1500.0)
        self.assertEqual(s6["powercampus_action"], "apply_hold")

    def test_03_overrides_and_custom_schedule(self):
        # Give 910002 a custom schedule extending Inst 1 to Nov 1 and exempting late fee
        ov = self.client.put(
            f"/api/payment-plans/{self._plan_id}/overrides/910002",
            json_body={
                "exempt_late_fee": True,
                "exempt_hold": False,
                "custom_schedule": [
                    {"seq": 1, "label": "Special Ext 1", "percentage": 50, "due_date": "2026-11-01", "grace_days": 5},
                    {"seq": 2, "label": "Special Ext 2", "percentage": 50, "due_date": "2026-12-01", "grace_days": 5},
                ],
                "notes": "Dean approved split extension",
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(ov.status_code, 200, ov.text)

        tr = self.client.get(
            f"/api/payment-plans/{self._plan_id}/tracker?as_of_date=2026-10-20&search=910002",
            headers=self._hdr("pg"),
        )
        s2 = tr.json()["students"][0]
        self.assertEqual(len(s2["installments"]), 2)
        self.assertEqual(s2["overdue_amount"], 0.0)
        self.assertEqual(s2["powercampus_action"], "clear")
        self.assertIsNotNone(s2["override"]["custom_schedule"])

        # Remove override so subsequent hold & fee lifecycle tests see 910002 overdue again
        rm = self.client.delete(
            f"/api/payment-plans/{self._plan_id}/overrides/910002",
            headers=self._hdr("pg"),
        )
        self.assertEqual(rm.status_code, 200)

    def test_04_powercampus_hold_then_pay_then_release_alarm(self):
        # Confirm Hold Applied on 910002 in PowerCampus
        c1 = self.client.post(
            f"/api/payment-plans/{self._plan_id}/powercampus/confirm",
            json_body={"action": "apply_hold", "student_ids": [910002], "note": "Held on PC Oct 20"},
            headers=self._hdr("pg"),
        )
        self.assertEqual(c1.status_code, 200, c1.text)

        with open_workspace_session("pg") as db:
            hs = db.get(PowerCampusHoldState, 910002)
            self.assertIsNotNone(hs)
            self.assertTrue(hs.is_held)
            hist = db.query(FinancialStatusHistory).filter_by(student_id=910002, status="Financial Hold").first()
            self.assertIsNotNone(hist)

        # Student pays 4000 tuition + 5000 prior Other Fees = 9000 -> Inst 1 cleared!
        with open_workspace_session("pg") as db:
            db.add(Transaction(
                reference_no="PP-PAY-910002",
                student_id=910002,
                transaction_type="Payment Receipt",
                debit=0,
                credit=9000,
                currency="EGP",
                entry_date=date(2026, 10, 21),
                term="Fall",
                academic_year=2026,
            ))
            db.commit()

        # Check queue on 2026-10-20 -> now 910002 has REMOVE HOLD alarm!
        tr = self.client.get(
            f"/api/payment-plans/{self._plan_id}/tracker?as_of_date=2026-10-20&hold_action=remove_hold",
            headers=self._hdr("pg"),
        )
        self.assertEqual(tr.status_code, 200)
        rem_ids = [r["student_id"] for r in tr.json()["students"]]
        self.assertIn(910002, rem_ids)

        # Confirm Hold Removed
        c2 = self.client.post(
            f"/api/payment-plans/{self._plan_id}/powercampus/confirm",
            json_body={"action": "remove_hold", "student_ids": [910002]},
            headers=self._hdr("pg"),
        )
        self.assertEqual(c2.status_code, 200)

        with open_workspace_session("pg") as db:
            hs = db.get(PowerCampusHoldState, 910002)
            self.assertFalse(hs.is_held)

    def test_05_fee_preview_apply_dedup_and_batch_reversal(self):
        # Reset 910002's test payment effect by evaluating Inst 2 on 2026-11-26 so 910002 & 910003 & 910005 have overdue fees
        prev1 = self.client.post(
            f"/api/payment-plans/{self._plan_id}/fees/preview",
            json_body={"include_late_fees": True, "include_hold_fees": True, "as_of_date": "2026-11-26"},
            headers=self._hdr("pg"),
        )
        self.assertEqual(prev1.status_code, 200, prev1.text)
        p1_data = prev1.json()
        self.assertGreater(p1_data["count"], 0)
        # Sponsored student 910004 must NOT appear in fee candidates
        self.assertNotIn(910004, {i["student_id"] for i in p1_data["items"]})

        # Apply fees ONLY for student 910003
        ap = self.client.post(
            f"/api/payment-plans/{self._plan_id}/fees/apply",
            json_body={
                "student_ids": [910003],
                "include_late_fees": True,
                "include_hold_fees": True,
                "entry_date": "2026-11-26",
                "as_of_date": "2026-11-26",
            },
            headers=self._hdr("pg"),
        )
        self.assertEqual(ap.status_code, 200, ap.text)
        batch_id = ap.json()["batch_id"]
        self.assertTrue(batch_id.startswith("PP-FEE-"))

        # Second preview for 910003 must return 0 duplicate fees!
        prev_dup = self.client.post(
            f"/api/payment-plans/{self._plan_id}/fees/preview",
            json_body={"student_ids": [910003], "include_late_fees": True, "include_hold_fees": True, "as_of_date": "2026-11-26"},
            headers=self._hdr("pg"),
        )
        self.assertEqual(prev_dup.json()["count"], 0)

        # Delete the fee batch -> transactions & PaymentPlanFeeLog cleaned so fees are previewable again
        del_b = self.client.delete(f"/api/batches/{batch_id}", headers=self._hdr("pg"))
        self.assertEqual(del_b.status_code, 200, del_b.text)
        with open_workspace_session("pg") as db:
            remaining_logs = db.query(PaymentPlanFeeLog).filter_by(batch_id=batch_id).count()
            self.assertEqual(remaining_logs, 0)

        prev_after_del = self.client.post(
            f"/api/payment-plans/{self._plan_id}/fees/preview",
            json_body={"student_ids": [910003], "include_late_fees": True, "include_hold_fees": True, "as_of_date": "2026-11-26"},
            headers=self._hdr("pg"),
        )
        self.assertGreater(prev_after_del.json()["count"], 0)

    def test_06_excel_exports_and_alarms_summary(self):
        summary = self.client.get("/api/payment-plans/alarms/summary", headers=self._hdr("pg"))
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertIn("apply_hold_count", summary.json())

        exp1 = self.client.get(f"/api/payment-plans/{self._plan_id}/export", headers=self._hdr("pg"))
        self.assertEqual(exp1.status_code, 200)
        self.assertTrue(exp1.content.startswith(b"PK"))

        exp2 = self.client.get(f"/api/payment-plans/{self._plan_id}/powercampus/export", headers=self._hdr("pg"))
        self.assertEqual(exp2.status_code, 200)
        self.assertTrue(exp2.content.startswith(b"PK"))


if __name__ == "__main__":
    unittest.main()
