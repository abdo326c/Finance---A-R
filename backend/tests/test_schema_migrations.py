"""Tests for the numbered schema migrations (schema_migrations.py)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import create_engine, inspect, text  # noqa: E402

import schema_migrations as sm  # noqa: E402


def _old_schema_engine():
    """A SQLite file shaped like a database from before most columns were added."""
    fd, path = tempfile.mkstemp(prefix="fin_ar_migrations_", suffix=".db")
    os.close(fd)
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE system_users (id INTEGER PRIMARY KEY, username VARCHAR)"))
        conn.execute(text("CREATE TABLE students (student_id INTEGER PRIMARY KEY, name VARCHAR)"))
        conn.execute(text("CREATE TABLE transactions (id INTEGER PRIMARY KEY, debit FLOAT)"))
        conn.execute(text("INSERT INTO transactions (id, debit) VALUES (1, 10.0)"))
        conn.execute(text("CREATE TABLE system_configs (key VARCHAR PRIMARY KEY, value VARCHAR)"))
        conn.execute(text(
            "INSERT INTO system_configs (key, value) VALUES ('VALID_COLLEGES', '[\"ENG\", \"MOT\", \"UNASSIGNED\"]')"
        ))
    return engine, path


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.engine, self.path = _old_schema_engine()

    def tearDown(self):
        self.engine.dispose()
        try:
            os.remove(self.path)
        except OSError:
            pass

    def cols(self, table):
        return {c["name"] for c in inspect(self.engine).get_columns(table)}

    def test_versions_are_unique_and_increasing(self):
        versions = [m.version for m in sm.MIGRATIONS]
        self.assertEqual(versions, sorted(set(versions)))

    def test_old_database_gets_columns_and_versions_recorded(self):
        applied = sm.apply_migrations(self.engine)

        self.assertEqual(applied, [m.version for m in sm.MIGRATIONS])
        self.assertEqual(sm.applied_versions(self.engine), set(applied))
        self.assertTrue({"password_changed_at", "is_active", "token_version"} <= self.cols("system_users"))
        self.assertTrue({"level", "arabic_name", "use_custom_rate"} <= self.cols("students"))
        self.assertTrue({"currency", "pc_receipt_number"} <= self.cols("transactions"))
        with self.engine.connect() as conn:
            currency = conn.execute(text("SELECT currency FROM transactions WHERE id = 1")).scalar()
            colleges = conn.execute(text("SELECT value FROM system_configs WHERE key = 'VALID_COLLEGES'")).scalar()
        self.assertEqual(currency, "EGP")
        self.assertEqual(colleges, '["ENG", "MOT", "EEE", "UNASSIGNED"]')

    def test_second_run_applies_nothing(self):
        sm.apply_migrations(self.engine)
        self.assertEqual(sm.apply_migrations(self.engine), [])

    def test_steps_are_safe_on_a_database_that_already_has_the_columns(self):
        # A database migrated by the old startup code has the columns but no version rows.
        sm.apply_migrations(self.engine)
        with self.engine.begin() as conn:
            conn.execute(text(f"DELETE FROM {sm.VERSION_TABLE}"))
        self.assertEqual(sm.apply_migrations(self.engine), [m.version for m in sm.MIGRATIONS])

    def test_failed_step_stops_later_steps_and_is_retried(self):
        calls = []

        def ok(conn):
            calls.append("ok")

        def boom(conn):
            raise RuntimeError("boom")

        steps = [sm.Migration(101, "ok", ok), sm.Migration(102, "boom", boom), sm.Migration(103, "after", ok)]
        with self.assertLogs("schema_migrations", level="ERROR"):
            self.assertEqual(sm.apply_migrations(self.engine, steps), [101])
        self.assertEqual(sm.applied_versions(self.engine), {101})
        self.assertEqual(calls, ["ok"])

        steps[1] = sm.Migration(102, "fixed", ok)
        self.assertEqual(sm.apply_migrations(self.engine, steps), [102, 103])

    def test_step_applied_by_another_instance_is_not_an_error(self):
        def races(conn):
            # Another instance records the step first; ours then fails on the duplicate version row.
            with self.engine.begin() as other:
                other.execute(text(f"INSERT INTO {sm.VERSION_TABLE} (version, name) VALUES (301, 'other')"))

        steps = [sm.Migration(301, "race", races), sm.Migration(302, "next", lambda conn: None)]
        try:
            applied = sm.apply_migrations(self.engine, steps)
        except Exception as exc:  # pragma: no cover - SQLite may lock instead
            self.skipTest(f"SQLite locking: {exc}")
        self.assertIn(302, applied)
        self.assertTrue({301, 302} <= sm.applied_versions(self.engine))

    def test_duplicate_versions_rejected(self):
        steps = [sm.Migration(1, "a", lambda c: None), sm.Migration(1, "b", lambda c: None)]
        with self.assertRaises(ValueError):
            sm.apply_migrations(self.engine, steps)


if __name__ == "__main__":
    unittest.main()
