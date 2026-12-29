import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_shared_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_shared_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_shared_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = "test-secret-shared-master-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import fawry_bridge  # noqa: E402
import main  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from helpers import infer_student_level, program_level_tag  # noqa: E402
from models import SessionLocal, Student, init_db, workspace_context  # noqa: E402

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
IDENTITY_KEYS = (
    "name", "arabic_name", "college", "program", "email",
    "personal_email", "mobile", "national_id", "guardian_name", "guardian_mobile",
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
        path, _, query = path.partition("?")
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method.upper(), "scheme": "http", "path": path,
            "raw_path": path.encode("latin1"), "query_string": query.encode("latin1"),
            "headers": [(k.encode("latin1"), v.encode("latin1")) for k, v in hdrs.items()],
            "client": ("127.0.0.1", 54321), "server": ("testserver", 80),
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


class SharedStudentMasterTests(unittest.TestCase):
    """Student identity lives in Student Payments' student_master; A/R keeps only its
    own billing details and must read and write identity there."""

    @classmethod
    def setUpClass(cls):
        init_db()
        store = get_auth_store()
        store.init_schema()
        fawry_bridge.init_local_fawry_tables_for_tests()
        cls.client = _AsgiClient(main.app)
        if not store.get_user_by_id_or_email("shared_admin@nu.edu.eg"):
            store.create_user("shared_admin@nu.edu.eg", hash_pw("AdminPass123!"), "admin", actor_email="test")
        st, raw = cls.client.request(
            "POST", "/api/auth/token",
            data={"username": "shared_admin@nu.edu.eg", "password": "AdminPass123!"},
        )
        assert st == 200, raw
        cls.hdr = {"Authorization": f"Bearer {json.loads(raw)['access_token']}", "X-AR-Workspace": "pg"}

    def _cleanup(self):
        get_auth_store()._backend.execute_write("DELETE FROM student_master WHERE student_id LIKE '987%'")
        fawry_bridge.invalidate_student_cache()
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.query(Student).filter(Student.id >= 987000, Student.id < 988000).delete()
                db.commit()
            finally:
                db.close()

    def setUp(self):
        self._cleanup()

    def tearDown(self):
        self._cleanup()

    def _master(self, sid):
        rows = get_auth_store()._backend.query("SELECT * FROM student_master WHERE student_id = ?", [str(sid)])
        return rows[0] if rows else None

    def _put_master(self, sid, **cols):
        cols = {"full_name": f"Student {sid}", **cols}
        names = ", ".join(["student_id", *cols])
        marks = ", ".join("?" for _ in range(len(cols) + 1))
        get_auth_store()._backend.execute_write(
            f"INSERT OR REPLACE INTO student_master ({names}) VALUES ({marks})", [str(sid), *cols.values()]
        )

    def _set_master(self, sid, **cols):
        sets = ", ".join(f"{c} = ?" for c in cols)
        get_auth_store()._backend.execute_write(
            f"UPDATE student_master SET {sets} WHERE student_id = ?", [*cols.values(), str(sid)]
        )

    def _profile(self, sid):
        st, raw = self.client.request("GET", f"/api/explorer/profile/{sid}", headers=self.hdr)
        self.assertEqual(st, 200, raw)
        return json.loads(raw)["student"]

    def _edit(self, sid, opened=None, **changes):
        """Save the A/R edit form. `opened` is the profile the form was opened with."""
        prof = opened or self._profile(sid)
        body = {k: prof.get(k) or "" for k in IDENTITY_KEYS}
        body.update({
            "level": prof.get("level") or "", "nationality": "", "admit_year": None,
            "price_per_hr": 0, "use_custom_rate": False, "is_sponsored": False,
            "sponsor_name": "", "sibling_id": "", "general_notes": "",
            "original": {k: prof.get(k) for k in IDENTITY_KEYS},
        })
        body.update(changes)
        st, raw = self.client.request("PUT", f"/api/explorer/profile/{sid}", headers=self.hdr, json_body=body)
        self.assertEqual(st, 200, raw)

    def test_01_level_tag_helpers(self):
        self.assertEqual(program_level_tag("(PG) Master of Business"), "PG")
        self.assertIsNone(program_level_tag("(PG)"))  # bare tag left by an empty program
        self.assertEqual(infer_student_level("UG", "(PG) Master of Business"), "PG")
        self.assertEqual(infer_student_level("UG", "(PG)"), "UG")
        self.assertEqual(infer_student_level("UG", "Executive MBA"), "PG")  # a known program decides
        self.assertEqual(infer_student_level("UG", "Robotics"), "UG")

    def test_02_payments_edit_shows_in_ar_at_once(self):
        sid = 987001
        self._put_master(sid, full_name="Old Name", college="ENG", program="(UG) Engineering")
        self.assertEqual(self._profile(sid)["name"], "Old Name")
        # Student Payments edits the shared row directly; A/R must not serve a cached copy.
        self._set_master(sid, full_name="New Name", program="(PG) Master of Engineering")
        prof = self._profile(sid)
        self.assertEqual(prof["name"], "New Name")
        self.assertEqual(prof["level"], "PG")

    def test_03_ar_edit_writes_only_changed_fields_with_iso_time(self):
        sid = 987002
        self._put_master(sid, full_name="Hala Test", college="BBA-Integrated Marketing Communication20",
                         program="(PG) Business Studies", mobile="0100", email="old@nu.edu.eg")
        self._edit(sid, email="new@nu.edu.eg")
        row = self._master(sid)
        self.assertEqual(row["email"], "new@nu.edu.eg")
        # Unchanged college keeps its full Student Payments text (A/R shows a short code).
        self.assertEqual(row["college"], "BBA-Integrated Marketing Communication20")
        self.assertEqual(row["mobile"], "0100")
        self.assertRegex(row["updated_at"], ISO_RE)

    def test_04_stale_ar_form_does_not_undo_a_newer_payments_edit(self):
        sid = 987003
        self._put_master(sid, full_name="Stale Test", program="(PG) Business Studies", mobile="0111")
        opened = self._profile(sid)
        self._set_master(sid, mobile="0199")  # Student Payments, after the A/R form opened
        self._edit(sid, opened=opened, email="x@nu.edu.eg")
        row = self._master(sid)
        self.assertEqual(row["mobile"], "0199")
        self.assertEqual(row["email"], "x@nu.edu.eg")

    def test_05_clearing_a_field_in_ar_clears_it_in_payments(self):
        sid = 987004
        self._put_master(sid, full_name="Clear Test", program="(PG) Business Studies", guardian_name="Parent")
        self._edit(sid, guardian_name="")
        self.assertIsNone(self._master(sid)["guardian_name"])

    def test_06_level_is_saved_beside_a_clean_program(self):
        sid = 987005
        self._put_master(sid, full_name="Level Test", program="(PG) Business Administration")
        self._edit(sid, level="UG")
        # Business Administration is on the clean list as UG.
        self.assertEqual((self._master(sid)["program"], self._master(sid)["level"]), ("Business Administration", "UG"))
        self.assertEqual(self._profile(sid)["level"], "UG")

        self._edit(sid, program="Executive MBA", level="UG", college="BBA", national_id="29901010000000")
        row = self._master(sid)
        self.assertEqual((row["program"], row["level"]), ("Executive MBA", "PG"))  # the program decides
        self.assertEqual(row["college"], "Business Administration")
        self.assertEqual(row["national_id"], "29901010000000")

        # A program that is not on the list takes the level chosen in the form.
        self._edit(sid, program="Robotics", level="UG")
        self.assertEqual((self._master(sid)["program"], self._master(sid)["level"]), ("Robotics", "UG"))
        self._edit(sid, level="PG")
        self.assertEqual((self._master(sid)["program"], self._master(sid)["level"]), ("Robotics", "PG"))
        self.assertEqual(self._profile(sid)["level"], "PG")

    def test_06b_old_names_open_clean_and_opening_is_not_a_change(self):
        sid = 987007
        old = "(PG) Graduate / Master / Exec Master of Business Administration"
        self._put_master(sid, full_name="Old Name", college="Business Administration", program=old)
        prof = self._profile(sid)
        self.assertEqual((prof["program"], prof["level"], prof["college"]), ("Executive MBA", "PG", "BBA"))
        self._edit(sid, email="a@nu.edu.eg")
        self.assertEqual(self._master(sid)["program"], old)

    def test_06c_every_write_path_saves_clean_names(self):
        old = "Undergraduate / Bachelor of Science / Artificial_Intelligence-27"
        clean = ("Artificial Intelligence", "UG", "Information Technology and Computer Science")
        rows = [{"student_id": s, "full_name": "New", "program": old, "college": "Artificial_Intelligence-25"}
                for s in (987020, 987021)]
        self.assertEqual(fawry_bridge.insert_student_master_strict_many(rows[:1]), {987020})
        self.assertEqual(fawry_bridge.bulk_upsert_student_master_missing(rows[1:]), 1)
        self.assertTrue(fawry_bridge.insert_student_master_strict(987022, "New", program=old, college="IT_CS"))
        self.assertFalse(fawry_bridge.insert_student_master_strict(987022, "Again"))
        fawry_bridge.upsert_student_master(987023, "New", program=old, college="IT_CS")
        self._put_master(987024, full_name="Kept", mobile="0100")
        fawry_bridge.bulk_update_student_master([{"student_id": 987024, "program": old, "college": "IT_CS"}])
        for sid in range(987020, 987025):
            row = self._master(sid)
            self.assertEqual((row["program"], row["level"], row["college"]), clean, sid)
        self.assertEqual((self._master(987024)["full_name"], self._master(987024)["mobile"]), ("Kept", "0100"))

    def test_06d_a_lost_level_column_is_added_back(self):
        sid = 987030
        self._put_master(sid, program="Computer Science", level="UG")
        self.assertTrue(fawry_bridge._has_level_column())
        get_auth_store()._backend.execute_write("ALTER TABLE student_master DROP COLUMN level")
        fawry_bridge.invalidate_student_cache()
        found = fawry_bridge.get_students_by_ids([sid])
        self.assertEqual(found[sid].program, "Computer Science")
        self.assertIn("level", self._master(sid))
        self.assertTrue(fawry_bridge._OPTIONAL_COLS_SUPPORTED)

    def test_07_a_bare_tag_does_not_override_the_ar_level(self):
        sid = 987006
        self._put_master(sid, full_name="Bare Tag", program="(PG)")
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.add(Student(id=sid, level="UG"))
                db.commit()
            finally:
                db.close()
        self.assertEqual(self._profile(sid)["level"], "UG")

    def test_08_timestamps_use_the_payments_app_format(self):
        self.assertRegex(fawry_bridge._utc_now_str(), ISO_RE)

    def test_09_sync_audit_lists_then_applies_only_safe_changes(self):
        import audit_student_master_sync as audit

        self._put_master(987010, full_name="Tagged", program="(PG) Master of Business", mobile=None)
        self._put_master(987011, full_name="Bare", program="(PG)")
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.add(Student(id=987010, level="UG", mobile="0123", name="Old Copy"))
                db.add(Student(id=987011, level="UG"))
                db.add(Student(id=987012, level="UG", name="Only In AR"))
                db.commit()
            finally:
                db.close()

        rows = [r for r in audit.build_audit("pg") if 987010 <= r["student_id"] <= 987012]
        kinds = {(r["student_id"], r["kind"], r["field"]) for r in rows}
        self.assertIn((987010, "level_mismatch", "level"), kinds)
        self.assertIn((987010, "fill_master", "mobile"), kinds)
        self.assertIn((987010, "stale_copy", "name"), kinds)
        self.assertIn((987011, "bare_tag", "program"), kinds)
        self.assertIn((987012, "missing_master", ""), kinds)
        # The dry run changed nothing.
        self.assertIsNone(self._master(987010)["mobile"])
        self.assertIsNone(self._master(987012))

        audit.apply_changes("pg", rows, "test")
        self._check_applied()

    def _check_applied(self):
        self.assertEqual(self._master(987010)["mobile"], "0123")
        self.assertEqual(self._master(987010)["full_name"], "Tagged")  # master wins
        self.assertEqual(self._master(987011)["program"], "(PG)")  # bare tag: review only
        self.assertEqual(self._master(987012)["full_name"], "Only In AR")
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                st = db.get(Student, 987010)
                self.assertEqual(st.level, "PG")
                self.assertIsNone(st.name)
                self.assertIsNone(st.mobile)
                self.assertEqual(db.get(Student, 987011).level, "UG")
            finally:
                db.close()


    # The same check and fix, from the admin page in either app (no .env needed).

    def _seed(self):
        self._put_master(987010, full_name="Tagged", program="(PG) Master of Business", mobile=None)
        self._put_master(987011, full_name="Bare", program="(PG)")
        with workspace_context("pg", explicit=True):
            db = SessionLocal()
            try:
                db.add(Student(id=987010, level="UG", mobile="0123", name="Old Copy"))
                db.add(Student(id=987011, level="UG"))
                db.add(Student(id=987012, level="UG", name="Only In AR"))
                db.commit()
            finally:
                db.close()

    def _bridge(self, email, purpose):
        import jwt
        from api.auth import ALGORITHM, get_sso_secret
        login = get_auth_store().get_login_for_session(email)
        import time
        now = int(time.time())
        tok = jwt.encode({"purpose": purpose, "sub": str(login.id), "email": email,
                          "tv": int(login.token_version or 0), "from": "fawry",
                          "iat": now, "exp": now + 60}, get_sso_secret(), algorithm=ALGORITHM)
        return {"X-Fawry-Bridge-Token": tok}

    def _ours(self, rows):
        return [r for r in rows if 987000 <= r["student_id"] < 988000]

    def test_10_check_then_apply_from_the_admin_page(self):
        self._seed()
        st, raw = self.client.request("GET", "/api/admin/student-sync/check?workspace=pg", headers=self.hdr)
        self.assertEqual(st, 200, raw)
        kinds = {r["kind"] for r in self._ours(json.loads(raw)["rows"])}
        self.assertTrue({"level_mismatch", "fill_master", "stale_copy", "bare_tag", "missing_master"} <= kinds)
        self.assertIsNone(self._master(987012))  # checking changed nothing

        st, raw = self.client.request("GET", "/api/admin/student-sync/review.xlsx?workspace=pg", headers=self.hdr)
        self.assertEqual(st, 200)
        self.assertTrue(raw.startswith(b"PK"))

        st, raw = self.client.request("POST", "/api/admin/student-sync/apply", headers=self.hdr,
                                      json_body={"workspace": "pg"})
        self.assertEqual(st, 400, raw)  # must be confirmed
        st, raw = self.client.request("POST", "/api/admin/student-sync/apply", headers=self.hdr,
                                      json_body={"workspace": "pg", "confirm": True})
        self.assertEqual(st, 200, raw)
        self._check_applied()
        st, raw = self.client.request("GET", "/api/admin/student-sync/check?workspace=pg", headers=self.hdr)
        left = {(r["student_id"], r["kind"]) for r in self._ours(json.loads(raw)["rows"])}
        self.assertEqual(left, {(987011, "bare_tag")})

    def test_11_payments_admin_reaches_it_with_a_bridge_token(self):
        hdr = self._bridge("shared_admin@nu.edu.eg", "fawry-bridge-student-sync")
        st, raw = self.client.request("GET", "/api/admin/student-sync/check?workspace=pg", headers=hdr)
        self.assertEqual(st, 200, raw)
        # A Student 360 token can't be reused for this.
        hdr = self._bridge("shared_admin@nu.edu.eg", "fawry-bridge-360")
        st, _ = self.client.request("GET", "/api/admin/student-sync/check?workspace=pg", headers=hdr)
        self.assertEqual(st, 401)

    def test_12_non_admins_are_refused(self):
        store = get_auth_store()
        if not store.get_user_by_id_or_email("shared_viewer@nu.edu.eg"):
            store.create_user("shared_viewer@nu.edu.eg", hash_pw("ViewerPass123!"), "viewer", actor_email="test")
        hdr = self._bridge("shared_viewer@nu.edu.eg", "fawry-bridge-student-sync")
        st, _ = self.client.request("GET", "/api/admin/student-sync/check", headers=hdr)
        self.assertEqual(st, 403)
        st, _ = self.client.request("POST", "/api/admin/student-sync/apply", headers=hdr,
                                    json_body={"workspace": "all", "confirm": True})
        self.assertEqual(st, 403)
        st, _ = self.client.request("GET", "/api/admin/student-sync/check")
        self.assertEqual(st, 401)


if __name__ == "__main__":
    unittest.main()
