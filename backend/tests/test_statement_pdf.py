import datetime
import os
import re
import sys
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

if not os.environ.get("JWT_SECRET"):
    os.environ["JWT_SECRET"] = "test-secret-statement-pdf-only"

from statement_pdf import create_landscape_pdf  # noqa: E402


class StatementPdfTests(unittest.TestCase):
    def _sample_rows(self):
        return [
            (
                SimpleNamespace(
                    entry_date=datetime.date(2026, 8, 30),
                    reference_no="FEE-012400",
                    transaction_type="Other Fees",
                    description="Invoice - Application & Exam <Fee>",
                    term="Summer",
                    academic_year=2026,
                    debit=1500.0,
                    credit=0.0,
                    currency="EGP",
                    hours_change=0.0,
                ),
                None,
            ),
            (
                SimpleNamespace(
                    entry_date=datetime.date(2026, 8, 30),
                    reference_no="PAY-012401",
                    transaction_type="Payment Receipt",
                    description="Payment Other Fees",
                    term="Summer",
                    academic_year=2026,
                    debit=0.0,
                    credit=1500.0,
                    currency="EGP",
                    hours_change=0.0,
                ),
                None,
            ),
            (
                SimpleNamespace(
                    entry_date=datetime.date(2026, 9, 16),
                    reference_no="PAY-012553",
                    transaction_type="Payment Receipt",
                    description="Tuition | Bank: Banque Misr | Ref: FJB123 | Cash Deposit",
                    term="Fall",
                    academic_year=2026,
                    debit=0.0,
                    credit=1000.0,
                    currency="USD",
                    hours_change=0.0,
                ),
                None,
            ),
            (
                SimpleNamespace(
                    entry_date=datetime.date(2026, 12, 5),
                    reference_no="INV-003480",
                    transaction_type="Bulk Invoices (Tuition)",
                    description="Tuition Invoice (6 CH @ 200.00 USD | 2026/2027)",
                    term="Fall",
                    academic_year=2026,
                    debit=1200.0,
                    credit=0.0,
                    currency="USD",
                    hours_change=6.0,
                ),
                None,
            ),
        ]

    def test_multi_currency_and_metadata_renders_valid_pdf(self):
        rows = self._sample_rows()
        totals = [
            {"currency": "EGP", "total_debit": 1500.0, "total_credit": 1500.0, "net_balance": 0.0},
            {"currency": "USD", "total_debit": 1200.0, "total_credit": 1000.0, "net_balance": 200.0},
        ]
        pdf = create_landscape_pdf(
            261002969,
            "Ian Muriithi & Test",
            "MOT",
            rows,
            totals,
            student_level="PG",
            student_meta={
                "program": "MOT",
                "nationality": "Kenyan",
                "email": "ian@nu.edu.eg",
                "is_sponsored": True,
                "sponsor_name": "NU Grant",
            },
            workspace="pg",
            is_held=False,
        )
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(len(pdf), 5000)

        # Ensure no university name, image logo XObject, or Billed Credit Hours appear in streams
        self.assertNotIn(b"/Subtype /Image", pdf)
        chunks = []
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf, flags=re.S):
            try:
                chunks.append(zlib.decompress(m.group(1)))
            except zlib.error:
                chunks.append(m.group(1))
        lowered = b"\n".join(chunks).lower()
        self.assertNotIn(b"nile university", lowered)
        self.assertNotIn(b"billed credit hours", lowered)

    def test_settled_ug_hold_renders_valid_pdf(self):
        rows = self._sample_rows()[:2]
        totals = [{"currency": "EGP", "total_debit": 1500.0, "total_credit": 1500.0, "net_balance": 0.0}]
        pdf = create_landscape_pdf(
            251001111,
            "Settled UG Student",
            "ENG",
            rows,
            totals,
            student_level="UG",
            workspace="ug",
            is_held=True,
            date_range=("2026-01-01", "2026-12-31"),
        )
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(len(pdf), 4000)


if __name__ == "__main__":
    unittest.main()
