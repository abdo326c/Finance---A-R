"""Tests for Finance A/R Turso row-read & write-amplification optimizations."""
import datetime
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

if "models" not in sys.modules:
    _PG_DB = tempfile.NamedTemporaryFile(prefix="fin_perf_pg_", suffix=".db", delete=False)
    _PG_DB.close()
    _UG_DB = tempfile.NamedTemporaryFile(prefix="fin_perf_ug_", suffix=".db", delete=False)
    _UG_DB.close()
    _AUTH_DB = tempfile.NamedTemporaryFile(prefix="fin_perf_auth_", suffix=".db", delete=False)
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
    os.environ["JWT_SECRET"] = os.environ.get("JWT_SECRET") or "ci-only-test-secret"

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

import fawry_bridge
from api.dashboard import get_dashboard_data
from models import (
    Base,
    DisputeLog,
    FinancialStatusHistory,
    RetryingSession,
    ScholarshipType,
    Student,
    StudentStatus,
    SystemConfig,
    Transaction,
    get_static_lookups,
    run_migrations,
    workspace_context,
)
from read_cache import cache_stats, get_or_compute, invalidate_workspace_cache


class TestArPerfAndQuota(unittest.TestCase):
    def setUp(self):
        invalidate_workspace_cache()
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.engine = create_engine(f"sqlite:///{self.tmp.name}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, class_=RetryingSession)

    def tearDown(self):
        invalidate_workspace_cache()
        self.engine.dispose()
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_read_cache_single_flight_deepcopy_and_commit_invalidation(self):
        calls = 0

        def compute():
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return {"count": calls, "nested": [1, 2]}

        results = []
        threads = [
            threading.Thread(target=lambda: results.append(get_or_compute("pg", "k1", 60.0, compute)))
            for _ in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 5)
        results[0]["nested"].append(999)
        self.assertEqual(get_or_compute("pg", "k1", 60.0, compute)["nested"], [1, 2])
        self.assertEqual(cache_stats()["entries"], 1)

        # Any successful RetryingSession.commit() clears read_cache automatically
        with self.Session() as db:
            db.add(SystemConfig(key="CACHE_BUST_TEST", value="1"))
            db.commit()
        self.assertEqual(cache_stats()["entries"], 0)

    def test_migration_10_drops_redundant_indexes_and_keeps_composite_indexes(self):
        # Create the legacy redundant indexes explicitly to simulate a pre-M10 DB
        legacy_redundant = [
            ("ix_transactions_student_id", "transactions (student_id)"),
            ("ix_tx_student", "transactions (student_id)"),
            ("ix_tx_term_yr", "transactions (term, academic_year)"),
            ("ix_ss_student", "student_scholarships (student_id)"),
            ("ix_student_scholarships_student_id", "student_scholarships (student_id)"),
            ("ix_stat_student", "student_statuses (student_id)"),
            ("ix_financial_status_history_student_id", "financial_status_history (student_id)"),
            ("ix_sponsor_transactions_sponsor_id", "sponsor_transactions (sponsor_id)"),
        ]
        with self.engine.begin() as conn:
            for idx_name, target in legacy_redundant:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {target}"))

        run_migrations(self.engine)

        with self.engine.connect() as conn:
            remaining = {
                r[0]
                for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='index'")).fetchall()
            }
            versions = {
                int(r[0])
                for r in conn.execute(text("SELECT version FROM schema_version")).fetchall()
            }

        self.assertIn(10, versions)

        for idx_name, _ in legacy_redundant:
            self.assertNotIn(idx_name, remaining, f"Expected redundant index {idx_name} to be dropped")
        # Kept composite indexes required by queries and existing tests
        self.assertIn("ix_stat_student_id", remaining)
        self.assertIn("ix_tx_term_yr_type", remaining)
        self.assertIn("ix_tx_student_term_yr", remaining)
        self.assertIn("ix_ss_student_term_yr", remaining)
        self.assertIn("ix_fin_hist_student_created", remaining)
        self.assertIn("ix_sponsor_tx_sponsor_term", remaining)

    def test_single_pass_dashboard_matches_totals_and_never_calls_full_student_directory(self):
        with self.Session() as db:
            db.add(SystemConfig(key="USD_TO_EGP", value="50.0"))
            sch = ScholarshipType(name="Merit")
            db.add(sch)
            db.flush()
            db.add_all([
                Student(id=101, name="Alice PG", college="ENG", level="PG"),
                Student(id=102, name="Bob USD", college="BUS", level="PG"),
                Student(id=999, name="Test Account", college="ENG", level="PG"),
            ])
            db.add_all([
                StudentStatus(student_id=101, term="Fall", academic_year=2026, status="Active"),
                StudentStatus(student_id=102, term="Fall", academic_year=2026, status="Active"),
                StudentStatus(student_id=999, term="Fall", academic_year=2026, status="Test"),
            ])
            db.add(FinancialStatusHistory(student_id=101, term="Fall", academic_year=2026, status="Financial Hold", comment="overdue"))
            db.add(DisputeLog(student_id=102, notes="checking receipt", is_disputed=True))
            db.add_all([
                Transaction(reference_no="R1", student_id=101, transaction_type="Invoice", debit=10000, credit=0, currency="EGP", entry_date=datetime.date(2026, 9, 10), term="Fall", academic_year=2026),
                Transaction(reference_no="R2", student_id=101, scholarship_type_id=sch.id, transaction_type="Discount", debit=0, credit=2000, currency="EGP", entry_date=datetime.date(2026, 9, 11), term="Fall", academic_year=2026),
                Transaction(reference_no="R3", student_id=101, transaction_type="Payment Receipt", debit=0, credit=3000, currency="EGP", entry_date=datetime.date(2026, 9, 12), term="Fall", academic_year=2026),
                Transaction(reference_no="R4", student_id=102, transaction_type="Invoice", debit=100, credit=0, currency="USD", entry_date=datetime.date(2026, 9, 15), term="Fall", academic_year=2026),
                Transaction(reference_no="R5", student_id=999, transaction_type="Invoice", debit=99999, credit=0, currency="EGP", entry_date=datetime.date(2026, 9, 16), term="Fall", academic_year=2026),
            ])
            db.commit()

        def _forbid_full_dir(*_a, **_kw):
            raise AssertionError("dashboard must use get_students_by_ids, not get_student_directory")

        with workspace_context("pg"), self.Session() as db:
            with (
                patch.object(fawry_bridge, "get_student_directory", side_effect=_forbid_full_dir),
                patch.object(fawry_bridge, "get_students_by_ids", return_value={}) as by_ids_mock,
            ):
                data = get_dashboard_data(term="All Terms", year="All Years", college="All Colleges", level="All Levels", current_user=None, db=db)

        by_ids_mock.assert_called_once()
        # 101: 10000 - 2000 - 3000 = 5000 EGP; 102: 100 USD * 50 = 5000 EGP; 999 excluded as Test
        self.assertEqual(data["metrics"]["total_students"], 2)
        self.assertEqual(data["metrics"]["active_count"], 2)
        self.assertEqual(data["metrics"]["gross_billed"], 15000.0)
        self.assertEqual(data["metrics"]["total_discounts"], 2000.0)
        self.assertEqual(data["metrics"]["total_payments"], 3000.0)
        self.assertEqual(data["metrics"]["net_balance"], 10000.0)
        self.assertEqual(data["controls"]["holds_count"], 1)
        self.assertEqual(data["controls"]["holds_balance"], 5000.0)
        self.assertEqual(data["controls"]["disputes_count"], 1)
        self.assertEqual(data["controls"]["disputes_balance"], 5000.0)
        self.assertEqual(data["scholarship_breakdown"][0]["name"], "Merit")
        self.assertEqual(data["scholarship_breakdown"][0]["amount_egp"], 2000.0)
        self.assertEqual(data["monthly_cashflow"][-1]["month"], "2026-09")
        self.assertEqual(data["monthly_cashflow"][-1]["payment_count"], 1)

    def test_fawry_student_master_count_uses_o1_stats_table(self):
        class FakeBackend:
            def __init__(self, fail_stats=False):
                self.queries = []
                self.fail_stats = fail_stats

            def query(self, sql, args=None):
                self.queries.append(sql)
                if "student_master_stats" in sql:
                    if self.fail_stats:
                        raise Exception("no such table: student_master_stats")
                    return [{"cnt": 22337}]
                return [{"cnt": 22337}]

        class FakeStore:
            def __init__(self, backend):
                self._backend = backend

        fawry_bridge.invalidate_student_cache()
        fast = FakeBackend(fail_stats=False)
        with patch.object(fawry_bridge, "get_auth_store", return_value=FakeStore(fast)):
            self.assertEqual(fawry_bridge.get_student_master_count(), 22337)
        self.assertEqual(len(fast.queries), 1)
        self.assertIn("student_master_stats", fast.queries[0])

        fallback = FakeBackend(fail_stats=True)
        with patch.object(fawry_bridge, "get_auth_store", return_value=FakeStore(fallback)):
            self.assertEqual(fawry_bridge.get_student_master_count(), 22337)
        self.assertEqual(len(fallback.queries), 2)
        self.assertIn("FROM student_master", fallback.queries[1])


if __name__ == "__main__":
    unittest.main()
