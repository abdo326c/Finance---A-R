import asyncio
import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import jwt

if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_xapp_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_xapp_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_xapp_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = "test-secret-cross-app-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import fawry_bridge  # noqa: E402
import main  # noqa: E402
from api.auth import ALGORITHM, get_sso_secret, hash_pw  # noqa: E402
from api.fawry_sync import invalidate_inbox_cache  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from models import (  # noqa: E402
    DeletedBatchLog,
    FinancialStatusHistory,
    PaymentLink,
    PaymentPlan,
    PaymentPlanInstallment,
    PowerCampusHoldState,
    SessionLocal,
    Student,
    StudentStatus,
    Transaction,
    init_db,
    is_workspace_configured,
    open_workspace_session,
    workspace_context,
)


class _AsgiClient:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, headers=None, json_body=None, data=None):
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        body = b""
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        elif data is not None:
            from urllib.parse import urlencode
            body = urlencode(data).encode("utf-8")
            hdrs.setdefault("content-type", "application/x-www-form-urlencoded")

        path_only, _, qs = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path_only,
            "raw_path": path_only.encode("latin1"),
            "query_string": qs.encode("latin1"),
            "headers": [(k.encode("latin1"), v.encode("latin1")) for k, v in hdrs.items()],
            "client": ("127.0.0.1", 54321),
            "server": ("testserver", 80),
        }
        status_holder = {}
        resp_body = bytearray()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                status_holder["status"] = msg["status"]
            elif msg["type"] == "http.response.body":
                resp_body.extend(msg.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        return status_holder["status"], bytes(resp_body)


class CrossAppIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        store = get_auth_store()
        store.init_schema()
        fawry_bridge.init_local_fawry_tables_for_tests()
        cls.client = _AsgiClient(main.app)

        if not store.get_user_by_id_or_email("xapp_admin@nu.edu.eg"):
            store.create_user("xapp_admin@nu.edu.eg", hash_pw("AdminPass123!"), "admin", actor_email="test")
        if not store.get_user_by_id_or_email("xapp_payonly@nu.edu.eg"):
            store.create_user(
                "xapp_payonly@nu.edu.eg",
                hash_pw("PayOnlyPass123!"),
                "none",
                actor_email="test",
                pg_role="none",
                ug_role="none",
                payments_role="viewer",
            )
        st, raw = cls.client.request(
            "POST",
            "/api/auth/token",
            data={"username": "xapp_admin@nu.edu.eg", "password": "AdminPass123!"},
        )
        assert st == 200, raw
        token = json.loads(raw)["access_token"]
        cls.admin_hdr = {"Authorization": f"Bearer {token}", "X-AR-Workspace": "pg"}

    def _cleanup(self):
        fawry_bridge.init_local_fawry_tables_for_tests()
        fb = get_auth_store()._backend
        fb.execute_write("DELETE FROM transactions")
        fb.execute_write("DELETE FROM transactions_archive")
        fb.execute_write("DELETE FROM foreign_transactions")
        fb.execute_write("DELETE FROM student_master WHERE student_id IN ('9910001', '9910002')")
        fawry_bridge.invalidate_student_cache()
        invalidate_inbox_cache()
        for ws in ("pg", "ug"):
            if not is_workspace_configured(ws):
                continue
            with workspace_context(ws, explicit=True):
                with open_workspace_session(ws) as db:
                    for sid in (9910001, 9910002):
                        db.query(PaymentLink).filter(PaymentLink.student_id == sid).delete()
                        db.query(Transaction).filter(Transaction.student_id == sid).delete()
                        db.query(PowerCampusHoldState).filter(PowerCampusHoldState.student_id == sid).delete()
                        db.query(FinancialStatusHistory).filter(FinancialStatusHistory.student_id == sid).delete()
                        db.query(StudentStatus).filter(StudentStatus.student_id == sid).delete()
                        db.query(Student).filter(Student.id == sid).delete()
                    db.query(DeletedBatchLog).filter(DeletedBatchLog.batch_id.like("FAWRY-SYNC-%")).delete()
                    db.query(PaymentPlanInstallment).filter(
                        PaymentPlanInstallment.plan_id.in_(
                            db.query(PaymentPlan.id).filter(PaymentPlan.name == "XApp Plan 2026")
                        )
                    ).delete(synchronize_session=False)
                    db.query(PaymentPlan).filter(PaymentPlan.name == "XApp Plan 2026").delete()
                    db.commit()

    def setUp(self):
        self._cleanup()

    def tearDown(self):
        self._cleanup()

    def test_01_inbox_summary_counts_and_invalidation(self):
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT INTO student_master (student_id, full_name, college, program, source) VALUES (?, ?, ?, ?, ?)",
            ["9910001", "Inbox PG Student", "MOT", "MBA", "Master"],
        )
        fb.execute_write(
            "INSERT INTO student_master (student_id, full_name, college, program, source) VALUES (?, ?, ?, ?, ?)",
            ["9910002", "Inbox UG Student", "ITCS", "UG - Computer Science", "Master"],
        )
        fb.execute_write(
            """INSERT INTO transactions
               (id, reference_number, student_id, id_status, item_name, item_price, total_amount,
                mapping, bank, payment_status, payment_date, is_settled)
               VALUES (?, ?, ?, 'Valid', 'Tuition', ?, ?, 'Tuition', 'ADIB64', 'PAID', '2026-09-10', 1)""",
            [101, "FWR-X1", "9910001", 12000.0, 12000.0],
        )
        fb.execute_write(
            """INSERT INTO transactions
               (id, reference_number, student_id, id_status, item_name, item_price, total_amount,
                mapping, bank, payment_status, payment_date, is_settled)
               VALUES (?, ?, ?, 'Valid', 'Tuition', ?, ?, 'Tuition', 'ADIB64', 'PAID', '2026-09-10', 1)""",
            [102, "FWR-X2-UG", "9910002", 9000.0, 9000.0],
        )
        fb.execute_write(
            """INSERT INTO foreign_transactions
               (id, reference_number, student_id, id_status, amount, currency, deposit_method, value_date)
               VALUES (?, ?, ?, 'Valid', ?, 'USD', 'Wire', '2026-09-11')""",
            [201, "BM-X1", "9910001", 500.0],
        )

        with workspace_context("pg", explicit=True):
            with open_workspace_session("pg") as db:
                db.add(Student(id=9910001, name="Inbox PG Student", level="PG", college="MOT", program="MBA"))
                db.commit()
        if is_workspace_configured("ug"):
            with workspace_context("ug", explicit=True):
                with open_workspace_session("ug") as db:
                    db.add(Student(id=9910002, name="Inbox UG Student", level="UG", college="ITCS", program="UG - CS"))
                    db.commit()

        st, raw = self.client.request("GET", "/api/fawry-sync/inbox-summary", headers=self.admin_hdr)
        self.assertEqual(st, 200, raw)
        body = json.loads(raw)
        self.assertTrue(body["connected"])
        self.assertEqual(body["fawry_count"], 1)  # excludes UG student 9910002
        self.assertEqual(body["bm_count"], 1)
        self.assertEqual(body["total_count"], 2)
        self.assertAlmostEqual(body["fawry_amount_egp"], 12000.0)
        self.assertAlmostEqual(body["bm_amounts"]["USD"], 500.0)

        # Post the Fawry payment -> inbox cache must invalidate immediately
        st_post, post_raw = self.client.request(
            "POST",
            "/api/fawry-sync/post",
            headers=self.admin_hdr,
            json_body={
                "source": "fawry",
                "term": "Fall",
                "year": 2026,
                "reference_numbers": ["FWR-X1"],
                "currency": "EGP",
                "allocation_mode": "manual",
            },
        )
        self.assertEqual(st_post, 200, post_raw)
        batch_id = json.loads(post_raw)["batch_id"]

        st2, raw2 = self.client.request("GET", "/api/fawry-sync/inbox-summary", headers=self.admin_hdr)
        self.assertEqual(st2, 200, raw2)
        body2 = json.loads(raw2)
        self.assertEqual(body2["fawry_count"], 0)
        self.assertEqual(body2["bm_count"], 1)
        self.assertEqual(body2["total_count"], 1)

        # Delete the batch -> unposted payment immediately reappears in inbox-summary
        st_del, del_raw = self.client.request("DELETE", f"/api/batches/{batch_id}", headers=self.admin_hdr)
        self.assertEqual(st_del, 200, del_raw)

        st3, raw3 = self.client.request("GET", "/api/fawry-sync/inbox-summary", headers=self.admin_hdr)
        self.assertEqual(st3, 200, raw3)
        self.assertEqual(json.loads(raw3)["total_count"], 2)

    def test_02_statement_includes_payment_ref_and_source(self):
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT INTO student_master (student_id, full_name, college, program, source) VALUES (?, ?, ?, ?, ?)",
            ["9910001", "Stmt Student", "MOT", "MBA", "Master"],
        )
        fb.execute_write(
            """INSERT INTO transactions
               (id, reference_number, student_id, id_status, item_name, item_price, total_amount,
                mapping, bank, payment_status, payment_date, is_settled)
               VALUES (?, ?, ?, 'Valid', 'Tuition', ?, ?, 'Tuition', 'ADIB64', 'PAID', '2026-09-12', 1)""",
            [111, "FWR-STMT-77", "9910001", 8000.0, 8000.0],
        )
        fb.execute_write(
            """INSERT INTO foreign_transactions
               (id, reference_number, student_id, id_status, amount, currency, deposit_method, value_date)
               VALUES (?, ?, ?, 'Valid', ?, 'USD', 'Wire', '2026-09-13')""",
            [211, "BM-STMT-88", "9910001", 400.0],
        )
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.add(Student(id=9910001, name="Stmt Student", level="PG", college="MOT", program="MBA"))
                db.add(
                    Transaction(
                        reference_no="INV-9910001",
                        batch_id="BATCH-1",
                        student_id=9910001,
                        transaction_type="Tuition Fee",
                        description="Fall Tuition",
                        debit=15000.0,
                        credit=0.0,
                        currency="EGP",
                        entry_date=datetime.date(2026, 9, 1),
                        term="Fall",
                        academic_year=2026,
                    )
                )
                db.add(
                    PaymentLink(
                        fawry_ref="FWR-STMT-77",
                        reference_no="PAY-991001",
                        student_id=9910001,
                        term="Fall",
                        academic_year=2026,
                        currency="EGP",
                        batch_id="BATCH-2",
                    )
                )
                db.add(
                    PaymentLink(
                        fawry_ref="BM:BM-STMT-88",
                        reference_no="PAY-991002",
                        student_id=9910001,
                        term="Fall",
                        academic_year=2026,
                        currency="USD",
                        batch_id="BATCH-3",
                    )
                )
                db.commit()
            finally:
                db.close()

        st, raw = self.client.request("GET", "/api/statement/search?sid=9910001", headers=self.admin_hdr)
        self.assertEqual(st, 200, raw)
        txns = json.loads(raw)["transactions"]
        by_ref = {row["Ref No"]: row for row in txns}
        self.assertNotIn("Payment Ref", by_ref["INV-9910001"])
        self.assertEqual(by_ref["PAY-991001"]["Payment Ref"], "FWR-STMT-77")
        self.assertEqual(by_ref["PAY-991001"]["Payment Source"], "fawry")
        self.assertEqual(by_ref["PAY-991002"]["Payment Ref"], "BM-STMT-88")
        self.assertEqual(by_ref["PAY-991002"]["Payment Source"], "bm")

    def test_03_student_360_bridge_auth_and_snapshot(self):
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.add(
                    Student(
                        id=9910001,
                        name="Bridge 360 Student",
                        level="PG",
                        college="MOT",
                        program="MBA",
                        is_sponsored=True,
                        sponsor_name="Corporate Partner",
                    )
                )
                db.add(StudentStatus(student_id=9910001, term="Fall", academic_year=2026, status="Registered"))
                db.add(
                    FinancialStatusHistory(
                        student_id=9910001,
                        term="Fall",
                        academic_year=2026,
                        status="Financial Hold",
                        comment="Unpaid installment",
                    )
                )
                db.add(
                    PowerCampusHoldState(
                        student_id=9910001,
                        is_held=True,
                        hold_reason="Installment 1 overdue",
                    )
                )
                db.add(
                    Transaction(
                        reference_no="INV-360-1",
                        batch_id="BATCH-360",
                        student_id=9910001,
                        transaction_type="Invoice",
                        description="Fall 2026/2027 Tuition",
                        debit=20000.0,
                        credit=0.0,
                        currency="EGP",
                        entry_date=datetime.date(2026, 9, 1),
                        term="Fall",
                        academic_year=2026,
                    )
                )
                plan = PaymentPlan(
                    name="XApp Plan 2026",
                    term="Fall",
                    academic_year="2026/2027",
                    is_active=True,
                    tolerance_egp=50.0,
                    tolerance_usd=5.0,
                )
                db.add(plan)
                db.flush()
                db.add(
                    PaymentPlanInstallment(
                        plan_id=plan.id,
                        seq=1,
                        label="First Installment",
                        percentage=50.0,
                        due_date=datetime.date(2026, 10, 1),
                        grace_days=5,
                    )
                )
                db.add(
                    PaymentPlanInstallment(
                        plan_id=plan.id,
                        seq=2,
                        label="Final Installment",
                        percentage=50.0,
                        due_date=datetime.date(2026, 12, 1),
                        grace_days=5,
                    )
                )
                db.commit()
            finally:
                db.close()

        store = get_auth_store()
        admin_login = store.get_login_by_email("xapp_admin@nu.edu.eg")
        pay_only_login = store.get_login_by_email("xapp_payonly@nu.edu.eg")

        now_ts = datetime.datetime.now(datetime.timezone.utc)
        valid_bridge = jwt.encode(
            {
                "purpose": "fawry-bridge-360",
                "sub": str(admin_login.id),
                "email": admin_login.email,
                "tv": int(admin_login.token_version or 0),
                "iat": now_ts.timestamp(),
                "from": "fawry",
                "exp": (now_ts + datetime.timedelta(seconds=60)).timestamp(),
            },
            get_sso_secret(),
            algorithm=ALGORITHM,
        )
        wrong_purpose = jwt.encode(
            {
                "purpose": "nu-finance-sso-handoff",
                "sub": str(admin_login.id),
                "email": admin_login.email,
                "tv": int(admin_login.token_version or 0),
                "iat": now_ts.timestamp(),
                "from": "fawry",
                "exp": (now_ts + datetime.timedelta(seconds=60)).timestamp(),
            },
            get_sso_secret(),
            algorithm=ALGORITHM,
        )
        pay_only_bridge = jwt.encode(
            {
                "purpose": "fawry-bridge-360",
                "sub": str(pay_only_login.id),
                "email": pay_only_login.email,
                "tv": int(pay_only_login.token_version or 0),
                "iat": now_ts.timestamp(),
                "from": "fawry",
                "exp": (now_ts + datetime.timedelta(seconds=60)).timestamp(),
            },
            get_sso_secret(),
            algorithm=ALGORITHM,
        )

        # Wrong purpose rejected (401), A/R-blocked user rejected (403)
        st_bad, _ = self.client.request(
            "GET", "/api/explorer/student-360/9910001", headers={"X-Fawry-Bridge-Token": wrong_purpose}
        )
        self.assertEqual(st_bad, 401)
        st_403, _ = self.client.request(
            "GET", "/api/explorer/student-360/9910001", headers={"X-Fawry-Bridge-Token": pay_only_bridge}
        )
        self.assertEqual(st_403, 403)

        # Valid bridge token returns live 360 snapshot
        st_ok, raw_ok = self.client.request(
            "GET", "/api/explorer/student-360/9910001", headers={"X-Fawry-Bridge-Token": valid_bridge}
        )
        self.assertEqual(st_ok, 200, raw_ok)
        snap = json.loads(raw_ok)
        self.assertTrue(snap["found_in_ar"])
        self.assertEqual(snap["workspace"], "pg")
        self.assertEqual(snap["academic_status"], "Registered")
        self.assertTrue(snap["is_financial_hold"])
        self.assertTrue(snap["is_sponsored"])
        self.assertEqual(snap["sponsor_name"], "Corporate Partner")
        self.assertEqual(snap["balances"], [{"currency": "EGP", "balance": 20000.0}])
        self.assertIsNotNone(snap["next_installment"])
        self.assertEqual(snap["next_installment"]["installment_label"], "First Installment")
        self.assertAlmostEqual(snap["next_installment"]["remaining"], 10000.0)


    def _bridge(self, email: str, purpose: str = "fawry-bridge-status") -> str:
        login = get_auth_store().get_login_by_email(email)
        now_ts = datetime.datetime.now(datetime.timezone.utc)
        return jwt.encode(
            {
                "purpose": purpose,
                "sub": str(login.id),
                "email": login.email,
                "tv": int(login.token_version or 0),
                "iat": now_ts.timestamp(),
                "from": "fawry",
                "exp": (now_ts + datetime.timedelta(seconds=60)).timestamp(),
            },
            get_sso_secret(),
            algorithm=ALGORITHM,
        )

    def test_04_posting_status_and_summary_for_the_payments_app(self):
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT INTO student_master (student_id, full_name, college, program, source) VALUES (?, ?, ?, ?, ?)",
            ["9910001", "Status PG Student", "MOT", "MBA", "Master"],
        )
        for tx_id, ref, price in ((301, "FWR-S1", 12000.0), (302, "FWR-S2", 5000.0)):
            fb.execute_write(
                """INSERT INTO transactions
                   (id, reference_number, student_id, id_status, item_name, item_price, total_amount,
                    mapping, bank, payment_status, payment_date, is_settled)
                   VALUES (?, ?, '9910001', 'Valid', 'Tuition', ?, ?, 'Tuition', 'ADIB64', 'PAID', '2026-09-10', 1)""",
                [tx_id, ref, price, price],
            )
        with workspace_context("pg", explicit=True):
            with open_workspace_session("pg") as db:
                db.add(Student(id=9910001, name="Status PG Student", level="PG", college="MOT", program="MBA"))
                for pc_ref, ref_no in (("FAWRY:FWR-COPY", "PAY-COPY"), ("PGMIG:BM-OLD", "PAY-MIG")):
                    db.add(Transaction(reference_no=ref_no, student_id=9910001, transaction_type="Payment Receipt",
                                       description="old", debit=0.0, credit=100.0, currency="EGP",
                                       entry_date=datetime.date(2026, 9, 1), term="Fall", academic_year=2026,
                                       pc_receipt_number=pc_ref, batch_id="XAPP-STATUS"))
                db.commit()

        st_post, post_raw = self.client.request(
            "POST", "/api/fawry-sync/post", headers=self.admin_hdr,
            json_body={"source": "fawry", "term": "Fall", "year": 2026, "reference_numbers": ["FWR-S1"],
                       "currency": "EGP", "allocation_mode": "manual"},
        )
        self.assertEqual(st_post, 200, post_raw)

        bridge = {"X-Fawry-Bridge-Token": self._bridge("xapp_admin@nu.edu.eg")}
        st, raw = self.client.request(
            "POST", "/api/payments-status/posting-status", headers=bridge,
            json_body={"fawry_refs": ["FWR-S1", "FWR-S2", "FWR-COPY", " "], "bm_refs": ["BM-OLD", "BM-NONE"]},
        )
        self.assertEqual(st, 200, raw)
        body = json.loads(raw)
        self.assertEqual(body["fawry"]["FWR-S1"], {
            "posted": True, "workspace": "pg", "kind": "linked",
            "statement_path": "/statement?sid=9910001&workspace=pg",
        })
        self.assertEqual(body["fawry"]["FWR-S2"], {"posted": False})
        self.assertEqual(body["fawry"]["FWR-COPY"]["kind"], "copied")
        self.assertNotIn(" ", body["fawry"])
        self.assertEqual(body["bm"]["BM-OLD"]["kind"], "migrated")
        self.assertEqual(body["bm"]["BM-NONE"], {"posted": False})
        self.assertEqual(body["workspace_errors"], [])

        invalidate_inbox_cache()
        st_sum, raw_sum = self.client.request("GET", "/api/payments-status/summary", headers=bridge)
        self.assertEqual(st_sum, 200, raw_sum)
        pg = json.loads(raw_sum)["modules"]["pg"]
        self.assertEqual(pg["unposted_fawry_count"], 1)  # FWR-S2
        self.assertAlmostEqual(pg["unposted_fawry_amount_egp"], 5000.0)
        self.assertIn("daily_check", pg)

        # Too many refs, wrong token purpose, no A/R access
        st_big, _ = self.client.request(
            "POST", "/api/payments-status/posting-status", headers=bridge,
            json_body={"fawry_refs": [f"R{i}" for i in range(201)]},
        )
        self.assertEqual(st_big, 413)
        wrong = {"X-Fawry-Bridge-Token": self._bridge("xapp_admin@nu.edu.eg", purpose="fawry-bridge-360")}
        st_bad, _ = self.client.request("GET", "/api/payments-status/summary", headers=wrong)
        self.assertEqual(st_bad, 401)
        pay_only = {"X-Fawry-Bridge-Token": self._bridge("xapp_payonly@nu.edu.eg")}
        st_403, _ = self.client.request("GET", "/api/payments-status/summary", headers=pay_only)
        self.assertEqual(st_403, 403)

    def test_05_shared_notification_center(self):
        import notifications
        from unittest.mock import patch

        fb = get_auth_store()._backend
        notifications.ensure_schema()
        fb.execute_write("DELETE FROM notifications")
        fb.execute_write("DELETE FROM notification_reads")

        # Written by Student Payments (same table), seen in A/R
        notifications.add_notification(source="payments", category="import", title="New Fawry import: orders.csv",
                                       audience="all", link_app="payments", link_path="#import-history")
        notifications.add_notification(source="payments", category="job", title="Weekly backup failed", audience="admin")

        # A newly disputed student notifies A/R once; saving the note again does not
        for _ in range(2):
            st, raw = self.client.request("POST", "/api/reconciliation/dispute/9910001", headers=self.admin_hdr,
                                          json_body={"is_disputed": True, "notes": "Bank says paid twice"})
            self.assertEqual(st, 200, raw)

        # The scheduled check that finds gaps notifies everyone, once a day
        gaps = {"ok": False, "unposted_count": 2, "start_date": "2026-11-01", "end_date": "2026-11-30",
                "unposted_days": [], "bm": {"unposted_count": 1}, "vanished_count": 0, "workspace_errors": []}
        with patch.dict(os.environ, {"DAILY_CHECK_TOKEN": "tok"}), \
                patch("api.reconciliation.fawry_daily_check.run_check", return_value=gaps):
            for _ in range(2):
                st, raw = self.client.request("GET", "/api/reconciliation/daily-check/scheduled", headers={"X-Check-Token": "tok"})
                self.assertEqual(st, 200, raw)

        st, raw = self.client.request("GET", "/api/notifications", headers=self.admin_hdr)
        self.assertEqual(st, 200, raw)
        body = json.loads(raw)
        titles = [i["title"] for i in body["items"]]
        self.assertEqual(titles, [
            "Daily Fawry check found gaps (PG)",
            "Student 9910001 flagged as disputed",
            "Weekly backup failed",
            "New Fawry import: orders.csv",
        ])
        self.assertEqual(body["unread_count"], 4)
        check = body["items"][0]
        self.assertEqual(check["link_app"], "ar")
        self.assertIn("2 Fawry and 1 BM payment(s) not posted", check["body"])

        st, raw = self.client.request("POST", "/api/notifications/seen", headers=self.admin_hdr,
                                      json_body={"up_to_id": body["items"][1]["id"]})
        self.assertEqual(st, 200, raw)
        after = json.loads(self.client.request("GET", "/api/notifications", headers=self.admin_hdr)[1])
        self.assertEqual(after["unread_count"], 1)
        self.assertEqual([i["unread"] for i in after["items"]], [True, False, False, False])

        # Module notices stay inside their module: a UG-only A/R user sees neither the PG
        # dispute (with its note) nor the PG daily check; a Payments-only user sees no A/R
        # notices at all, and an unknown audience falls back to admins only.
        from auth_store import AuthUser
        notifications.add_notification(category="x", title="Bad audience", audience="everyone")
        ug_only = AuthUser(id="u1", username="ug@nu.edu.eg", email="ug@nu.edu.eg", role="viewer", is_active=True,
                           ar_role="viewer", ug_role="viewer")
        pay_only = AuthUser(id="u2", username="pay@nu.edu.eg", email="pay@nu.edu.eg", role="viewer", is_active=True,
                            payments_role="operator")
        pg_no_login = AuthUser(id="u3", username="pg@nu.edu.eg", email="pg@nu.edu.eg", role="viewer", is_active=True,
                               pg_role="viewer")
        self.assertEqual(notifications.audiences_for(ug_only), ["all", "ar", "ar:ug"])
        self.assertEqual(notifications.audiences_for(pay_only), ["all", "payments"])
        self.assertNotIn("ar:pg", notifications.audiences_for(pg_no_login))
        self.assertEqual([i["title"] for i in notifications.list_notifications(ug_only)["items"]],
                         ["New Fawry import: orders.csv"])
        self.assertEqual([i["title"] for i in notifications.list_notifications(pay_only)["items"]],
                         ["New Fawry import: orders.csv"])
        owner_titles = [i["title"] for i in json.loads(self.client.request("GET", "/api/notifications", headers=self.admin_hdr)[1])["items"]]
        self.assertEqual(owner_titles[0], "Bad audience")
        rows = fb.query("SELECT audience FROM notifications WHERE title = 'Bad audience'")
        self.assertEqual(rows[0]["audience"], "admin")

        # Signed-out requests are refused
        st, _ = self.client.request("GET", "/api/notifications")
        self.assertEqual(st, 401)

if __name__ == "__main__":
    unittest.main()
