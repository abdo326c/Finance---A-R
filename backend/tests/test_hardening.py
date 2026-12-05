"""Tests for money rounding, client-IP resolution and the expiring config cache."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TEMP_DB = tempfile.NamedTemporaryFile(prefix="fin_ar_hardening_", suffix=".db", delete=False)
_TEMP_DB.close()
os.environ.setdefault("JWT_SECRET", "test-secret-key-for-hardening-tests-only")
os.environ.setdefault("TURSO_DATABASE_URL", "")
os.environ.setdefault("DB_URL", f"sqlite:///{_TEMP_DB.name}")

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import Column, Integer, MetaData, Table, create_engine, func, select  # noqa: E402

import config  # noqa: E402
from models import Money, round_money  # noqa: E402
from security import get_client_ip  # noqa: E402


class RoundMoneyTests(unittest.TestCase):
    def test_half_up_uses_decimal_not_binary_float(self):
        # Built-in round(2.675, 2) gives 2.67 because of binary representation.
        self.assertEqual(round_money(2.675), 2.68)
        self.assertEqual(round_money(1.005), 1.01)

    def test_sub_cent_drift_removed(self):
        self.assertEqual(round_money(0.1 + 0.2), 0.3)
        self.assertEqual(round_money(sum([0.1] * 10)), 1.0)

    def test_negatives_round_away_from_zero(self):
        self.assertEqual(round_money(-2.675), -2.68)
        self.assertEqual(round_money(-0.001), 0.0)

    def test_passthrough_values(self):
        self.assertIsNone(round_money(None))
        nan = float("nan")
        self.assertTrue(round_money(nan) != round_money(nan))  # NaN stays NaN
        self.assertEqual(round_money(float("inf")), float("inf"))
        self.assertEqual(round_money("12.345"), 12.35)


class MoneyColumnTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.meta = MetaData()
        self.table = Table(
            "ledger", self.meta,
            Column("id", Integer, primary_key=True),
            Column("amount", Money),
        )
        self.meta.create_all(self.engine)

    def test_values_are_stored_rounded(self):
        with self.engine.begin() as conn:
            conn.execute(self.table.insert(), [{"amount": 10.005}, {"amount": 0.1 + 0.2}])
            raw = conn.exec_driver_sql("SELECT amount FROM ledger ORDER BY id").scalars().all()
        self.assertEqual(raw, [10.01, 0.3])

    def test_sum_is_returned_rounded(self):
        with self.engine.begin() as conn:
            conn.execute(self.table.insert(), [{"amount": 0.1}] * 10 + [{"amount": 0.2}] * 3)
            total = conn.execute(select(func.sum(self.table.c.amount))).scalar()
        self.assertEqual(total, 1.6)

    def test_python_value_stays_float(self):
        with self.engine.begin() as conn:
            conn.execute(self.table.insert(), [{"amount": 5}])
            value = conn.execute(select(self.table.c.amount)).scalar()
        self.assertIsInstance(value, float)


def _request(xff=None, peer="10.0.0.9"):
    headers = {} if xff is None else {"x-forwarded-for": xff}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer))


class ClientIpTests(unittest.TestCase):
    def test_forged_leftmost_entry_is_ignored(self):
        with patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}):
            self.assertEqual(get_client_ip(_request("6.6.6.6, 203.0.113.7")), "203.0.113.7")

    def test_single_entry(self):
        with patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}):
            self.assertEqual(get_client_ip(_request("203.0.113.7")), "203.0.113.7")

    def test_two_proxies(self):
        with patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "2"}):
            self.assertEqual(
                get_client_ip(_request("6.6.6.6, 203.0.113.7, 35.191.0.1")), "203.0.113.7"
            )

    def test_no_header_uses_socket_peer(self):
        with patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}):
            self.assertEqual(get_client_ip(_request(None)), "10.0.0.9")

    def test_zero_proxies_ignores_header(self):
        with patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "0"}):
            self.assertEqual(get_client_ip(_request("6.6.6.6")), "10.0.0.9")

    def test_x_real_ip_is_not_trusted(self):
        req = _request(None)
        req.headers["x-real-ip"] = "6.6.6.6"
        self.assertEqual(get_client_ip(req), "10.0.0.9")


class TtlCacheTests(unittest.TestCase):
    def test_expires_and_clears(self):
        calls = []
        clock = [100.0]

        @config._ttl_cache(60)
        def loader():
            calls.append(1)
            return len(calls)

        with patch("config.time.monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(loader(), 1)
            clock[0] += 30
            self.assertEqual(loader(), 1)       # still cached
            clock[0] += 31
            self.assertEqual(loader(), 2)       # expired after 60s
            loader.cache_clear()
            self.assertEqual(loader(), 3)       # explicit clear still works


class CurrencyHelperTests(unittest.TestCase):
    def test_normalize_currency(self):
        from helpers import normalize_currency
        self.assertEqual(normalize_currency(" usd "), "USD")
        self.assertEqual(normalize_currency("L.E"), "EGP")
        self.assertEqual(normalize_currency(""), "EGP")
        self.assertEqual(normalize_currency(None), "EGP")
        self.assertIsNone(normalize_currency(float("nan"), default=None))
        with self.assertRaises(ValueError):
            normalize_currency("EUR")

    def test_tuition_currency_for_nationality(self):
        from helpers import tuition_currency_for_nationality
        self.assertEqual(tuition_currency_for_nationality("Egyptian"), "EGP")
        self.assertEqual(tuition_currency_for_nationality(None), "EGP")
        self.assertEqual(tuition_currency_for_nationality("Saudi"), "USD")

    def test_assign_rules(self):
        import helpers
        txs = [
            SimpleNamespace(student_id=1, transaction_type="Bulk Invoices (Tuition)", currency=None),
            SimpleNamespace(student_id=1, transaction_type="Discount", currency=None),
            SimpleNamespace(student_id=1, transaction_type="Bulk Other Fees", currency=None),
            SimpleNamespace(student_id=1, transaction_type="Bulk Payments", currency="USD"),
        ]
        with patch.object(helpers, "get_tuition_currency_map", return_value={1: "USD"}):
            helpers.assign_transaction_currencies(None, txs)
        self.assertEqual([t.currency for t in txs], ["USD", "USD", "EGP", "USD"])


if __name__ == "__main__":
    unittest.main()
