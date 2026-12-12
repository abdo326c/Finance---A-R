import asyncio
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

# Ensure isolated temp SQLite DBs if this file runs first
if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_att_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_att_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_att_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = "test-secret-attachments-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from PIL import Image  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402

import main  # noqa: E402
import r2_storage  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from models import (  # noqa: E402
    AuditLog,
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


def _encode_multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = f"----TestBoundary{uuid.uuid4().hex}"
    buf = io.BytesIO()
    for name, val in fields.items():
        buf.write(f"--{boundary}\r\n".encode("utf-8"))
        buf.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        buf.write(str(val).encode("utf-8"))
        buf.write(b"\r\n")
    for field_name, (filename, payload, content_type) in files.items():
        buf.write(f"--{boundary}\r\n".encode("utf-8"))
        buf.write(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
        )
        buf.write(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        buf.write(payload)
        buf.write(b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode("utf-8"))
    return buf.getvalue(), f"multipart/form-data; boundary={boundary}"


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

    def post(self, path: str, data=None, files=None, headers=None):
        hdrs = dict(headers or {})
        if files is not None:
            body, ctype = _encode_multipart(data or {}, files)
            hdrs["Content-Type"] = ctype
        elif isinstance(data, dict):
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
            body = urlencode(data).encode("utf-8")
        else:
            body = b""
        return self.request("POST", path, headers=hdrs, body=body)

    def delete(self, path: str, headers=None):
        return self.request("DELETE", path, headers=headers)


class StudentAttachmentsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = _AsgiClient(main.app)
        cls._prev_pg_engine = get_engine("pg")
        cls._prev_ug_engine = get_engine("ug")

        pg_file = tempfile.NamedTemporaryFile(prefix="att_iso_pg_", suffix=".db", delete=False)
        cls._pg_tmp_path = pg_file.name
        pg_file.close()
        ug_file = tempfile.NamedTemporaryFile(prefix="att_iso_ug_", suffix=".db", delete=False)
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
        cls.editor_email = "att_editor@nu.edu.eg"
        cls.viewer_email = "att_viewer@nu.edu.eg"
        cls.password = "AttPass!2026"
        if not cls.auth_store.get_login_by_email(cls.editor_email):
            cls.auth_store.create_user(
                cls.editor_email,
                hash_pw(cls.password),
                "operator",
                "system",
                ar_role="operator",
                pg_role="operator",
                ug_role="operator",
                payments_role="operator",
            )
        if not cls.auth_store.get_login_by_email(cls.viewer_email):
            cls.auth_store.create_user(
                cls.viewer_email,
                hash_pw(cls.password),
                "viewer",
                "system",
                ar_role="viewer",
                pg_role="viewer",
                ug_role="viewer",
                payments_role="viewer",
            )

        cls.editor_token = cls._login(cls.editor_email)
        cls.viewer_token = cls._login(cls.viewer_email)

    @classmethod
    def tearDownClass(cls):
        if cls._prev_pg_engine is not None:
            register_workspace_engine("pg", cls._prev_pg_engine)
        if cls._prev_ug_engine is not None:
            register_workspace_engine("ug", cls._prev_ug_engine)
        cls._pg_eng.dispose()
        cls._ug_eng.dispose()
        for p in (cls._pg_tmp_path, cls._ug_tmp_path):
            try:
                os.unlink(p)
            except OSError:
                pass

    @classmethod
    def _login(cls, username: str) -> str:
        res = cls.client.post("/api/auth/token", data={"username": username, "password": cls.password})
        if res.status_code != 200:
            raise RuntimeError(f"Login failed for {username}: {res.status_code} {res.text}")
        return res.json()["access_token"]

    def setUp(self):
        self.store: dict[str, tuple[bytes, str]] = {}
        self.configured = True

        self._orig_is_configured = r2_storage.is_r2_configured
        self._orig_upload = r2_storage.upload_object
        self._orig_download = r2_storage.download_object
        self._orig_delete = r2_storage.delete_object

        def fake_configured() -> bool:
            return self.configured

        def fake_upload(key: str, data: bytes, content_type: str) -> None:
            if not self.configured:
                raise r2_storage.R2NotConfiguredError("not configured")
            self.store[key] = (data, content_type)

        def fake_download(key: str) -> tuple[bytes, str]:
            if not self.configured:
                raise r2_storage.R2NotConfiguredError("not configured")
            if key not in self.store:
                raise r2_storage.R2ObjectNotFoundError("missing")
            return self.store[key]

        def fake_delete(key: str) -> None:
            if not self.configured:
                raise r2_storage.R2NotConfiguredError("not configured")
            self.store.pop(key, None)

        r2_storage.is_r2_configured = fake_configured
        r2_storage.upload_object = fake_upload
        r2_storage.download_object = fake_download
        r2_storage.delete_object = fake_delete

    def tearDown(self):
        r2_storage.is_r2_configured = self._orig_is_configured
        r2_storage.upload_object = self._orig_upload
        r2_storage.download_object = self._orig_download
        r2_storage.delete_object = self._orig_delete

    def _headers(self, token: str, ws: str = "pg") -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "X-AR-Workspace": ws}

    def test_status_reports_configured_and_unconfigured(self):
        self.configured = False
        r1 = self.client.get("/api/attachments/status", headers=self._headers(self.viewer_token))
        self.assertEqual(r1.status_code, 200)
        self.assertFalse(r1.json()["configured"])

        self.configured = True
        r2 = self.client.get("/api/attachments/status", headers=self._headers(self.viewer_token))
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["configured"])
        self.assertEqual(r2.json()["max_size_mb"], 10)

    def test_pdf_upload_list_download_audit_and_delete(self):
        sid = 18270063
        pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
        up = self.client.post(
            f"/api/attachments/student/{sid}",
            headers=self._headers(self.editor_token),
            data={"category": "Invoice", "reference_no": "INV-003064", "notes": "Fall 2026 tuition"},
            files={"file": ("tuition_invoice.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(up.status_code, 201, up.text)
        created = up.json()
        att_id = created["id"]
        self.assertEqual(created["student_id"], sid)
        self.assertEqual(created["category"], "Invoice")
        self.assertEqual(created["reference_no"], "INV-003064")
        self.assertEqual(created["original_filename"], "tuition_invoice.pdf")
        self.assertEqual(created["content_type"], "application/pdf")
        self.assertEqual(created["size_bytes"], len(pdf_bytes))
        self.assertEqual(len(self.store), 1)

        # Viewer can list and download
        lst = self.client.get(f"/api/attachments/student/{sid}", headers=self._headers(self.viewer_token))
        self.assertEqual(lst.status_code, 200)
        self.assertEqual(len(lst.json()["items"]), 1)
        self.assertEqual(lst.json()["total_bytes"], len(pdf_bytes))

        inline_res = self.client.get(f"/api/attachments/{att_id}/file", headers=self._headers(self.viewer_token))
        self.assertEqual(inline_res.status_code, 200)
        self.assertEqual(inline_res.content, pdf_bytes)
        self.assertEqual(inline_res.headers.get("x-content-type-options"), "nosniff")
        self.assertIn("inline;", inline_res.headers.get("content-disposition", ""))

        dl_res = self.client.get(f"/api/attachments/{att_id}/file?download=true", headers=self._headers(self.viewer_token))
        self.assertEqual(dl_res.status_code, 200)
        self.assertIn("attachment;", dl_res.headers.get("content-disposition", ""))

        # Viewer cannot delete
        v_del = self.client.delete(f"/api/attachments/{att_id}", headers=self._headers(self.viewer_token))
        self.assertEqual(v_del.status_code, 403)

        # Editor can delete; R2 object and DB row are removed, audit logs created
        e_del = self.client.delete(f"/api/attachments/{att_id}", headers=self._headers(self.editor_token))
        self.assertEqual(e_del.status_code, 200)
        self.assertEqual(len(self.store), 0)

        lst_after = self.client.get(f"/api/attachments/student/{sid}", headers=self._headers(self.viewer_token))
        self.assertEqual(len(lst_after.json()["items"]), 0)

        with open_workspace_session("pg") as db:
            actions = [a.action for a in db.query(AuditLog).all()]
            self.assertIn("UPLOAD_ATTACHMENT", actions)
            self.assertIn("DELETE_ATTACHMENT", actions)

    def test_large_png_image_is_compressed(self):
        # Build a 2000x1200 uncompressed PNG (~7.2 MB, within the 10 MB limit) so optimization shrinks it significantly
        raw_pixels = os.urandom(2000 * 1200 * 3)
        img = Image.frombytes("RGB", (2000, 1200), raw_pixels)
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=0)
        png_bytes = buf.getvalue()

        up = self.client.post(
            "/api/attachments/student/261002969",
            headers=self._headers(self.editor_token),
            data={"category": "Payment Receipt", "reference_no": "PAY-012605"},
            files={"file": ("bank_slip.png", png_bytes, "image/png")},
        )
        self.assertEqual(up.status_code, 201, up.text)
        item = up.json()
        self.assertLess(item["size_bytes"], len(png_bytes))
        self.assertIn(item["content_type"], ("image/webp", "image/jpeg"))

        # Verify stored bytes decode as a valid image
        stored_bytes, _ = next(iter(self.store.values()))
        with Image.open(io.BytesIO(stored_bytes)) as out_img:
            self.assertLessEqual(max(out_img.size), 1800)

    def test_security_validations_and_viewer_block(self):
        sid = 251001111
        pdf_bytes = b"%PDF-1.4\n%%EOF\n"

        # Viewer cannot upload
        v_up = self.client.post(
            f"/api/attachments/student/{sid}",
            headers=self._headers(self.viewer_token),
            data={"category": "Other"},
            files={"file": ("note.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(v_up.status_code, 403)

        # Invalid extension rejected
        bad_ext = self.client.post(
            f"/api/attachments/student/{sid}",
            headers=self._headers(self.editor_token),
            data={"category": "Other"},
            files={"file": ("script.html", b"<html>alert(1)</html>", "text/html")},
        )
        self.assertEqual(bad_ext.status_code, 400)

        # Spoofed magic bytes (.pdf extension with HTML payload) rejected
        spoof = self.client.post(
            f"/api/attachments/student/{sid}",
            headers=self._headers(self.editor_token),
            data={"category": "Other"},
            files={"file": ("fake.pdf", b"<html>not a pdf</html>", "application/pdf")},
        )
        self.assertEqual(spoof.status_code, 400)

        # Oversized file (> 10 MB) rejected with 413
        oversized = b"%PDF-1.4\n" + (b"0" * (10 * 1024 * 1024 + 32))
        too_big = self.client.post(
            f"/api/attachments/student/{sid}",
            headers=self._headers(self.editor_token),
            data={"category": "Invoice"},
            files={"file": ("huge.pdf", oversized, "application/pdf")},
        )
        self.assertEqual(too_big.status_code, 413)


if __name__ == "__main__":
    unittest.main()
