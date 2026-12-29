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
from urllib.parse import urlencode, urlsplit

# Configure isolated temp SQLite database BEFORE importing backend modules
_TEMP_DB = tempfile.NamedTemporaryFile(prefix="fin_ar_test_", suffix=".db", delete=False)
_TEMP_DB_PATH = _TEMP_DB.name
_TEMP_DB.close()

_TEMP_FAWRY_DB = tempfile.NamedTemporaryFile(prefix="fawry_test_", suffix=".db", delete=False)
_TEMP_FAWRY_DB_PATH = _TEMP_FAWRY_DB.name
_TEMP_FAWRY_DB.close()

os.environ["TURSO_DATABASE_URL"] = ""
os.environ["TURSO_AUTH_TOKEN"] = ""
os.environ["AUTH_TURSO_DATABASE_URL"] = ""
os.environ["AUTH_TURSO_AUTH_TOKEN"] = ""
os.environ["AUTH_DB_URL"] = f"sqlite:///{_TEMP_FAWRY_DB_PATH}"
os.environ["DB_URL"] = f"sqlite:///{_TEMP_DB_PATH}"
os.environ["JWT_SECRET"] = "test-secret-key-for-security-unit-tests-only"
os.environ["SSO_HANDOFF_SECRET"] = "shared-sso-handoff-secret-for-tests"
os.environ["FAWRY_APP_URL"] = "https://fawry.example.com"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import bcrypt  # noqa: E402
import jwt as jose_jwt  # noqa: E402
from unittest.mock import MagicMock, patch  # noqa: E402
from sqlalchemy import text  # noqa: E402

import main  # noqa: E402
import fawry_bridge  # noqa: E402
from api.auth import SSO_PURPOSE, get_sso_secret, hash_pw, verify_pw  # noqa: E402
from auth_store import PRIMARY_ADMIN_EMAIL, _TursoHttpAuthStore, get_auth_store, reset_auth_store  # noqa: E402
from models import SessionLocal, Student, StudentStatus, Transaction, engine, init_db  # noqa: E402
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
        split = urlsplit(path)
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": split.path,
            "raw_path": split.path.encode("ascii"),
            "query_string": split.query.encode("ascii"),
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
        reset_auth_store()
        fawry_bridge.invalidate_student_cache()
        init_db()
        fawry_bridge.init_local_fawry_tables_for_tests()
        auth_store = get_auth_store()
        auth_store.create_user(PRIMARY_ADMIN_EMAIL, hash_pw("PrimaryPass123!"), "admin", "test_seed")
        auth_store.create_user("admin_tester@nu.edu.eg", hash_pw("AdminPass123!"), "admin", "test_seed")
        auth_store.create_user("accountant_tester@nu.edu.eg", hash_pw("AcctPass123!"), "accountant", "test_seed")
        auth_store.create_user("operator_tester@nu.edu.eg", hash_pw("StaffPass123!"), "operator", "test_seed")
        auth_store.create_user("viewer_tester@nu.edu.eg", hash_pw("ViewerPass123!"), "viewer", "test_seed")
        auth_store.create_user("lockout_tester@nu.edu.eg", hash_pw("LockPass123!"), "viewer", "test_seed")
        legacy_hash = bcrypt.hashpw(b"LegacyPass123!", bcrypt.gensalt()).decode("utf-8").replace("$2b$", "$2a$", 1)
        auth_store.create_user("legacy_bcrypt@nu.edu.eg", legacy_hash, "operator", "test_seed")
        cls.client = _AsgiClient(main.app)

    @classmethod
    def tearDownClass(cls):
        try:
            get_auth_store()._backend._engine.dispose()
        except Exception:
            pass
        engine.dispose()
        for p in (_TEMP_DB_PATH, _TEMP_FAWRY_DB_PATH):
            try:
                os.remove(p)
            except OSError:
                pass

    def setUp(self):
        try:
            main.app.state.limiter.reset()
        except Exception:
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
            r = self._login("lockout_tester@nu.edu.eg", "WrongPass!")
            self.assertEqual(r.status_code, 401, f"Expected 401 on failure {i+1}")

        blocked = self._login("lockout_tester@nu.edu.eg", "LockPass123!")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("retry-after", blocked.headers)
        self.assertGreater(int(blocked.headers["retry-after"]), 0)

    def test_03_logout_revokes_token_immediately(self):
        login_res = self._login("operator_tester@nu.edu.eg", "StaffPass123!")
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
        login_res = self._login("operator_tester@nu.edu.eg", "StaffPass123!")
        self.assertEqual(login_res.status_code, 200)
        old_token = login_res.json()["access_token"]

        short_res = self.client.post(
            "/api/auth/change-password",
            json={
                "username": "operator_tester@nu.edu.eg",
                "current_password": "StaffPass123!",
                "new_password": "short",
            },
        )
        self.assertEqual(short_res.status_code, 400)

        ok_res = self.client.post(
            "/api/auth/change-password",
            json={
                "username": "operator_tester@nu.edu.eg",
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
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        staff_tok = self._login("operator_tester@nu.edu.eg", "NewStaffPass456!").json()["access_token"]

        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}
        users = self.client.get("/api/admin/users", headers=admin_hdrs).json()
        admin_id = next(u["id"] for u in users if u["username"] == "admin_tester@nu.edu.eg")
        staff_id = next(u["id"] for u in users if u["username"] == "operator_tester@nu.edu.eg")

        self_demote = self.client.put(
            f"/api/admin/users/{admin_id}",
            headers=admin_hdrs,
            json={"role": "viewer", "is_active": True},
        )
        self.assertEqual(self_demote.status_code, 400)

        upd_staff = self.client.put(
            f"/api/admin/users/{staff_id}",
            headers=admin_hdrs,
            json={"role": "viewer", "is_active": True},
        )
        self.assertEqual(upd_staff.status_code, 200)

        self.assertEqual(
            self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {staff_tok}"}).status_code,
            401,
        )

    def test_06_policy_upload_bounds_extensions_and_header_sanitization(self):
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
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

        # Policy files live in Cloudflare R2; stand in for it with a dict.
        import r2_storage
        from unittest import mock
        stored: dict[str, tuple[bytes, str]] = {}

        def fake_upload(key, data, content_type):
            stored[key] = (data, content_type)

        def fake_download(key):
            if key not in stored:
                raise r2_storage.R2ObjectNotFoundError("missing")
            return stored[key]

        with mock.patch.object(r2_storage, "is_r2_configured", return_value=True),              mock.patch.object(r2_storage, "upload_object", side_effect=fake_upload),              mock.patch.object(r2_storage, "download_object", side_effect=fake_download):
            good = self.client.post(
                "/api/policies/upload",
                headers=admin_hdrs,
                data={"title": "Tuition Rules", "academic_year": "2026"},
                files={"file": ('../../evil"name?.pdf', io.BytesIO(b"%PDF-1.4\n"), "application/pdf")},
            )
            self.assertEqual(good.status_code, 200, good.content)
            doc_id = good.json()["id"]

            dl = self.client.get(f"/api/policies/{doc_id}/download", headers=admin_hdrs)
            self.assertEqual(dl.status_code, 200, dl.content)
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

        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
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

    def test_09_all_four_roles_rbac(self):
        viewer_tok = self._login("viewer_tester@nu.edu.eg", "ViewerPass123!").json()["access_token"]
        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]

        # Viewer is blocked from both write endpoints and admin endpoints
        self.assertEqual(
            self.client.post(
                "/api/scholarships/",
                headers={"Authorization": f"Bearer {viewer_tok}"},
                json={"student_id": 2026001, "scholarship_type_id": 1, "percentage": 10.0, "term": "Spring", "academic_year": 2026},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/admin/users", headers={"Authorization": f"Bearer {viewer_tok}"}).status_code,
            403,
        )

        # Accountant is allowed past editor dependency (not 403), blocked on admin endpoints (403)
        acct_write = self.client.put(
            "/api/explorer/2026001/master",
            headers={"Authorization": f"Bearer {acct_tok}"},
            json={"sponsor_name": "Updated"},
        )
        self.assertNotEqual(acct_write.status_code, 403)
        self.assertEqual(
            self.client.get("/api/admin/users", headers={"Authorization": f"Bearer {acct_tok}"}).status_code,
            403,
        )

        # Admin is allowed on admin endpoints
        self.assertEqual(
            self.client.get("/api/admin/users", headers={"Authorization": f"Bearer {admin_tok}"}).status_code,
            200,
        )

    def test_10_legacy_bcrypt_verifies_and_upgrades_to_scrypt(self):
        login_res = self._login("legacy_bcrypt@nu.edu.eg", "LegacyPass123!")
        self.assertEqual(login_res.status_code, 200)
        self.assertEqual(login_res.json()["user_role"], "operator")

        upgraded = get_auth_store().get_login_by_email("legacy_bcrypt@nu.edu.eg")
        self.assertIsNotNone(upgraded)
        self.assertTrue(upgraded.password_hash.startswith("scrypt:"))
        self.assertTrue(verify_pw("LegacyPass123!", upgraded.password_hash))

        second_login = self._login("legacy_bcrypt@nu.edu.eg", "LegacyPass123!")
        self.assertEqual(second_login.status_code, 200)

    def test_11_primary_admin_protection_and_user_creation(self):
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}
        users = self.client.get("/api/admin/users", headers=admin_hdrs).json()
        primary_user = next(u for u in users if u["username"] == PRIMARY_ADMIN_EMAIL)
        self.assertTrue(primary_user["is_primary_admin"])

        # Another admin cannot demote, deactivate, or reset password of primary admin
        self.assertEqual(
            self.client.put(
                f"/api/admin/users/{primary_user['id']}",
                headers=admin_hdrs,
                json={"role": "viewer", "is_active": True},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(
                f"/api/admin/users/{primary_user['id']}",
                headers=admin_hdrs,
                json={"role": "admin", "is_active": False},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(
                f"/api/admin/users/{primary_user['id']}",
                headers=admin_hdrs,
                json={"role": "admin", "is_active": True, "password": "HackPassword99!"},
            ).status_code,
            403,
        )

        # Primary admin can sign in and create a new operator user
        primary_tok = self._login(PRIMARY_ADMIN_EMAIL, "PrimaryPass123!").json()["access_token"]
        create_res = self.client.post(
            "/api/admin/users",
            headers={"Authorization": f"Bearer {primary_tok}"},
            json={"username": "new_op@nu.edu.eg", "password": "NewOpPass123!", "role": "operator"},
        )
        self.assertEqual(create_res.status_code, 200)
        new_op_login = self._login("new_op@nu.edu.eg", "NewOpPass123!")
        self.assertEqual(new_op_login.status_code, 200)
        self.assertEqual(new_op_login.json()["user_role"], "operator")

    def test_12_deactivation_revokes_session_immediately(self):
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}
        op_tok = self._login("new_op@nu.edu.eg", "NewOpPass123!").json()["access_token"]

        users = self.client.get("/api/admin/users", headers=admin_hdrs).json()
        op_id = next(u["id"] for u in users if u["username"] == "new_op@nu.edu.eg")

        deact = self.client.put(
            f"/api/admin/users/{op_id}",
            headers=admin_hdrs,
            json={"role": "operator", "is_active": False},
        )
        self.assertEqual(deact.status_code, 200)
        self.assertEqual(
            self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {op_tok}"}).status_code,
            401,
        )
        self.assertEqual(self._login("new_op@nu.edu.eg", "NewOpPass123!").status_code, 403)

    def test_13_turso_http_pipeline_serializer_and_parser(self):
        store = _TursoHttpAuthStore("libsql://test-db-org.turso.io", "fake-token")
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "results": [
                {
                    "type": "ok",
                    "response": {
                        "type": "execute",
                        "result": {
                            "cols": [
                                {"name": "id"},
                                {"name": "email"},
                                {"name": "password_hash"},
                                {"name": "tv"},
                                {"name": "last_sign_in_at"},
                                {"name": "role"},
                                {"name": "is_active"},
                            ],
                            "rows": [
                                [
                                    {"type": "text", "value": "uuid-123"},
                                    {"type": "text", "value": "user@nu.edu.eg"},
                                    {"type": "text", "value": "scrypt:abc:def"},
                                    {"type": "integer", "value": "2"},
                                    {"type": "null"},
                                    {"type": "text", "value": "accountant"},
                                    {"type": "integer", "value": "1"},
                                ]
                            ],
                            "affected_row_count": 0,
                        },
                    },
                },
                {"type": "close"},
            ]
        }
        with patch.object(store.session, "post", return_value=mock_resp) as mock_post:
            from auth_store import AuthStore

            wrapped = AuthStore(store)
            rec = wrapped.get_login_by_email("USER@nu.edu.eg")
            self.assertIsNotNone(rec)
            self.assertEqual(rec.id, "uuid-123")
            self.assertEqual(rec.email, "user@nu.edu.eg")
            self.assertEqual(rec.token_version, 2)
            self.assertEqual(rec.role, "accountant")
            self.assertTrue(rec.is_active)
            called_url = mock_post.call_args[0][0]
            self.assertEqual(called_url, "https://test-db-org.turso.io/v2/pipeline")
            sent_json = mock_post.call_args[1]["json"]
            self.assertEqual(sent_json["requests"][0]["stmt"]["args"], [{"type": "text", "value": "user@nu.edu.eg"}])

    def test_14_shared_student_master_and_deduplication(self):
        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            """
            INSERT INTO student_master (student_id, full_name, arabic_name, email, mobile, college, program, guardian_name, guardian_mobile, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ["2026901", "Salma Fawry", "سلمى فوري", "salma@nu.edu.eg", "01001112223", "BBA", "Finance", "Khaled", "01009998887", "SIS"],
        )
        fawry_bridge.invalidate_student_cache()

        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        acct_hdrs = {"Authorization": f"Bearer {acct_tok}"}

        search_res = self.client.get("/api/lookups/students/search?q=2026901", headers=acct_hdrs)
        self.assertEqual(search_res.status_code, 200)
        self.assertTrue(any(r["id"] == 2026901 and r["name"] == "Salma Fawry" for r in search_res.json()))

        prof_res = self.client.get("/api/explorer/profile/2026901", headers=acct_hdrs)
        self.assertEqual(prof_res.status_code, 200)
        st = prof_res.json()["student"]
        self.assertEqual(st["name"], "Salma Fawry")
        self.assertEqual(st["arabic_name"], "سلمى فوري")
        self.assertEqual(st["guardian_name"], "Khaled")
        self.assertEqual(st["identity_source"], "fawry_master")

        # Registering a student stores identity in Fawry student_master without duplicating locally
        reg_res = self.client.post(
            "/api/registration/",
            headers=acct_hdrs,
            json={
                "id": 2026902,
                "name": "Omar Reg",
                "college": "ENG",
                "program": "CS",
                "price_per_hr": 3200.0,
                "email": "omar@nu.edu.eg",
            },
        )
        self.assertEqual(reg_res.status_code, 200)
        with SessionLocal() as db:
            local_902 = db.get(Student, 2026902)
            self.assertIsNotNone(local_902)
            self.assertIsNone(local_902.name)
            self.assertIsNone(local_902.college)
            self.assertEqual(local_902.price_per_hr, 3200.0)
        self.assertEqual(fawry_bridge.get_student(2026902).full_name, "Omar Reg")

        # Deduplicate existing local students (e.g. 2026001 from test_07)
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        dedup = self.client.post("/api/admin/fixes/deduplicate-students", headers={"Authorization": f"Bearer {admin_tok}"})
        self.assertEqual(dedup.status_code, 200)
        self.assertGreaterEqual(dedup.json()["deduplicated_rows"], 1)
        with SessionLocal() as db:
            local_001 = db.get(Student, 2026001)
            self.assertIsNone(local_001.name)
            self.assertIsNone(local_001.college)
        self.assertEqual(fawry_bridge.get_student(2026001).full_name, "Ahmed")
        dash = self.client.get("/api/dashboard/metrics", headers=acct_hdrs)
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.json()["metrics"]["total_students"], 3)

    def test_15_shared_period_locks_block_writes(self):
        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            "INSERT INTO closed_periods (period_month, is_closed, closed_by) VALUES (?, 1, ?)",
            ["2026-01", "ammahmoud@nu.edu.eg"],
        )
        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        acct_hdrs = {"Authorization": f"Bearer {acct_tok}"}

        locked_res = self.client.post(
            "/api/operations/transaction",
            headers=acct_hdrs,
            json={
                "action_type": "Other Fees",
                "student_id": 2026902,
                "date": "2026-01-15",
                "term": "Spring",
                "year": 2026,
                "fee_amount": 500.0,
                "description": "Locked month fee",
            },
        )
        self.assertEqual(locked_res.status_code, 403)
        self.assertIn("closed", locked_res.json()["detail"].lower())

        open_res = self.client.post(
            "/api/operations/transaction",
            headers=acct_hdrs,
            json={
                "action_type": "Other Fees",
                "student_id": 2026902,
                "date": "2026-02-15",
                "term": "Spring",
                "year": 2026,
                "fee_amount": 500.0,
                "description": "Open month fee",
            },
        )
        self.assertEqual(open_res.status_code, 200)

    def test_16_fawry_live_payment_sync_preview_and_post(self):
        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            """
            INSERT INTO transactions (reference_number, payment_date, student_id, total_amount, net_amount, payment_status, item_name, item_price, mapping, bank, id_status, is_settled)
            VALUES (?, ?, ?, ?, ?, 'PAID', ?, ?, ?, ?, 'Valid', 1)
            """,
            ["FAW-9001", "2026-02-20", "2026901", 15000.0, 14950.0, "Spring Tuition", 15000.0, "Tuition", "Fawry"],
        )

        # Operator can preview but cannot post (403)
        op_tok = self._login("legacy_bcrypt@nu.edu.eg", "LegacyPass123!").json()["access_token"]
        op_hdrs = {"Authorization": f"Bearer {op_tok}"}
        prev_res = self.client.get("/api/fawry-sync/preview", headers=op_hdrs)
        self.assertEqual(prev_res.status_code, 200)
        self.assertTrue(prev_res.json()["connected"])
        self.assertTrue(any(p["reference_number"] == "FAW-9001" for p in prev_res.json()["pending"]))

        op_post = self.client.post(
            "/api/fawry-sync/post",
            headers=op_hdrs,
            json={"term": "Spring", "year": 2026, "reference_numbers": ["FAW-9001"]},
        )
        self.assertEqual(op_post.status_code, 403)

        # Accountant posts cleanly and auto-creates local billing stub for 2026901
        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        acct_hdrs = {"Authorization": f"Bearer {acct_tok}"}
        post_res = self.client.post(
            "/api/fawry-sync/post",
            headers=acct_hdrs,
            json={"term": "Spring", "year": 2026, "reference_numbers": ["FAW-9001"]},
        )
        self.assertEqual(post_res.status_code, 200)
        self.assertEqual(post_res.json()["posted_count"], 1)
        self.assertAlmostEqual(post_res.json()["total_amount"], 15000.0)

        # Deduplication prevents posting the same payment twice
        dup_post = self.client.post(
            "/api/fawry-sync/post",
            headers=acct_hdrs,
            json={"term": "Spring", "year": 2026, "reference_numbers": ["FAW-9001"]},
        )
        self.assertEqual(dup_post.status_code, 200)
        self.assertEqual(dup_post.json()["posted_count"], 0)
        self.assertEqual(dup_post.json()["skipped_count"], 1)

        prev_after = self.client.get("/api/fawry-sync/preview", headers=acct_hdrs)
        self.assertEqual(prev_after.json()["already_synced_count"], 1)
        self.assertFalse(any(p["reference_number"] == "FAW-9001" for p in prev_after.json()["pending"]))

    def test_17_sso_handoff_issue_exchange_and_isolation(self):
        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        issued = self.client.post("/api/auth/sso/issue", headers={"Authorization": f"Bearer {acct_tok}"})
        self.assertEqual(issued.status_code, 200)
        self.assertEqual(issued.json()["target_url"], "https://fawry.example.com")
        outbound_ticket = issued.json()["ticket"]
        self.assertEqual(len(outbound_ticket), 64)

        # Outbound SSO ticket must NOT work as a Bearer token on /api/auth/me
        self.assertEqual(
            self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {outbound_ticket}"}).status_code,
            401,
        )
        # Outbound ticket is for 'fawry', so exchanging it back on A/R must fail (401)
        self.assertEqual(
            self.client.post("/api/auth/sso/exchange", json={"ticket": outbound_ticket}).status_code,
            401,
        )
        # And Fawry Query can consume that exact ticket from sso_tickets once
        consumed = get_auth_store().consume_sso_ticket(outbound_ticket, "fawry")
        self.assertIsNotNone(consumed)
        self.assertEqual(consumed["email"], "accountant_tester@nu.edu.eg")
        # Replay fails
        self.assertIsNone(get_auth_store().consume_sso_ticket(outbound_ticket, "fawry"))

        # DB-backed inbound ticket (Fawry -> A/R) works even without matching SSO_HANDOFF_SECRET
        acct_rec = get_auth_store().get_login_by_email("accountant_tester@nu.edu.eg")
        db_inbound = get_auth_store().create_sso_ticket(
            user_id=acct_rec.id,
            email=acct_rec.email,
            tv=acct_rec.token_version,
            target="ar",
            ttl_seconds=120,
        )
        exch_db = self.client.post("/api/auth/sso/exchange", json={"ticket": db_inbound})
        self.assertEqual(exch_db.status_code, 200)
        self.assertEqual(exch_db.json()["user_role"], "accountant")
        self.assertEqual(exch_db.json()["username"], "accountant_tester@nu.edu.eg")
        # Replay of consumed DB ticket fails
        self.assertEqual(
            self.client.post("/api/auth/sso/exchange", json={"ticket": db_inbound}).status_code,
            401,
        )

        # The old stateless JWT tickets are no longer accepted: only single-use DB tickets
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        inbound_ticket = jose_jwt.encode(
            {
                "purpose": SSO_PURPOSE,
                "sub": acct_rec.id,
                "email": acct_rec.email,
                "tv": acct_rec.token_version,
                "from": "fawry",
                "to": "ar",
                "iat": now_ts,
                "exp": now_ts + 45,
            },
            get_sso_secret(),
            algorithm="HS256",
        )
        exch = self.client.post("/api/auth/sso/exchange", json={"ticket": inbound_ticket})
        self.assertEqual(exch.status_code, 401)

        # Peek tells whose ticket it is without using it up; the exchange still works after.
        peek_ticket = get_auth_store().create_sso_ticket(
            user_id=acct_rec.id, email=acct_rec.email, tv=acct_rec.token_version, target="ar", ttl_seconds=120,
        )
        peek = self.client.post("/api/auth/sso/peek", json={"ticket": peek_ticket})
        self.assertEqual(peek.status_code, 200)
        self.assertEqual(peek.json(), {"email": "accountant_tester@nu.edu.eg"})
        self.assertEqual(self.client.post("/api/auth/sso/exchange", json={"ticket": peek_ticket}).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/sso/peek", json={"ticket": peek_ticket}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/sso/peek", json={"ticket": outbound_ticket}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/sso/peek", json={"ticket": "nope"}).status_code, 401)

    def test_18_registration_duplicate_id_protection(self):
        import pandas as pd

        fawry_backend = get_auth_store()._backend
        fawry_backend.execute_write(
            """
            INSERT OR REPLACE INTO student_master (student_id, full_name, college, program, email, mobile, national_id, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Fawry')
            """,
            ["2026952", "Hana Master", "BBA", "Finance", "hana@nu.edu.eg", "01011112222", "30101010000001"],
        )
        fawry_backend.execute_write(
            """
            INSERT OR REPLACE INTO student_master (student_id, full_name, college, program, email, mobile, national_id, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Fawry')
            """,
            ["2026953", "Karim Master", "IT_CS", "AI", "karim@nu.edu.eg", "01033334444", "30101010000002"],
        )
        fawry_bridge.invalidate_student_cache()

        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        hdrs = {"Authorization": f"Bearer {acct_tok}"}

        # 1. Lookup checks: master-only, already-in-A/R, and available new
        lk_master = self.client.get("/api/registration/lookup/2026952", headers=hdrs)
        self.assertEqual(lk_master.status_code, 200)
        self.assertFalse(lk_master.json()["exists_in_ar"])
        self.assertTrue(lk_master.json()["exists_in_master"])
        self.assertEqual(lk_master.json()["student"]["name"], "Hana Master")
        self.assertEqual(lk_master.json()["student"]["college"], "BBA")

        lk_dup = self.client.get("/api/registration/lookup/2026902", headers=hdrs)
        self.assertEqual(lk_dup.status_code, 200)
        self.assertTrue(lk_dup.json()["exists_in_ar"])

        lk_new = self.client.get("/api/registration/lookup/2026999", headers=hdrs)
        self.assertEqual(lk_new.status_code, 200)
        self.assertFalse(lk_new.json()["exists_in_ar"])
        self.assertFalse(lk_new.json()["exists_in_master"])
        self.assertIsNone(lk_new.json()["student"])

        # 2. Manual registration rejects existing Finance A/R ID with 409
        dup_reg = self.client.post(
            "/api/registration/",
            headers=hdrs,
            json={
                "id": 2026902,
                "name": "Duplicate Attempt",
                "college": "ENG",
                "price_per_hr": 5000.0,
            },
        )
        self.assertEqual(dup_reg.status_code, 409)
        self.assertIn("duplicate", dup_reg.json()["detail"].lower())

        # 3. Manual registration links existing master student without overwriting master identity
        link_res = self.client.post(
            "/api/registration/",
            headers=hdrs,
            json={
                "id": 2026952,
                "name": "Should Not Overwrite",
                "college": "ENG",
                "price_per_hr": 4200.0,
                "admit_year": 2026,
            },
        )
        self.assertEqual(link_res.status_code, 200)
        self.assertTrue(link_res.json().get("linked_existing_master"))
        master_952 = fawry_bridge.get_student(2026952, force_refresh=True)
        self.assertEqual(master_952.full_name, "Hana Master")
        self.assertEqual(master_952.college, "BBA")

        # Re-submitting 2026952 now fails with 409
        dup_952 = self.client.post(
            "/api/registration/",
            headers=hdrs,
            json={"id": 2026952, "price_per_hr": 4500.0},
        )
        self.assertEqual(dup_952.status_code, 409)

        # 4. Bulk Excel registration rejects intra-file duplicates and existing A/R IDs,
        #    and links master-only IDs with blank Name/College without overwriting master.
        rows = [
            {"ID": 2026950, "Name": "Nour Bulk", "College": "ENG", "Price Per Hr": 4100.0, "Admit Year": 2026},
            {"ID": 2026950, "Name": "Nour Dup In File", "College": "ENG", "Price Per Hr": 9999.0, "Admit Year": 2026},
            {"ID": 2026902, "Name": "Omar Existing", "College": "ENG", "Price Per Hr": 8888.0, "Admit Year": 2026},
            {"ID": 2026953, "Name": "", "College": "", "Price Per Hr": 4300.0, "Admit Year": 2026},
        ]
        xlsx_buf = io.BytesIO()
        pd.DataFrame(rows).to_excel(xlsx_buf, index=False)
        xlsx_buf.seek(0)

        bulk_res = self.client.post(
            "/api/registration/bulk",
            headers=hdrs,
            files={
                "file": (
                    "students.xlsx",
                    xlsx_buf,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(bulk_res.status_code, 200)
        payload = bulk_res.json()
        self.assertEqual(payload["new_count"], 1)
        self.assertEqual(payload["linked_count"], 1)
        self.assertEqual(payload["failed_count"], 2)

        reasons = {int(r["ID"]): r["Error Reason"] for r in payload["failed_rows"]}
        self.assertIn("duplicate student id inside uploaded file", reasons[2026950].lower())
        self.assertIn("already exists in finance a/r", reasons[2026902].lower())

        # Verify 2026950 kept first row's price, and 2026953 kept master identity intact
        with SessionLocal() as db:
            st_950 = db.get(Student, 2026950)
            st_953 = db.get(Student, 2026953)
            self.assertIsNotNone(st_950)
            self.assertEqual(st_950.price_per_hr, 4100.0)
            self.assertIsNotNone(st_953)
            self.assertEqual(st_953.price_per_hr, 4300.0)
            self.assertIsNone(st_953.name)
        master_953 = fawry_bridge.get_student(2026953, force_refresh=True)
        self.assertEqual(master_953.full_name, "Karim Master")
        self.assertEqual(master_953.college, "IT_CS")

    def test_19_compressed_exports_roundtrip_and_size(self):
        import zipfile
        import pandas as pd
        from export_utils import dataframe_to_compressed_excel

        # 1. Edge-case data roundtrip with both include_cell_refs=False and True
        edge_df = pd.DataFrame([
            {
                "ID": 1001,
                "Name": "سلمى <أحمد> & 'علي'",
                "Notes": "  padded text  ",
                "Ctrl": "bad\x00char",
                "Flag": True,
                "Amount": 1250.5,
                "Whole": 3000.0,
                "Missing": None,
            },
            {
                "ID": 1002,
                "Name": "سلمى <أحمد> & 'علي'",
                "Notes": "unique inline",
                "Ctrl": None,
                "Flag": False,
                "Amount": float("nan"),
                "Whole": 0.0,
                "Missing": "ok",
            },
        ])
        for include_refs in (False, True):
            raw_xlsx = dataframe_to_compressed_excel(
                edge_df, sheet_name="Test[Sheet]:*1", include_cell_refs=include_refs
            )
            with zipfile.ZipFile(io.BytesIO(raw_xlsx), "r") as zf:
                for info in zf.infolist():
                    self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)
            parsed = pd.read_excel(io.BytesIO(raw_xlsx))
            self.assertEqual(len(parsed), 2)
            self.assertEqual(int(parsed.loc[0, "ID"]), 1001)
            self.assertEqual(parsed.loc[0, "Name"], "سلمى <أحمد> & 'علي'")
            self.assertEqual(parsed.loc[0, "Notes"], "  padded text  ")
            self.assertEqual(parsed.loc[0, "Ctrl"], "badchar")
            self.assertEqual(bool(parsed.loc[0, "Flag"]), True)
            self.assertAlmostEqual(float(parsed.loc[0, "Amount"]), 1250.5)
            self.assertEqual(int(parsed.loc[0, "Whole"]), 3000)
            self.assertEqual(parsed.loc[1, "Missing"], "ok")

        # 2. Size reduction >50% vs default df.to_excel on a 2,000-row ledger DataFrame
        ledger_df = pd.DataFrame([
            {
                "Student ID": 20260000 + (i % 200),
                "Student Name": f"Ahmed Mohamed {i % 200}",
                "College": ["ENG", "BBA", "IT_CS", "BIO_TECH"][i % 4],
                "Reference": f"TUIT-{i:06d}",
                "Date": f"2026-02-{(i % 28) + 1:02d}",
                "Type": "Tuition Invoice",
                "Term": "Spring",
                "Year": 2026,
                "Debit": 45000.0 if i % 2 == 0 else 0.0,
                "Credit": 0.0 if i % 2 == 0 else 45000.0,
            }
            for i in range(2000)
        ])
        default_buf = io.BytesIO()
        ledger_df.to_excel(default_buf, index=False)
        compact_bytes = dataframe_to_compressed_excel(ledger_df, sheet_name="Ledger")
        self.assertLess(len(compact_bytes), len(default_buf.getvalue()) * 0.5)

        # 3. Verify real API export endpoints produce valid compressed xlsx/pdf files
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}

        for url in (
            "/api/explorer/export",
            "/api/statement/excel?sid=2026902",
            "/api/bulk/template/Bulk Payments",
            "/api/admin/fixes/template",
        ):
            res = self.client.get(url, headers=admin_hdrs)
            self.assertEqual(res.status_code, 200, msg=f"{url} returned {res.status_code}")
            df_out = pd.read_excel(io.BytesIO(res.content))
            self.assertGreaterEqual(len(df_out), 1)
            with zipfile.ZipFile(io.BytesIO(res.content), "r") as zf:
                for info in zf.infolist():
                    self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)

        pdf_res = self.client.get("/api/statement/pdf?sid=2026902", headers=admin_hdrs)
        self.assertEqual(pdf_res.status_code, 200)
        self.assertTrue(pdf_res.content.startswith(b"%PDF"))

    def test_20_concurrent_writes_and_retry_resilience(self):
        import concurrent.futures
        import re
        from types import SimpleNamespace
        from security import with_db_write_retry

        # 1. with_db_write_retry retries SQLITE_BUSY/locked errors and stops immediately on non-lock errors
        calls = {"n": 0}

        def _flaky_write():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("database is locked")
            return "committed"

        self.assertEqual(with_db_write_retry(_flaky_write, attempts=4, base_delay_s=0.01), "committed")
        self.assertEqual(calls["n"], 3)

        non_lock_calls = {"n": 0}

        def _non_lock_fail():
            non_lock_calls["n"] += 1
            raise ValueError("bad input")

        with self.assertRaises(ValueError):
            with_db_write_retry(_non_lock_fail, attempts=4, base_delay_s=0.01)
        self.assertEqual(non_lock_calls["n"], 1)

        # 2. Five concurrent threads posting transactions simultaneously all succeed with unique ref numbers
        acct_tok = self._login("accountant_tester@nu.edu.eg", "AcctPass123!").json()["access_token"]
        acct_hdrs = {"Authorization": f"Bearer {acct_tok}"}

        def _post_concurrent(idx: int):
            return self.client.post(
                "/api/operations/transaction",
                headers=acct_hdrs,
                json={
                    "action_type": "Other Fees",
                    "student_id": 2026902,
                    "date": "2026-03-10",
                    "term": "Spring",
                    "year": 2026,
                    "fee_amount": float(601 + idx),
                    "description": f"Concurrent load fee #{idx}",
                },
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(pool.map(_post_concurrent, range(5)))

        refs = []
        for r in responses:
            self.assertEqual(r.status_code, 200, msg=r.content.decode("utf-8", errors="ignore"))
            m = re.search(r"(FEE-\d+)", r.json()["message"])
            self.assertIsNotNone(m)
            refs.append(m.group(1))
        self.assertEqual(len(set(refs)), 5)

        with SessionLocal() as db:
            db_count = (
                db.query(Transaction)
                .filter(Transaction.student_id == 2026902, Transaction.reference_no.in_(refs))
                .count()
            )
            self.assertEqual(db_count, 5)

        # 3. Verify global_exception_handler returns X-DB-Retryable: 1 on exhausted SQLITE_BUSY errors
        fake_req = SimpleNamespace(method="POST", url=SimpleNamespace(path="/api/operations/transaction"))
        resp_503 = asyncio.run(main.global_exception_handler(fake_req, RuntimeError("SQLITE_BUSY")))
        self.assertEqual(resp_503.status_code, 503)
        self.assertEqual(resp_503.headers.get("x-db-retryable"), "1")

    def test_21_level_normalization_and_college_mapping(self):
        from helpers import map_college_code, normalize_student_level

        self.assertEqual(normalize_student_level("(PG)"), "PG")
        self.assertEqual(normalize_student_level("(UG)"), "UG")
        self.assertEqual(normalize_student_level("Graduate"), "PG")
        self.assertEqual(normalize_student_level("Undergraduate"), "UG")
        self.assertIsNone(normalize_student_level(""))
        self.assertIsNone(normalize_student_level("UNKNOWN"))

        self.assertEqual(map_college_code("Engineering and Applied Sciences"), "ENG")
        self.assertEqual(map_college_code("Information Technology and Computer Scie"), "IT_CS")
        self.assertEqual(map_college_code("Business Administration"), "BBA")
        self.assertEqual(map_college_code("Biotechnology-Applied"), "BIO_TECH")
        self.assertEqual(map_college_code("Management of Technology"), "MOT")
        self.assertEqual(map_college_code("Graduate School of Education"), "EDU")
        self.assertEqual(map_college_code("Executive Education"), "EXEC")
        self.assertEqual(map_college_code(None), "UNASSIGNED")

    def test_22_pg_ug_registration_bulk_explorer_dashboard_reports_and_search(self):
        import openpyxl

        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}

        # 1. Manual registration with PG level & extra master fields
        reg_res = self.client.post(
            "/api/registration/",
            headers=admin_hdrs,
            json={
                "id": 2026981,
                "name": "Karim Postgraduate",
                "level": "(PG)",
                "arabic_name": "كريم دراسات عليا",
                "college": "ENG",
                "program": "(PG) Graduate / Master",
                "price_per_hr": 5000.0,
                "email": "karim.pg@nu.edu.eg",
                "personal_email": "karim@gmail.com",
                "mobile": "01012345678",
                "guardian_name": "Ahmed",
                "guardian_mobile": "01098765432",
            },
        )
        self.assertEqual(reg_res.status_code, 200, reg_res.content)

        # 2. Bulk registration Excel upload with PowerCampus Master columns
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append([
            "Student ID", "Level", "Full Name", "Arabic Name",
            "Email", "Personal Email", "Mobile", "National ID",
            "College", "Program", "Guardian Name", "Guardian Mobile",
        ])
        ws.append([
            "2026982", "(UG)", "Sara Undergraduate", "سارة",
            "sara.ug@nu.edu.eg", "sara@gmail.com", "01122334455", "30101010101010",
            "Information Technology and Computer Scie", "(UG) Undergraduate / Computer Science",
            "Mohamed", "01234567890",
        ])
        ws.append([
            "2026983", "(PG)", "Omar Master", "عمر",
            None, "omar@gmail.com", "01555666777", None,
            "Management of Technology", "(PG) Graduate / Master / MOT",
            None, None,
        ])
        xlsx_buf = io.BytesIO()
        wb.save(xlsx_buf)
        xlsx_buf.seek(0)

        bulk_res = self.client.post(
            "/api/registration/bulk",
            headers=admin_hdrs,
            files={
                "file": (
                    "master.xlsx",
                    xlsx_buf,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(bulk_res.status_code, 200, bulk_res.content)
        bulk_json = bulk_res.json()
        self.assertEqual(bulk_json["failed_count"], 0)
        self.assertEqual(bulk_json["success_count"], 2)

        # 3. Search endpoint returns level
        srch = self.client.get("/api/lookups/students/search?q=2026981", headers=admin_hdrs)
        self.assertEqual(srch.status_code, 200)
        items = srch.json()
        self.assertTrue(any(it["id"] == 2026981 and it["level"] == "PG" for it in items))

        # 4. Explorer profile GET, PUT & export
        prof = self.client.get("/api/explorer/profile/2026982", headers=admin_hdrs)
        self.assertEqual(prof.status_code, 200)
        st_data = prof.json()["student"]
        self.assertEqual(st_data["level"], "UG")
        self.assertEqual(st_data["college"], "IT_CS")
        self.assertEqual(st_data["guardian_name"], "Mohamed")

        upd = self.client.put(
            "/api/explorer/profile/2026982",
            headers=admin_hdrs,
            json={
                "name": "Sara Updated",
                "level": "PG",
                "arabic_name": "سارة محدثة",
                "college": "IT_CS",
                "program": "AI",
                "email": "sara.ug@nu.edu.eg",
                "personal_email": "sara.new@gmail.com",
                "mobile": "01122334455",
                "guardian_name": "Mohamed",
                "guardian_mobile": "01234567890",
                "price_per_hr": 4500.0,
            },
        )
        self.assertEqual(upd.status_code, 200)
        prof2 = self.client.get("/api/explorer/profile/2026982", headers=admin_hdrs).json()["student"]
        self.assertEqual(prof2["level"], "PG")
        self.assertEqual(prof2["personal_email"], "sara.new@gmail.com")

        # 5. Dashboard level filter & ug_count / pg_count
        dash_all = self.client.get("/api/dashboard/metrics?level=All%20Levels", headers=admin_hdrs).json()
        self.assertEqual(dash_all["metrics"]["pg_count"], 3)  # 2026981, 2026982 (updated to PG), 2026983
        dash_pg = self.client.get("/api/dashboard/metrics?level=PG", headers=admin_hdrs).json()
        self.assertEqual(dash_pg["metrics"]["total_students"], 3)

        # 6. Reports level filter & Level column
        with SessionLocal() as db:
            db.add(
                Transaction(
                    reference_no="INV-PG1",
                    student_id=2026981,
                    transaction_type="Invoice",
                    description="PG Tuition",
                    debit=15000.0,
                    credit=0.0,
                    entry_date=datetime.date(2026, 3, 1),
                    term="Spring",
                    academic_year=2026,
                )
            )
            db.commit()

        rep = self.client.get(
            "/api/reports/generate?format=Accounting%20Summary&levels=PG",
            headers=admin_hdrs,
        )
        self.assertEqual(rep.status_code, 200, rep.content)
        rep_json = rep.json()
        self.assertIn("Level", rep_json["columns"])
        self.assertTrue(any(r.get("ID") == 2026981 and r.get("Level") == "PG" for r in rep_json["data"]))

    def test_23_targeted_master_search_and_zero_duplication_cold_cache(self):
        from unittest.mock import patch

        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}

        # Insert master-only student (zero row in Finance A/R local students table)
        backend = get_auth_store()._backend
        backend.execute_write(
            """
            INSERT INTO student_master
                (student_id, full_name, arabic_name, national_id, email, personal_email, college, program, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "2026991",
                "Ziad Master Only",
                "زياد ماستر",
                "29901011234567",
                "ziad.master@nu.edu.eg",
                "ziad.personal@gmail.com",
                "BBA",
                "Unlisted Program",
                "Fawry Import",
            ],
        )
        # Also create an AR billing-only stub (with level, no duplicated name/college) for a second master student
        backend.execute_write(
            """
            INSERT INTO student_master
                (student_id, full_name, arabic_name, national_id, email, college, source)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "2026992",
                "Laila Stub Only",
                "ليلى",
                "30001017654321",
                "laila.stub@nu.edu.eg",
                "ENG",
                "Fawry Import",
            ],
        )
        with SessionLocal() as db:
            self.assertIsNone(db.get(Student, 2026991))
            db.add(Student(id=2026992, level="PG", price_per_hr=0.0))
            db.add(
                Transaction(
                    reference_no="INV-M991",
                    student_id=2026991,
                    transaction_type="Invoice",
                    description="Master-only tuition",
                    debit=9000.0,
                    credit=0.0,
                    entry_date=datetime.date(2026, 3, 5),
                    term="Spring",
                    academic_year=2026,
                )
            )
            db.commit()

        def _forbid_full_dir(*args, **kwargs):
            raise AssertionError("should not load full directory")

        with patch.object(fawry_bridge, "get_student_directory", side_effect=_forbid_full_dir):
            # 1. Cold-cache search by ID, English name, Arabic name, email, and national ID
            for needle in ("2026991", "Ziad Master", "زياد", "ziad.master@nu.edu.eg", "29901011234567"):
                fawry_bridge.invalidate_student_cache()
                hits = fawry_bridge.search_students(needle, limit=10)
                self.assertTrue(any(h.student_id == 2026991 for h in hits), msg=f"Missing hit for {needle}")

            # 2. Cold-cache targeted helpers
            fawry_bridge.invalidate_student_cache()
            one = fawry_bridge.get_student(2026991)
            self.assertIsNotNone(one)
            self.assertEqual(one.full_name, "Ziad Master Only")

            fawry_bridge.invalidate_student_cache()
            batch = fawry_bridge.get_students_by_ids([2026991, 2026992])
            self.assertEqual(set(batch.keys()), {2026991, 2026992})
            self.assertEqual(batch[2026992].college, "ENG")

            fawry_bridge.invalidate_student_cache()
            cnt = fawry_bridge.get_student_master_count()
            self.assertGreaterEqual(cnt, 2)

            # 3. API search for master-only and stub-merged level (with cold cache)
            fawry_bridge.invalidate_student_cache()
            srch_only = self.client.get("/api/lookups/students/search?q=2026991", headers=admin_hdrs)
            self.assertEqual(srch_only.status_code, 200, srch_only.content)
            row_991 = next((r for r in srch_only.json() if r["id"] == 2026991), None)
            self.assertIsNotNone(row_991)
            self.assertEqual(row_991["name"], "Ziad Master Only")
            self.assertEqual(row_991["college"], "BBA")
            self.assertIsNone(row_991["level"])

            fawry_bridge.invalidate_student_cache()
            srch_stub = self.client.get("/api/lookups/students/search?q=Laila", headers=admin_hdrs)
            self.assertEqual(srch_stub.status_code, 200, srch_stub.content)
            row_992 = next((r for r in srch_stub.json() if r["id"] == 2026992), None)
            self.assertIsNotNone(row_992)
            self.assertEqual(row_992["name"], "Laila Stub Only")
            self.assertEqual(row_992["level"], "PG")
            self.assertEqual(row_992["college"], "ENG")

            # 4. Explorer profile and Statement search for master-only student (zero duplication)
            fawry_bridge.invalidate_student_cache()
            prof = self.client.get("/api/explorer/profile/2026991", headers=admin_hdrs)
            self.assertEqual(prof.status_code, 200, prof.content)
            self.assertEqual(prof.json()["student"]["name"], "Ziad Master Only")
            self.assertEqual(prof.json()["student"]["identity_source"], "fawry_master")

            fawry_bridge.invalidate_student_cache()
            stmt = self.client.get("/api/statement/search?sid=2026991", headers=admin_hdrs)
            self.assertEqual(stmt.status_code, 200, stmt.content)
            txs = stmt.json()["transactions"]
            self.assertEqual(len(txs), 1)
            self.assertEqual(txs[0]["Name"], "Ziad Master Only")
            self.assertEqual(txs[0]["College"], "BBA")

    def test_24_per_app_dissected_roles_and_sso_isolation(self):
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}
        store = get_auth_store()

        # 1. Payments-only accountant (ar_role='none', payments_role='accountant')
        res_pay_only = self.client.post(
            "/api/admin/users",
            headers=admin_hdrs,
            json={
                "username": "pay_only@nu.edu.eg",
                "password": "PayOnlyPass123!",
                "ar_role": "none",
                "payments_role": "accountant",
            },
        )
        self.assertEqual(res_pay_only.status_code, 200, res_pay_only.content)

        # Blocked from Finance A/R login (403) and SSO exchange into Finance A/R (403)
        pay_login = self._login("pay_only@nu.edu.eg", "PayOnlyPass123!")
        self.assertEqual(pay_login.status_code, 403, pay_login.content)
        self.assertIn("payments database only", pay_login.json()["detail"].lower())

        pay_rec = store.get_login_by_email("pay_only@nu.edu.eg")
        ticket_ar = store.create_sso_ticket(str(pay_rec.id), "pay_only@nu.edu.eg", pay_rec.token_version, "ar", 120)
        exch_pay = self.client.post("/api/auth/sso/exchange", json={"ticket": ticket_ar})
        self.assertEqual(exch_pay.status_code, 403, exch_pay.content)

        # 2. Finance A/R-only accountant (ar_role='accountant', payments_role='none')
        res_ar_only = self.client.post(
            "/api/admin/users",
            headers=admin_hdrs,
            json={
                "username": "ar_only@nu.edu.eg",
                "password": "ArOnlyPass123!",
                "ar_role": "accountant",
                "payments_role": "none",
            },
        )
        self.assertEqual(res_ar_only.status_code, 200, res_ar_only.content)

        ar_login = self._login("ar_only@nu.edu.eg", "ArOnlyPass123!")
        self.assertEqual(ar_login.status_code, 200, ar_login.content)
        ar_body = ar_login.json()
        self.assertEqual(ar_body["user_role"], "accountant")
        self.assertEqual(ar_body["payments_role"], "none")
        ar_hdrs = {"Authorization": f"Bearer {ar_body['access_token']}"}

        # /api/auth/me exposes both roles; issuing SSO to Fawry is blocked (403)
        me_ar = self.client.get("/api/auth/me", headers=ar_hdrs)
        self.assertEqual(me_ar.status_code, 200)
        self.assertEqual(me_ar.json()["ar_role"], "accountant")
        self.assertEqual(me_ar.json()["payments_role"], "none")
        sso_block = self.client.post("/api/auth/sso/issue", headers=ar_hdrs)
        self.assertEqual(sso_block.status_code, 403, sso_block.content)

        # 3. Split-role user (payments_role='accountant', ar_role='viewer')
        res_split = self.client.post(
            "/api/admin/users",
            headers=admin_hdrs,
            json={
                "username": "split_user@nu.edu.eg",
                "password": "SplitPass123!",
                "ar_role": "viewer",
                "payments_role": "accountant",
            },
        )
        self.assertEqual(res_split.status_code, 200, res_split.content)
        split_login = self._login("split_user@nu.edu.eg", "SplitPass123!").json()
        self.assertEqual(split_login["user_role"], "viewer")
        self.assertEqual(split_login["payments_role"], "accountant")
        split_hdrs = {"Authorization": f"Bearer {split_login['access_token']}"}

        # Can issue SSO ticket to Fawry (200), but blocked from Finance A/R operator write (403)
        sso_ok = self.client.post("/api/auth/sso/issue", headers=split_hdrs)
        self.assertEqual(sso_ok.status_code, 200, sso_ok.content)
        op_write = self.client.post(
            "/api/registration/",
            headers=split_hdrs,
            json={"id": 2026999, "name": "Blocked Viewer", "college": "ENG"},
        )
        self.assertEqual(op_write.status_code, 403)

        # 4. Updating user's roles revokes active JWT immediately and enforces Primary Admin / last-admin protection
        split_rec = store.get_login_by_email("split_user@nu.edu.eg")
        upd_split = self.client.put(
            f"/api/admin/users/{split_rec.id}",
            headers=admin_hdrs,
            json={"ar_role": "none", "payments_role": "accountant", "is_active": True},
        )
        self.assertEqual(upd_split.status_code, 200, upd_split.content)
        self.assertEqual(self.client.get("/api/auth/me", headers=split_hdrs).status_code, 401)

        # Primary admin cannot be demoted on either app
        prim_rec = store.get_login_by_email("ammahmoud@nu.edu.eg")
        prim_res = self.client.put(
            f"/api/admin/users/{prim_rec.id}",
            headers=admin_hdrs,
            json={"ar_role": "admin", "payments_role": "viewer", "is_active": True},
        )
        self.assertIn(prim_res.status_code, (400, 403))

        # Both roles = 'none' while active is rejected
        both_none = self.client.put(
            f"/api/admin/users/{split_rec.id}",
            headers=admin_hdrs,
            json={"ar_role": "none", "payments_role": "none", "is_active": True},
        )
        self.assertEqual(both_none.status_code, 400)

    def test_25_email_password_reset_flow(self):
        from unittest.mock import patch

        prev_env = {k: os.environ.get(k) for k in ("RESEND_API_KEY", "SMTP_HOST", "RESET_EMAIL_FROM", "AR_APP_URL")}
        try:
            for k in prev_env:
                os.environ.pop(k, None)

            admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
            admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}
            create_res = self.client.post(
                "/api/admin/users",
                headers=admin_hdrs,
                json={
                    "username": "reset_tester@nu.edu.eg",
                    "password": "ResetTestPass123!",
                    "ar_role": "operator",
                    "payments_role": "viewer",
                },
            )
            self.assertEqual(create_res.status_code, 200, create_res.content)

            # 1. Returns 503 when no email provider is configured
            unconf = self.client.post("/api/auth/forgot-password", json={"email": "reset_tester@nu.edu.eg"})
            self.assertEqual(unconf.status_code, 503, unconf.content)

            # Sign in first so we can verify active JWT gets revoked after password reset
            old_tok = self._login("reset_tester@nu.edu.eg", "ResetTestPass123!").json()["access_token"]
            old_hdrs = {"Authorization": f"Bearer {old_tok}"}
            self.assertEqual(self.client.get("/api/auth/me", headers=old_hdrs).status_code, 200)

            os.environ["RESEND_API_KEY"] = "re_test_key_123"
            os.environ["AR_APP_URL"] = "https://finance-a-r.vercel.app"

            sent_calls = []

            class _FakeResp:
                def raise_for_status(self):
                    return None

            def _fake_post(url, headers=None, json=None, timeout=None):
                sent_calls.append({"url": url, "headers": headers, "json": json})
                return _FakeResp()

            with patch("api.auth.requests.post", side_effect=_fake_post):
                # 2. Unknown and deactivated emails return 200 without sending any email
                unk = self.client.post("/api/auth/forgot-password", json={"email": "does_not_exist@nu.edu.eg"})
                self.assertEqual(unk.status_code, 200)
                self.assertEqual(len(sent_calls), 0)

                deact_rec = get_auth_store().get_login_by_email("viewer_tester@nu.edu.eg")
                self.client.put(
                    f"/api/admin/users/{deact_rec.id}",
                    headers=admin_hdrs,
                    json={"ar_role": "viewer", "payments_role": "viewer", "is_active": False},
                )
                deact_req = self.client.post("/api/auth/forgot-password", json={"email": "viewer_tester@nu.edu.eg"})
                self.assertEqual(deact_req.status_code, 200)
                self.assertEqual(len(sent_calls), 0)

                # 3. Active user receives email with #reset=<64hex> URL
                ok_req = self.client.post("/api/auth/forgot-password", json={"email": "reset_tester@nu.edu.eg"})
                self.assertEqual(ok_req.status_code, 200, ok_req.content)
                self.assertEqual(len(sent_calls), 1)
                self.assertEqual(sent_calls[0]["json"]["to"], ["reset_tester@nu.edu.eg"])
                text_body = sent_calls[0]["json"]["text"]
                self.assertIn("https://finance-a-r.vercel.app/login#reset=", text_body)
                raw_token = text_body.split("#reset=")[1].splitlines()[0].strip()
                self.assertEqual(len(raw_token), 64)

            # 4. Short password rejected; valid token resets password, revokes old JWT, and allows login
            short_pw = self.client.post("/api/auth/reset-password", json={"token": raw_token, "new_password": "short"})
            self.assertEqual(short_pw.status_code, 400)

            reset_ok = self.client.post(
                "/api/auth/reset-password",
                json={"token": raw_token, "new_password": "NewResetPass123!"},
            )
            self.assertEqual(reset_ok.status_code, 200, reset_ok.content)

            # Old token revoked; old password rejected; new password accepted; replay rejected
            self.assertEqual(self.client.get("/api/auth/me", headers=old_hdrs).status_code, 401)
            self.assertEqual(self._login("reset_tester@nu.edu.eg", "ResetTestPass123!").status_code, 401)
            new_login = self._login("reset_tester@nu.edu.eg", "NewResetPass123!")
            self.assertEqual(new_login.status_code, 200)

            replay = self.client.post(
                "/api/auth/reset-password",
                json={"token": raw_token, "new_password": "AnotherPass123!"},
            )
            self.assertEqual(replay.status_code, 400)
        finally:
            for k, val in prev_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val


    def test_26_audit_logs_search_paging_and_facets(self):
        from models import write_audit
        db = SessionLocal()
        try:
            for i in range(7):
                write_audit(db, "audit_filter_a@nu.edu.eg", "AUDIT_FILTER_TEST", f"student_id=99887{i}", f"batch 50_{i}% done")
            write_audit(db, "audit_filter_b@nu.edu.eg", "AUDIT_FILTER_OTHER", "student_id=1", "unrelated")
            db.commit()
        finally:
            db.close()
        admin_tok = self._login("admin_tester@nu.edu.eg", "AdminPass123!").json()["access_token"]
        hdrs = {"Authorization": f"Bearer {admin_tok}"}

        facets = self.client.get("/api/admin/audit-logs/facets", headers=hdrs)
        self.assertEqual(facets.status_code, 200)
        self.assertIn("audit_filter_a@nu.edu.eg", facets.json()["users"])
        self.assertIn("AUDIT_FILTER_TEST", facets.json()["actions"])

        page = self.client.get(
            "/api/admin/audit-logs?" + urlencode({"action": "AUDIT_FILTER_TEST", "skip": 5, "limit": 5}),
            headers=hdrs,
        ).json()
        self.assertEqual(page["total"], 7)
        self.assertEqual(len(page["items"]), 2)

        found = self.client.get("/api/admin/audit-logs?" + urlencode({"search": "998873"}), headers=hdrs).json()
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["items"][0]["target"], "student_id=998873")

        # % and _ are matched literally, not as wildcards
        literal = self.client.get("/api/admin/audit-logs?" + urlencode({"search": "50_2%"}), headers=hdrs).json()
        self.assertEqual(literal["total"], 1)
        none = self.client.get("/api/admin/audit-logs?" + urlencode({"search": "5%_"}), headers=hdrs).json()
        self.assertEqual(none["total"], 0)

        # Own viewer account: earlier tests change the shared ones.
        store = get_auth_store()
        if not store.get_user_by_id_or_email("audit_viewer@nu.edu.eg"):
            store.create_user("audit_viewer@nu.edu.eg", hash_pw("AuditView123!"), "viewer", "test_seed")
        viewer_tok = self._login("audit_viewer@nu.edu.eg", "AuditView123!").json()["access_token"]
        self.assertEqual(
            self.client.get("/api/admin/audit-logs/facets", headers={"Authorization": f"Bearer {viewer_tok}"}).status_code,
            403,
        )

if __name__ == "__main__":
    unittest.main()
