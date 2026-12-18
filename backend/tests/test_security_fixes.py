"""Security review fixes: per-app user management, module-scoped student sync and
student writes, module-scoped search, LIKE escaping, production defaults, the shared
handoff key and bridge-token claims."""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
TESTS_DIR = str(Path(__file__).resolve().parent)
for d in (BACKEND_DIR, TESTS_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

# Shares the temporary databases and the ASGI client of the cross-app tests.
from test_cross_app_integration import _AsgiClient  # noqa: E402

from fastapi import HTTPException  # noqa: E402

import config  # noqa: E402
import fawry_bridge  # noqa: E402
import main  # noqa: E402
from api import student_sync  # noqa: E402
from api.auth import check_bridge_claims, derive_sso_secret, get_sso_secret, hash_pw, SECRET_KEY  # noqa: E402
from auth_store import get_auth_store  # noqa: E402
from helpers import escape_like  # noqa: E402
from models import Student, init_db, open_workspace_session  # noqa: E402

UG_ONLY_STUDENT = 9_930_001
UG_DB_ONLY_STUDENT = 9_930_002
PASSWORD = "SecFixPass123!"


def _ensure_user(email, pg="none", ug="none", pay="none"):
    store = get_auth_store()
    if not store.get_user_by_id_or_email(email):
        legacy = "admin" if "admin" in (pg, ug, pay) else "viewer"
        store.create_user(email, hash_pw(PASSWORD), legacy, actor_email="test",
                          pg_role=pg, ug_role=ug, payments_role=pay)
    return store.get_user_by_id_or_email(email)


class SecurityFixesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        store = get_auth_store()
        store.init_schema()
        fawry_bridge.init_local_fawry_tables_for_tests()
        cls.client = _AsgiClient(main.app)
        _ensure_user("secfix_full@nu.edu.eg", pg="admin", ug="admin", pay="admin")
        _ensure_user("secfix_ugadmin@nu.edu.eg", ug="admin")
        _ensure_user("secfix_pgviewer@nu.edu.eg", pg="viewer")
        _ensure_user("secfix_pgeditor@nu.edu.eg", pg="accountant")
        _ensure_user("secfix_payuser@nu.edu.eg", pay="operator")
        cls.full = cls._login("secfix_full@nu.edu.eg", "pg")
        cls.ugadmin = cls._login("secfix_ugadmin@nu.edu.eg", "ug")
        cls.pgviewer = cls._login("secfix_pgviewer@nu.edu.eg", "pg")
        cls.pgeditor = cls._login("secfix_pgeditor@nu.edu.eg", "pg")

        # A student who exists only in the UG module (and in the shared master).
        with open_workspace_session("ug") as ug:
            if not ug.get(Student, UG_ONLY_STUDENT):
                ug.add(Student(id=UG_ONLY_STUDENT, name="Zelda Ugonlyname", level="UG", college="BBA"))
                ug.commit()
        get_auth_store()._backend.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college, program, source) VALUES (?, ?, ?, ?, 'test')",
            [str(UG_ONLY_STUDENT), "Zelda Ugonlyname", "BBA", "Business"],
        )

    @classmethod
    def _login(cls, email, ws):
        st, raw = cls.client.request("POST", "/api/auth/token", data={"username": email, "password": PASSWORD})
        assert st == 200, raw
        return {"Authorization": f"Bearer {json.loads(raw)['access_token']}", "X-AR-Workspace": ws}

    def _put_user(self, hdr, email, **body):
        rec = get_auth_store().get_user_by_id_or_email(email)
        return self.client.request("PUT", f"/api/admin/users/{rec.id}", headers=hdr, json_body={"is_active": True, **body})

    # 1. User management --------------------------------------------------------------
    def test_01_module_admin_cannot_raise_their_own_or_others_roles_elsewhere(self):
        st, raw = self._put_user(self.ugadmin, "secfix_ugadmin@nu.edu.eg",
                                 pg_role="admin", ug_role="admin", payments_role="admin")
        self.assertEqual(st, 403, raw)
        self.assertIn(b"PG A/R", raw)
        rec = get_auth_store().get_user_by_id_or_email("secfix_ugadmin@nu.edu.eg")
        self.assertIn(str(rec.pg_role or "none"), ("none", "None"))

        st, raw = self.client.request("POST", "/api/admin/users", headers=self.ugadmin, json_body={
            "username": "secfix_new1@nu.edu.eg", "password": PASSWORD, "pg_role": "none", "ug_role": "viewer",
            "payments_role": "viewer"})
        self.assertEqual(st, 403, raw)
        st, raw = self.client.request("POST", "/api/admin/users", headers=self.ugadmin, json_body={
            "username": "secfix_new2@nu.edu.eg", "password": PASSWORD, "pg_role": "none", "ug_role": "viewer",
            "payments_role": "none"})
        self.assertEqual(st, 200, raw)

    def test_02_module_admin_cannot_reset_passwords_or_deactivate_users_of_other_apps(self):
        st, raw = self._put_user(self.ugadmin, "secfix_payuser@nu.edu.eg",
                                 pg_role="none", ug_role="none", payments_role="operator", password="Takeover123!")
        self.assertEqual(st, 403, raw)
        _ensure_user("secfix_pgviewer_b@nu.edu.eg", pg="viewer")
        st, raw = self._put_user(self.ugadmin, "secfix_pgviewer_b@nu.edu.eg", pg_role="viewer", ug_role="none",
                                 payments_role="none", is_active=False)
        self.assertEqual(st, 403, raw)
        # A user only in the caller's own module is theirs to manage.
        _ensure_user("secfix_ugviewer@nu.edu.eg", ug="viewer")
        st, raw = self._put_user(self.ugadmin, "secfix_ugviewer@nu.edu.eg", pg_role="none", ug_role="accountant",
                                 payments_role="none", password="NewPass12345!")
        self.assertEqual(st, 200, raw)
        # The full admin may do all of it.
        st, raw = self._put_user(self.full, "secfix_pgviewer_b@nu.edu.eg", pg_role="viewer", ug_role="viewer",
                                 payments_role="none", password="AnotherPass123!")
        self.assertEqual(st, 200, raw)

    # 2. Student data sync ------------------------------------------------------------
    def test_03_student_sync_only_reaches_modules_the_caller_administers(self):
        seen = []
        with patch.object(student_sync.sync, "build_audit", side_effect=lambda ws: seen.append(ws) or []):
            st, raw = self.client.request("GET", "/api/admin/student-sync/check?workspace=pg", headers=self.ugadmin)
            self.assertEqual(st, 403, raw)
            st, raw = self.client.request("POST", "/api/admin/student-sync/apply", headers=self.ugadmin,
                                          json_body={"workspace": "pg", "confirm": True})
            self.assertEqual(st, 403, raw)
            self.assertEqual(seen, [])
            st, raw = self.client.request("GET", "/api/admin/student-sync/check?workspace=all", headers=self.ugadmin)
            self.assertEqual(st, 200, raw)
            self.assertEqual(seen, ["ug"])
            st, _ = self.client.request("GET", "/api/admin/student-sync/check?workspace=all", headers=self.pgviewer)
            self.assertEqual(st, 403)

    # 3. Writes to students of the other module ---------------------------------------
    def test_04_profile_edit_refuses_a_student_of_the_other_module(self):
        body = {"name": "Changed From PG", "college": "BBA", "email": "evil@example.com"}
        st, raw = self.client.request("PUT", f"/api/explorer/profile/{UG_ONLY_STUDENT}", headers=self.pgeditor, json_body=body)
        self.assertEqual(st, 403, raw)
        rows = get_auth_store()._backend.query("SELECT full_name FROM student_master WHERE student_id = ?", [str(UG_ONLY_STUDENT)])
        self.assertEqual(rows[0]["full_name"], "Zelda Ugonlyname")
        with open_workspace_session("pg") as pg:
            self.assertIsNone(pg.get(Student, UG_ONLY_STUDENT))

    # 4 + 10. Search -------------------------------------------------------------------
    def test_05_search_does_not_read_the_other_module_without_a_role_there(self):
        # A student kept only in the UG database (not in the shared master).
        with open_workspace_session("ug") as ug:
            if not ug.get(Student, UG_DB_ONLY_STUDENT):
                ug.add(Student(id=UG_DB_ONLY_STUDENT, name="Yusuf Ugdbonlyname", level="UG", college="BBA"))
                ug.commit()
        st, raw = self.client.request("GET", "/api/lookups/students/search?q=Ugdbonlyname", headers=self.full)
        self.assertEqual(st, 200, raw)
        self.assertIn(UG_DB_ONLY_STUDENT, [r["id"] for r in json.loads(raw)])
        st, raw = self.client.request("GET", "/api/lookups/students/search?q=Ugdbonlyname", headers=self.pgviewer)
        self.assertEqual(st, 200, raw)
        self.assertNotIn(UG_DB_ONLY_STUDENT, [r["id"] for r in json.loads(raw)])

    def test_06_search_wildcards_are_literal(self):
        self.assertEqual(escape_like("50%_a\\b"), "50\\%\\_a\\\\b")
        for q in ("%25", "_"):
            st, raw = self.client.request("GET", f"/api/lookups/students/search?q={q}", headers=self.full)
            self.assertEqual(st, 200, raw)
            self.assertEqual(json.loads(raw), [], q)
        self.assertEqual(fawry_bridge.search_students("%"), [])

    # 5. Production defaults ------------------------------------------------------------
    def test_07_production_defaults(self):
        with patch.dict(os.environ, {"ENV": "", "K_SERVICE": "", "ENABLE_DOCS": "", "DISABLE_DOCS": ""}):
            self.assertFalse(config.is_production())
            self.assertIn("http://localhost:5173", config.default_allowed_origins())
            self.assertTrue(config.docs_enabled())
        with patch.dict(os.environ, {"ENV": "", "K_SERVICE": "finance-ar-api", "ENABLE_DOCS": "", "DISABLE_DOCS": ""}):
            self.assertTrue(config.is_production())
            self.assertEqual(config.default_allowed_origins(), ["https://finance-a-r.vercel.app"])
            self.assertFalse(config.docs_enabled())
        with patch.dict(os.environ, {"ENV": "production", "K_SERVICE": "", "ENABLE_DOCS": "1", "DISABLE_DOCS": ""}):
            self.assertTrue(config.docs_enabled())

    # 6. Shared handoff key ---------------------------------------------------------------
    def test_08_handoff_key_is_derived_and_matches_student_payments(self):
        self.assertEqual(derive_sso_secret("test-secret"),
                         "3c236ec745d4afaabfe9af4300c5cfc917a2886eca62c7b96c039815283ea60d")
        with patch.dict(os.environ, {"SSO_HANDOFF_SECRET": ""}):
            self.assertEqual(get_sso_secret(), derive_sso_secret(SECRET_KEY))
            self.assertNotEqual(get_sso_secret(), SECRET_KEY)
        with patch.dict(os.environ, {"SSO_HANDOFF_SECRET": "explicit-handoff-secret"}):
            self.assertEqual(get_sso_secret(), "explicit-handoff-secret")

    # 7. Bridge token claims --------------------------------------------------------------
    def test_09_bridge_token_claims(self):
        now = time.time()
        ok = {"from": "fawry", "iat": now, "exp": now + 60, "sub": "x"}
        check_bridge_claims(ok, now)
        check_bridge_claims({**ok, "aud": "ar-api"}, now)
        bad = [
            {**ok, "from": "elsewhere"},
            {k: v for k, v in ok.items() if k != "from"},
            {**ok, "exp": now + 3600},
            {**ok, "iat": now + 600, "exp": now + 660},
            {**ok, "aud": "some-other-api"},
            {k: v for k, v in ok.items() if k != "iat"},
        ]
        for payload in bad:
            with self.assertRaises(HTTPException, msg=str(payload)):
                check_bridge_claims(payload, now)

        import jwt
        login = get_auth_store().get_login_for_session("secfix_full@nu.edu.eg")

        def bridge(**extra):
            claims = {"purpose": "fawry-bridge-status", "sub": str(login.id), "email": login.email,
                      "tv": int(login.token_version or 0), "from": "fawry", "iat": int(now), "exp": int(now) + 60}
            claims.update(extra)
            claims = {k: v for k, v in claims.items() if v is not None}
            return {"X-Fawry-Bridge-Token": jwt.encode(claims, get_sso_secret(), algorithm="HS256")}

        st, raw = self.client.request("GET", "/api/payments-status/summary", headers=bridge(aud="ar-api"))
        self.assertEqual(st, 200, raw)
        for hdr in (bridge(sub=None), bridge(exp=int(now) + 3600), bridge(**{"from": None})):
            st, _ = self.client.request("GET", "/api/payments-status/summary", headers=hdr)
            self.assertEqual(st, 401)
        # A bridge token signed with the session key (the old shared fallback) is refused.
        claims = {"purpose": "fawry-bridge-status", "sub": str(login.id), "email": login.email,
                  "tv": int(login.token_version or 0), "from": "fawry", "iat": int(now), "exp": int(now) + 60}
        with patch.dict(os.environ, {"SSO_HANDOFF_SECRET": ""}):
            hdr = {"X-Fawry-Bridge-Token": jwt.encode(claims, SECRET_KEY, algorithm="HS256")}
            st, _ = self.client.request("GET", "/api/payments-status/summary", headers=hdr)
            self.assertEqual(st, 401)


if __name__ == "__main__":
    unittest.main()
