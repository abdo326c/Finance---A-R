import asyncio
import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_arch_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_arch_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_arch_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = "test-secret-archive-sync-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import fawry_bridge  # noqa: E402
import fawry_daily_check  # noqa: E402
import main  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import _TursoHttpAuthStore, get_auth_store  # noqa: E402
from linked_payments import resolve_links  # noqa: E402
from models import PaymentLink, SessionLocal, Student, init_db, open_workspace_session, workspace_context  # noqa: E402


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

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("latin1"),
            "query_string": b"",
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


class ArchiveAndSyncIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        store = get_auth_store()
        store.init_schema()
        fawry_bridge.init_local_fawry_tables_for_tests()
        cls.client = _AsgiClient(main.app)

        if not store.get_user_by_id_or_email("arch_admin@nu.edu.eg"):
            store.create_user("arch_admin@nu.edu.eg", hash_pw("AdminPass123!"), "admin", actor_email="test")
        st, raw = cls.client.request(
            "POST",
            "/api/auth/token",
            data={"username": "arch_admin@nu.edu.eg", "password": "AdminPass123!"},
        )
        assert st == 200, raw
        token = json.loads(raw)["access_token"]
        cls.admin_hdr = {"Authorization": f"Bearer {token}", "X-AR-Workspace": "pg"}

    def _cleanup_test_rows(self):
        fawry_bridge.init_local_fawry_tables_for_tests()
        fb = get_auth_store()._backend
        fb.execute_write("DELETE FROM transactions")
        fb.execute_write("DELETE FROM transactions_archive")
        fb.execute_write("DELETE FROM foreign_transactions")
        fb.execute_write("DELETE FROM student_master WHERE student_id LIKE '988%'")
        fawry_bridge.invalidate_student_cache()
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.query(PaymentLink).filter(PaymentLink.student_id >= 988000).delete()
                db.query(Student).filter(Student.id >= 988000).delete()
                db.commit()
            finally:
                db.close()

    def setUp(self):
        self._cleanup_test_rows()

    def tearDown(self):
        self._cleanup_test_rows()

    def test_01_archived_fawry_payments_preserve_ar_balances_statuses_and_daily_check(self):
        fb = get_auth_store()._backend
        sid = 988001
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college, program) VALUES (?, ?, ?, ?)",
            [str(sid), "Archive Continuity Student", "CS", "(PG) Master of Science"],
        )
        # Insert a settled historical payment directly into transactions_archive (as archive RPC does)
        fb.execute_write(
            """INSERT INTO transactions_archive
               (id, reference_number, payment_date, student_id, total_amount, item_price, item_name,
                mapping, bank, is_settled, id_status, payment_status, erp_batch_number)
               VALUES (7001, 'ARCH-FAWRY-7001', '2035-01-10', ?, 25000.0, 25000.0, 'PG Tuition',
                       'Tuition', 'ADIB64', 1, 'Valid', 'PAID', 'ERP-7001')""",
            [str(sid)],
        )

        # Bridge reads find archived payment seamlessly
        by_refs = fawry_bridge.fetch_fawry_payments_by_refs(["ARCH-FAWRY-7001"])
        self.assertEqual(len(by_refs), 1)
        self.assertEqual(by_refs[0]["reference_number"], "ARCH-FAWRY-7001")
        self.assertEqual(float(by_refs[0]["item_price"]), 25000.0)

        self.assertIn("ARCH-FAWRY-7001", fawry_bridge.fetch_valid_fawry_refs(["ARCH-FAWRY-7001"]))
        statuses = fawry_bridge.fetch_fawry_ref_statuses(["ARCH-FAWRY-7001"])
        self.assertEqual(statuses.get("ARCH-FAWRY-7001"), "Valid / PAID")
        self.assertIn("ARCH-FAWRY-7001", fawry_bridge.search_fawry_payment_refs("ADIB64"))
        list_hits = fawry_bridge.fetch_fawry_payments(
            start_date="2035-01-01", end_date="2035-01-31", student_ids=[str(sid)]
        )
        self.assertEqual([r["reference_number"] for r in list_hits], ["ARCH-FAWRY-7001"])

        # Linked payment resolution preserves student credit balance
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.add(Student(id=sid, level="PG", price_per_hr=1000.0))
                db.add(PaymentLink(
                    reference_no="PAY-700100",
                    fawry_ref="ARCH-FAWRY-7001",
                    student_id=sid,
                    term="Spring",
                    academic_year=2035,
                    batch_id="BATCH-ARCH-1",
                ))
                db.commit()
                links = db.query(PaymentLink).filter(PaymentLink.student_id == sid).all()
                resolved = resolve_links(links)
                self.assertEqual(len(resolved), 1)
                self.assertEqual(resolved[0].credit, 25000.0)

                dc = fawry_daily_check.run_check(db, today=datetime.date(2035, 1, 20), days=20, grace_days=1)
                self.assertEqual(dc["vanished_count"], 0)
                self.assertEqual(dc["unposted_count"], 0)
            finally:
                db.close()

    def test_01b_daily_check_scopes_to_live_modules_and_sees_other_workspace_links(self):
        fb = get_auth_store()._backend
        # 988100-988102 are UG students (two posted in UG, one not); 988103 is a PG student, not posted.
        payments = [("XWS-UG-1", 988100), ("XWS-UG-2", 988101), ("XWS-UG-3", 988102), ("XWS-PG-1", 988103)]
        for i, (ref, sid) in enumerate(payments):
            fb.execute_write(
                """INSERT INTO transactions
                   (id, reference_number, payment_date, student_id, total_amount, item_price, item_name,
                    mapping, bank, is_settled, id_status, payment_status, erp_batch_number)
                   VALUES (?, ?, '2035-01-10', ?, 1000.0, 1000.0, 'Tuition', 'Tuition', 'X', 1, 'Valid', 'PAID', ?)""",
                [7100 + i, ref, str(sid), f"ERP-71{i}"],
            )
        with open_workspace_session("ug") as ug_db:
            for sid in (988100, 988101, 988102):
                ug_db.add(Student(id=sid, level="UG", price_per_hr=1000.0))
            for i, ref in enumerate(("XWS-UG-1", "XWS-UG-2")):
                ug_db.add(PaymentLink(reference_no=f"PAY-71000{i}", fawry_ref=ref, student_id=988100 + i,
                                      term="Spring", academic_year=2035))
            ug_db.commit()
        try:
            with workspace_context("pg", explicit=True):
                db = SessionLocal()
                try:
                    db.add(Student(id=988103, level="PG", price_per_hr=1000.0))
                    db.commit()
                    pg_only = fawry_daily_check.run_check(db, today=datetime.date(2035, 1, 20), days=20, grace_days=1)
                    both = fawry_daily_check.run_check(
                        db, today=datetime.date(2035, 1, 20), days=20, grace_days=1, modules=["pg", "ug"]
                    )
                finally:
                    db.close()
            # Default scope is the current module (PG): UG payments are information only.
            self.assertEqual(pg_only["modules"], ["pg"])
            self.assertEqual(pg_only["fawry_count"], 1)
            self.assertEqual(pg_only["unposted_count"], 1)
            self.assertEqual(pg_only["out_of_scope"]["ug"]["count"], 3)
            self.assertEqual(pg_only["out_of_scope"]["ug"]["unposted_count"], 1)
            self.assertEqual(pg_only["workspaces"]["ug"]["linked_in_window"], 2)
            self.assertEqual(pg_only["workspace_errors"], {})
            # With UG live too, the payments linked in the UG database count as posted.
            self.assertEqual(both["fawry_count"], 4)
            self.assertEqual(both["unposted_count"], 2)
            self.assertEqual(both["out_of_scope"], {})
            self.assertGreaterEqual(both["links_checked"], 2)
        finally:
            with open_workspace_session("ug") as ug_db:
                ug_db.query(PaymentLink).filter(PaymentLink.student_id >= 988000).delete()
                ug_db.query(Student).filter(Student.id >= 988000).delete()
                ug_db.commit()

    def test_02_query_many_executes_pipeline_and_sqlite_statements_in_order(self):
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college) VALUES ('988002', 'Batch User', 'ENG')"
        )
        results = get_auth_store().query_many([
            ("SELECT student_id FROM student_master WHERE student_id = ?", ["988002"]),
            ("SELECT COUNT(*) AS c FROM closed_periods", []),
        ])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0][0]["student_id"], "988002")
        self.assertEqual(len(results[1]), 1)

        # Verify _TursoHttpAuthStore encodes all statements in a single HTTP /v2/pipeline request
        turso_store = _TursoHttpAuthStore("libsql://example.turso.io", "dummy-token")
        fake_response = [
            ([{"id": 1}], 0),
            ([{"c": 5}], 0),
        ]
        with patch.object(turso_store, "_post_pipeline", return_value=fake_response) as mocked:
            out = turso_store.query_many([("SELECT 1 AS id", []), ("SELECT 5 AS c", [])])
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(out, [[{"id": 1}], [{"c": 5}]])

    def test_03_student_master_extended_profile_fields_sync_and_export(self):
        sid = 988003
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college, program) VALUES (?, ?, ?, ?)",
            [str(sid), "Sync Fields Student", "ENG", "(PG) MSc Engineering"],
        )

        # Update profile in Finance A/R with arabic_name, personal_email, guardian_name, guardian_mobile
        st, raw = self.client.request(
            "PUT",
            f"/api/explorer/profile/{sid}",
            headers=self.admin_hdr,
            json_body={
                "name": "Sync Fields Student",
                "level": "PG",
                "college": "ENG",
                "program": "(PG) MSc Engineering",
                "email": "sync988003@nu.edu.eg",
                "personal_email": "sync988003.personal@gmail.com",
                "arabic_name": "طالب اختبار التزامن",
                "guardian_name": "Guardian Parent",
                "guardian_mobile": "01000009999",
                "mobile": "01200008888",
            },
        )
        self.assertEqual(st, 200, raw)

        # Verify Payments student_master received the extended fields too
        rows = fb.query(
            "SELECT arabic_name, personal_email, guardian_name, guardian_mobile FROM student_master WHERE student_id = ?",
            [str(sid)],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["arabic_name"], "طالب اختبار التزامن")
        self.assertEqual(rows[0]["personal_email"], "sync988003.personal@gmail.com")
        self.assertEqual(rows[0]["guardian_name"], "Guardian Parent")
        self.assertEqual(rows[0]["guardian_mobile"], "01000009999")

        # Verify blank update does not erase existing extended fields in student_master
        fawry_bridge.upsert_student_master(
            student_id=sid,
            full_name="Sync Fields Student",
            college="ENG",
            arabic_name="",
            personal_email=None,
        )
        rows_after = fb.query(
            "SELECT arabic_name, personal_email FROM student_master WHERE student_id = ?",
            [str(sid)],
        )
        self.assertEqual(rows_after[0]["arabic_name"], "طالب اختبار التزامن")
        self.assertEqual(rows_after[0]["personal_email"], "sync988003.personal@gmail.com")

        # Verify strict UG export excludes explicit PG student_master row while PG export includes it
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college, program, personal_email) VALUES (?, ?, ?, ?, ?)",
            ["988004", "Pure UG Student", "BUS", "(UG) Bachelor of Business", "ug988004@gmail.com"],
        )
        import pandas as pd
        import io
        st_pg, pg_xlsx = self.client.request("GET", "/api/explorer/export", headers=self.admin_hdr)
        self.assertEqual(st_pg, 200)
        df_pg = pd.read_excel(io.BytesIO(pg_xlsx))
        self.assertIn(sid, df_pg["Student ID"].tolist())
        self.assertNotIn(988004, df_pg["Student ID"].tolist())
        row_sid = df_pg[df_pg["Student ID"] == sid].iloc[0]
        self.assertEqual(row_sid["Personal Email"], "sync988003.personal@gmail.com")


if __name__ == "__main__":
    unittest.main()
