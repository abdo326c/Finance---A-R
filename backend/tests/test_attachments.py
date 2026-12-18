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
from pypdf import PdfReader  # noqa: E402
from reportlab.lib.utils import ImageReader  # noqa: E402
from reportlab.pdfgen import canvas as rl_canvas  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402

import main  # noqa: E402
import r2_storage  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from models import (  # noqa: E402
    AuditLog,
    PolicyDocument,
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
        cls.admin_email = "att_admin@nu.edu.eg"
        cls.editor_email = "att_editor@nu.edu.eg"
        cls.viewer_email = "att_viewer@nu.edu.eg"
        cls.password = "AttPass!2026"
        if not cls.auth_store.get_login_by_email(cls.admin_email):
            cls.auth_store.create_user(
                cls.admin_email,
                hash_pw(cls.password),
                "admin",
                "system",
                ar_role="admin",
                pg_role="admin",
                ug_role="admin",
                payments_role="admin",
            )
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

        cls.admin_token = cls._login(cls.admin_email)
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

    def _build_uncompressed_sample_pdf(self) -> bytes:
        """Create an uncompressed PDF with vector text and a large embedded raster image."""
        raw_pixels = os.urandom(1800 * 1200 * 3)
        img = Image.frombytes("RGB", (1800, 1200), raw_pixels)
        pdf_buf = io.BytesIO()
        c = rl_canvas.Canvas(pdf_buf, pageCompression=0)
        c.setFont("Helvetica-Bold", 14)
        c.drawString(48, 760, "Official Tuition Policy 2026/2027")
        for i in range(40):
            c.drawString(48, 720 - i * 12, f"Clause {i + 1}: Standard tuition and scholarship rules apply.")
        c.drawImage(ImageReader(img), 48, 80, width=300, height=200)
        c.showPage()
        c.save()
        return pdf_buf.getvalue()

    def test_pdf_compression_reduces_uncompressed_pdf_losslessly(self):
        pdf_bytes = self._build_uncompressed_sample_pdf()
        up = self.client.post(
            "/api/attachments/student/18270064",
            headers=self._headers(self.editor_token),
            data={"category": "Invoice", "reference_no": "INV-009999"},
            files={"file": ("scanned_invoice.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(up.status_code, 201, up.text)
        body = up.json()
        self.assertEqual(body["original_size_bytes"], len(pdf_bytes))
        self.assertLess(body["size_bytes"], len(pdf_bytes))

        stored_bytes, stored_ct = next(iter(self.store.values()))
        self.assertEqual(stored_ct, "application/pdf")
        self.assertTrue(stored_bytes.startswith(b"%PDF-"))
        reader = PdfReader(io.BytesIO(stored_bytes))
        self.assertEqual(len(reader.pages), 1)
        extracted = reader.pages[0].extract_text() or ""
        self.assertIn("Official Tuition Policy 2026/2027", extracted)

    def test_policy_document_r2_upload_download_delete_and_legacy_fallback(self):
        pdf_bytes = self._build_uncompressed_sample_pdf()
        up = self.client.post(
            "/api/policies/upload",
            headers=self._headers(self.admin_token),
            data={"title": "Tuition Policy 2026/2027", "academic_year": "2026/2027"},
            files={"file": ("tuition_policy.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(up.status_code, 200, up.text)
        up_json = up.json()
        doc_id = up_json["id"]
        self.assertEqual(up_json["original_size_bytes"], len(pdf_bytes))
        self.assertLess(up_json["size_bytes"], len(pdf_bytes))
        self.assertEqual(len(self.store), 1)

        # DB row must store empty file_data (0 bytes in Turso) and point to R2 storage_key
        with open_workspace_session("pg") as db:
            row = db.get(PolicyDocument, doc_id)
            self.assertIsNotNone(row)
            self.assertEqual(row.file_data, b"")
            self.assertTrue(row.storage_key.startswith("pg/policies/2026_2027/"))
            self.assertEqual(row.content_type, "application/pdf")
            self.assertEqual(row.size_bytes, up_json["size_bytes"])

        # List policies includes metadata without loading bytes
        lst = self.client.get("/api/policies?academic_year=2026/2027", headers=self._headers(self.viewer_token))
        self.assertEqual(lst.status_code, 200)
        docs = lst.json()
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["storage_backend"], "r2")
        self.assertEqual(docs[0]["size_bytes"], up_json["size_bytes"])

        # Download serves compressed PDF from R2 with nosniff header
        dl = self.client.get(f"/api/policies/{doc_id}/download", headers=self._headers(self.viewer_token))
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.headers.get("x-content-type-options"), "nosniff")
        self.assertIn("attachment;", dl.headers.get("content-disposition", ""))
        self.assertTrue(dl.content.startswith(b"%PDF-"))
        self.assertEqual(len(dl.content), up_json["size_bytes"])

        dl_inline = self.client.get(f"/api/policies/{doc_id}/download?inline=true", headers=self._headers(self.viewer_token))
        self.assertEqual(dl_inline.status_code, 200)
        self.assertIn("inline;", dl_inline.headers.get("content-disposition", ""))

        # Delete removes both R2 object and DB row
        rm = self.client.delete(f"/api/policies/{doc_id}", headers=self._headers(self.admin_token))
        self.assertEqual(rm.status_code, 200)
        self.assertEqual(len(self.store), 0)
        with open_workspace_session("pg") as db:
            self.assertIsNone(db.get(PolicyDocument, doc_id))

        # Legacy DB-stored PolicyDocument (storage_key=None) still downloads cleanly
        legacy_pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
        with open_workspace_session("pg") as db:
            legacy = PolicyDocument(
                title="Legacy 2023 Policy",
                academic_year="2023/2024",
                file_name="legacy_policy.pdf",
                file_data=legacy_pdf,
                storage_key=None,
                uploaded_by="admin",
            )
            db.add(legacy)
            db.commit()
            legacy_id = legacy.id

        legacy_dl = self.client.get(f"/api/policies/{legacy_id}/download", headers=self._headers(self.viewer_token))
        self.assertEqual(legacy_dl.status_code, 200)
        self.assertEqual(legacy_dl.content, legacy_pdf)

    def test_upload_defaults_to_profile_document_when_category_omitted(self):
        pdf_bytes = b"%PDF-1.4\n%%EOF\n"
        up = self.client.post(
            "/api/attachments/student/18270065",
            headers=self._headers(self.editor_token),
            data={"notes": "Medical excuse letter"},
            files={"file": ("medical_excuse.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(up.status_code, 201, up.text)
        body = up.json()
        self.assertEqual(body["category"], "Profile Document")
        self.assertEqual(body["notes"], "Medical excuse letter")
        self.assertIsNone(body["reference_no"])

    def test_endpoint_normalization_strips_bucket_suffix(self):
        prev = {
            k: os.environ.get(k)
            for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME", "R2_ENDPOINT_URL")
        }
        try:
            os.environ["R2_ACCOUNT_ID"] = ""
            os.environ["R2_ACCESS_KEY_ID"] = "ak"
            os.environ["R2_SECRET_ACCESS_KEY"] = "sk"
            os.environ["R2_BUCKET_NAME"] = "finance-ar-attachments"
            os.environ["R2_ENDPOINT_URL"] = "https://abc123.r2.cloudflarestorage.com/finance-ar-attachments/"
            endpoint, _, _, bucket = r2_storage._read_r2_config()
            self.assertEqual(endpoint, "https://abc123.r2.cloudflarestorage.com")
            self.assertEqual(bucket, "finance-ar-attachments")

            os.environ["R2_ENDPOINT_URL"] = "Https://abc123.r2.cloudflarestorage.com/finance-ar-attachments/"
            endpoint_cap, _, _, _ = r2_storage._read_r2_config()
            self.assertEqual(endpoint_cap, "https://abc123.r2.cloudflarestorage.com")

            os.environ["R2_ENDPOINT_URL"] = "abc123.r2.cloudflarestorage.com"
            endpoint_no_scheme, _, _, _ = r2_storage._read_r2_config()
            self.assertEqual(endpoint_no_scheme, "https://abc123.r2.cloudflarestorage.com")
        finally:
            for k, v in prev.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_r2_storage_error_returns_502_json_instead_of_500(self):
        def failing_upload(_key: str, _data: bytes, _ct: str) -> None:
            raise r2_storage.R2StorageError("R2 upload failed (AccessDenied): Access Denied")

        r2_storage.upload_object = failing_upload
        pdf_bytes = b"%PDF-1.4\n%%EOF\n"

        pol = self.client.post(
            "/api/policies/upload",
            headers=self._headers(self.admin_token),
            data={"title": "Policy", "academic_year": "2026/2027"},
            files={"file": ("policy.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(pol.status_code, 502)
        self.assertIn("could not be read or saved in storage", pol.json()["detail"])
        self.assertNotIn("AccessDenied", pol.json()["detail"])

        att = self.client.post(
            "/api/attachments/student/18270066",
            headers=self._headers(self.editor_token),
            data={"notes": "Doc"},
            files={"file": ("doc.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(att.status_code, 502)
        self.assertIn("could not be read or saved in storage", att.json()["detail"])
        self.assertNotIn("AccessDenied", att.json()["detail"])

    def test_safe_large_binary_works_without_dbapi_binary(self):
        from types import SimpleNamespace
        from sqlalchemy.dialects import sqlite

        col_type = PolicyDocument.__table__.c.file_data.type
        self.assertEqual(col_type.compile(dialect=sqlite.dialect()), "BLOB")
        proc = col_type.bind_processor(SimpleNamespace(dbapi=SimpleNamespace()))
        self.assertIsNotNone(proc)
        self.assertEqual(proc(b""), b"")
        self.assertEqual(proc(b"%PDF-"), b"%PDF-")
        self.assertIsNone(proc(None))

        rproc = col_type.result_processor(sqlite.dialect(), None)
        self.assertIsNotNone(rproc)
        self.assertEqual(rproc(b""), b"")
        self.assertEqual(rproc(""), b"")
        self.assertEqual(rproc(memoryview(b"%PDF-")), b"%PDF-")
        self.assertIsNone(rproc(None))


if __name__ == "__main__":
    unittest.main()
