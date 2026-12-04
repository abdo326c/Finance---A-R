import asyncio
import datetime
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from urllib.parse import urlencode

# Configure isolated temp SQLite database BEFORE importing backend modules
_TEMP_DB = tempfile.NamedTemporaryFile(prefix="fin_ar_test_", suffix=".db", delete=False)
_TEMP_DB_PATH = _TEMP_DB.name
_TEMP_DB.close()

os.environ["TURSO_DATABASE_URL"] = ""
os.environ["TURSO_AUTH_TOKEN"] = ""
os.environ["DB_URL"] = f"sqlite:///{_TEMP_DB_PATH}"
os.environ["JWT_SECRET"] = "test-secret-key-for-security-unit-tests-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import text  # noqa: E402

import main  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from models import SessionLocal, Student, StudentStatus, SystemUser, Transaction, engine, init_db  # noqa: E402
from security import escape_pdf_text, safe_filename, sanitize_excel_cell  # noqa: E402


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
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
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


class SecurityAndPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with SessionLocal() as db:
            db.add(
                SystemUser(
                    username="admin_tester",
                    password_hash=hash_pw("AdminPass123!"),
                    role="Admin",
                    is_active=True,
                    token_version=0,
                )
            )
            db.add(
                SystemUser(
                    username="staff_tester",
                    password_hash=hash_pw("StaffPass123!"),
                    role="Editor",
                    is_active=True,
                    token_version=0,
                )
            )
            db.add(
                SystemUser(
                    username="lockout_tester",
                    password_hash=hash_pw("LockPass123!"),
                    role="Viewer",
                    is_active=True,
                    token_version=0,
                )
            )
            db.commit()
        cls.client = _AsgiClient(main.app)

    @classmethod
    def tearDownClass(cls):
        engine.dispose()
        try:
            os.remove(_TEMP_DB_PATH)
        except OSError:
            pass

    def _login(self, username: str, password: str):
        return self.client.post(
            "/api/auth/token",
            data={"username": username, "password": password},
        )

    def test_01_security_headers_and_health(self):
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "ok"})
        self.assertEqual(res.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(res.headers.get("x-frame-options"), "DENY")
        self.assertEqual(res.headers.get("referrer-policy"), "strict-origin-when-cross-origin")

        api_res = self.client.get("/api/auth/me")
        self.assertEqual(api_res.status_code, 401)
        self.assertEqual(api_res.headers.get("cache-control"), "no-store")

    def test_02_login_lockout_and_retry_after(self):
        for i in range(5):
            r = self._login("lockout_tester", "WrongPass!")
            self.assertEqual(r.status_code, 401, f"Expected 401 on failure {i+1}")

        blocked = self._login("lockout_tester", "LockPass123!")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("retry-after", blocked.headers)
        self.assertGreater(int(blocked.headers["retry-after"]), 0)

    def test_03_logout_revokes_token_immediately(self):
        login_res = self._login("staff_tester", "StaffPass123!")
        self.assertEqual(login_res.status_code, 200)
        token = login_res.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        me_before = self.client.get("/api/auth/me", headers=headers)
        self.assertEqual(me_before.status_code, 200)

        out = self.client.post("/api/auth/logout", headers=headers)
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json(), {"ok": True})

        me_after = self.client.get("/api/auth/me", headers=headers)
        self.assertEqual(me_after.status_code, 401)

    def test_04_change_password_enforces_length_revokes_old_and_returns_fresh(self):
        login_res = self._login("staff_tester", "StaffPass123!")
        self.assertEqual(login_res.status_code, 200)
        old_token = login_res.json()["access_token"]

        short_res = self.client.post(
            "/api/auth/change-password",
            json={
                "username": "staff_tester",
                "current_password": "StaffPass123!",
                "new_password": "short",
            },
        )
        self.assertEqual(short_res.status_code, 400)

        ok_res = self.client.post(
            "/api/auth/change-password",
            json={
                "username": "staff_tester",
                "current_password": "StaffPass123!",
                "new_password": "NewStaffPass456!",
            },
        )
        self.assertEqual(ok_res.status_code, 200)
        new_token = ok_res.json()["access_token"]

        self.assertEqual(
            self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_token}"}).status_code,
            200,
        )

    def test_05_admin_update_revokes_target_and_blocks_self_demotion(self):
        admin_tok = self._login("admin_tester", "AdminPass123!").json()["access_token"]
        staff_tok = self._login("staff_tester", "NewStaffPass456!").json()["access_token"]

        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}
        users = self.client.get("/api/admin/users", headers=admin_hdrs).json()
        admin_id = next(u["id"] for u in users if u["username"] == "admin_tester")
        staff_id = next(u["id"] for u in users if u["username"] == "staff_tester")

        self_demote = self.client.put(
            f"/api/admin/users/{admin_id}",
            headers=admin_hdrs,
            json={"role": "Viewer", "is_active": True},
        )
        self.assertEqual(self_demote.status_code, 400)

        upd_staff = self.client.put(
            f"/api/admin/users/{staff_id}",
            headers=admin_hdrs,
            json={"role": "Viewer", "is_active": True},
        )
        self.assertEqual(upd_staff.status_code, 200)

        self.assertEqual(
            self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {staff_tok}"}).status_code,
            401,
        )

    def test_06_policy_upload_bounds_extensions_and_header_sanitization(self):
        admin_tok = self._login("admin_tester", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}

        bad_ext = self.client.post(
            "/api/policies/upload",
            headers=admin_hdrs,
            data={"title": "Bad", "academic_year": "2026"},
            files={"file": ("evil.html", io.BytesIO(b"<script>1</script>"), "text/html")},
        )
        self.assertEqual(bad_ext.status_code, 400)

        too_big = b"A" * (10 * 1024 * 1024 + 5)
        oversized = self.client.post(
            "/api/policies/upload",
            headers=admin_hdrs,
            data={"title": "Big", "academic_year": "2026"},
            files={"file": ("big.pdf", io.BytesIO(too_big), "application/pdf")},
        )
        self.assertEqual(oversized.status_code, 413)

        good = self.client.post(
            "/api/policies/upload",
            headers=admin_hdrs,
            data={"title": "Tuition Rules", "academic_year": "2026"},
            files={"file": ('../../evil"name?.pdf', io.BytesIO(b"%PDF-1.4\n"), "application/pdf")},
        )
        self.assertEqual(good.status_code, 200)
        doc_id = good.json()["id"]

        dl = self.client.get(f"/api/policies/{doc_id}/download", headers=admin_hdrs)
        self.assertEqual(dl.status_code, 200)
        disp = dl.headers.get("content-disposition", "")
        self.assertNotIn("..", disp)
        self.assertNotIn("\n", disp)

    def test_07_dashboard_metrics_with_null_and_test_students(self):
        with SessionLocal() as db:
            db.add(Student(id=2026001, name="Ahmed", college="ENG"))
            db.add(Student(id=2026002, name="NullCollege", college=None))
            db.add(Student(id=2026003, name="TestUser", college="ENG"))
            db.add(StudentStatus(student_id=2026001, term="Spring", academic_year=2026, status="Active"))
            db.add(StudentStatus(student_id=2026003, term="Spring", academic_year=2026, status="Test"))
            db.add(
                Transaction(
                    reference_no="INV-T1",
                    student_id=2026001,
                    transaction_type="Invoice",
                    description="Tuition",
                    debit=10000.0,
                    credit=0.0,
                    entry_date=datetime.date(2026, 2, 1),
                    term="Spring",
                    academic_year=2026,
                )
            )
            db.add(
                Transaction(
                    reference_no="PAY-T1",
                    student_id=2026002,
                    transaction_type="Payment Receipt",
                    description="Pay",
                    debit=0.0,
                    credit=2500.0,
                    entry_date=datetime.date(2026, 2, 2),
                    term="Spring",
                    academic_year=2026,
                )
            )
            db.add(
                Transaction(
                    reference_no="INV-TEST",
                    student_id=2026003,
                    transaction_type="Invoice",
                    description="Ignored test",
                    debit=99999.0,
                    credit=0.0,
                    entry_date=datetime.date(2026, 2, 3),
                    term="Spring",
                    academic_year=2026,
                )
            )
            db.commit()

        admin_tok = self._login("admin_tester", "AdminPass123!").json()["access_token"]
        res = self.client.get(
            "/api/dashboard/metrics",
            headers={"Authorization": f"Bearer {admin_tok}"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["metrics"]["total_students"], 2)
        self.assertEqual(data["metrics"]["active_count"], 1)
        self.assertAlmostEqual(data["metrics"]["gross_billed"], 10000.0)
        self.assertAlmostEqual(data["metrics"]["total_payments"], 2500.0)
        self.assertAlmostEqual(data["metrics"]["net_balance"], 7500.0)

    def test_08_sanitizers_and_database_indexes(self):
        self.assertEqual(escape_pdf_text('<script>"a&b"'), '&lt;script&gt;"a&amp;b"')
        self.assertEqual(sanitize_excel_cell("=CMD()"), "'=CMD()")
        self.assertEqual(sanitize_excel_cell("  +1+1"), "'  +1+1")
        self.assertEqual(sanitize_excel_cell(1234.5), 1234.5)
        self.assertNotIn("..", safe_filename("../../secret\r\n.xlsx"))

        with engine.connect() as conn:
            indexes = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='index'")
                ).fetchall()
            }
        expected_indexes = {
            "ix_student_college",
            "ix_student_email",
            "ix_stat_student_id",
            "ix_stat_status_term_yr",
            "ix_tx_term_yr_type",
            "ix_tx_entry_date",
            "ix_audit_created_at",
            "ix_audit_user_action",
        }
        self.assertTrue(expected_indexes.issubset(indexes), f"Missing indexes: {expected_indexes - indexes}")


if __name__ == "__main__":
    unittest.main()
