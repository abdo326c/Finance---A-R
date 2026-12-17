import base64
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


def _decode_page_streams(pdf: bytes) -> list[str]:
    pages: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", pdf, flags=re.S):
        raw = m.group(1).strip()
        for decoder in (
            lambda b: zlib.decompress(base64.a85decode(b, adobe=True)),
            zlib.decompress,
            lambda b: b,
        ):
            try:
                text = decoder(raw).decode("latin1", "ignore")
                pages.append(text.replace(r"\(", "(").replace(r"\)", ")"))
                break
            except Exception:
                continue
    return pages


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
        pages = _decode_page_streams(pdf)
        self.assertGreaterEqual(len(pages), 1)
        joined = "\n".join(pages)
        lowered = joined.lower()
        self.assertNotIn("nile university", lowered)
        self.assertNotIn("billed credit hours", lowered)
        self.assertIn("Student Statement of Account", joined)
        self.assertNotIn("Official Student Statement", joined)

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

    def test_eight_transaction_statement_starts_ledger_on_page_one(self):
        rows = [
            (SimpleNamespace(entry_date=datetime.date(2025, 10, 1), reference_no="INV-005828", transaction_type="Invoice", description="Tuition Fall 2025 - 9 cr. hrs", term="Fall", academic_year=2025, debit=27000.0, credit=0.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2025, 10, 1), reference_no="SCH-005829", transaction_type="Scholarship", description="Scholarship Social Assistance 30% - Fall 2025", term="Fall", academic_year=2025, debit=0.0, credit=8100.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2026, 4, 17), reference_no="PAY-005830", transaction_type="Payment Receipt", description="Payment Tuition - Tuition (Fall 25 tuition PG) - History", term="Fall", academic_year=2025, debit=0.0, credit=18900.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2026, 12, 5), reference_no="INV-003064", transaction_type="Invoice", description="Tuition Invoice (1 CH @ 3,000.00 EGP | 2026/2027)", term="Fall", academic_year=2026, debit=3000.0, credit=0.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2026, 12, 5), reference_no="SCH-003065", transaction_type="Scholarship", description="Individual/Merit (30.0%)", term="Fall", academic_year=2026, debit=0.0, credit=900.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2026, 12, 10), reference_no="FEE-012604", transaction_type="Other Fees", description="Clearance", term="Fall", academic_year=2026, debit=1000.0, credit=0.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2026, 12, 10), reference_no="PAY-012605", transaction_type="Payment Receipt", description="Other Fees | Bank: NUADIB64 | Ref: 9723459567 | Clearance", term="Fall", academic_year=2026, debit=0.0, credit=1000.0, currency="EGP"), None),
            (SimpleNamespace(entry_date=datetime.date(2026, 12, 10), reference_no="PAY-012606", transaction_type="Payment Receipt", description="Tuition | Bank: NUADIB64 | Ref: 9723488997 | Master & Ph.D Tuitions Fees", term="Fall", academic_year=2026, debit=0.0, credit=2100.0, currency="EGP"), None),
        ]
        totals = [{"currency": "EGP", "total_debit": 31000.0, "total_credit": 31000.0, "net_balance": 0.0}]
        pdf = create_landscape_pdf(
            18270063,
            "Ahmed Mohamed Abdelhameed Abdelhameed",
            "IT_CS",
            rows,
            totals,
            student_level="PG",
            student_meta={
                "program": "(PG) Graduate / Master / Informatics",
                "nationality": "Egyptian",
                "email": "A.Abdelhameed@nu.edu.eg",
            },
            workspace="pg",
        )
        pages = _decode_page_streams(pdf)
        self.assertGreaterEqual(len(pages), 1)
        page1 = pages[0]
        self.assertIn("Student Statement of Account", page1)
        self.assertNotIn("Official Student Statement", page1)
        self.assertIn("Detailed Transaction Ledger", page1)
        for ref in ("INV-005828", "SCH-005829", "PAY-005830", "INV-003064", "SCH-003065", "FEE-012604"):
            self.assertIn(ref, page1)

        last_page = pages[-1]
        self.assertIn("PAY-012606", last_page)
        self.assertIn("Subtotal (EGP)", last_page)
        self.assertIn("Closing Balance", last_page)

    def test_many_semesters_does_not_orphan_ledger_heading(self):
        terms = ["Spring", "Summer", "Fall"]
        rows = []
        for idx in range(14):
            yr = 2022 + (idx // 3)
            tm = terms[idx % 3]
            rows.append((
                SimpleNamespace(
                    entry_date=datetime.date(yr, 1 + (idx % 9), 10),
                    reference_no=f"INV-{idx + 1:06d}",
                    transaction_type="Invoice",
                    description=f"Tuition {tm} {yr}",
                    term=tm,
                    academic_year=yr,
                    debit=1000.0,
                    credit=0.0,
                    currency="EGP",
                ),
                None,
            ))
        totals = [{"currency": "EGP", "total_debit": 14000.0, "total_credit": 0.0, "net_balance": 14000.0}]
        pdf = create_landscape_pdf(20220001, "Multi Semester Student", "ENG", rows, totals, student_level="UG", workspace="ug")
        pages = _decode_page_streams(pdf)
        self.assertGreaterEqual(len(pages), 1)
        hdr_pages = [p for p in pages if "Detailed Transaction Ledger" in p]
        self.assertEqual(len(hdr_pages), 1)
        self.assertIn("INV-000001", hdr_pages[0])
        self.assertFalse(any("Semester Summary Breakdown" in p for p in pages))

    def test_multi_currency_sections_flow_without_large_gap(self):
        rows = []
        for i in range(6):
            rows.append((
                SimpleNamespace(
                    entry_date=datetime.date(2026, 1, i + 1),
                    reference_no=f"EGP-{i + 1:03d}",
                    transaction_type="Invoice",
                    description=f"EGP Charge {i + 1}",
                    term="Spring",
                    academic_year=2026,
                    debit=1000.0,
                    credit=0.0,
                    currency="EGP",
                ),
                None,
            ))
        for i in range(6):
            rows.append((
                SimpleNamespace(
                    entry_date=datetime.date(2026, 2, i + 1),
                    reference_no=f"USD-{i + 1:03d}",
                    transaction_type="Invoice",
                    description=f"USD Charge {i + 1}",
                    term="Fall",
                    academic_year=2026,
                    debit=500.0,
                    credit=0.0,
                    currency="USD",
                ),
                None,
            ))
        totals = [
            {"currency": "EGP", "total_debit": 6000.0, "total_credit": 0.0, "net_balance": 6000.0},
            {"currency": "USD", "total_debit": 3000.0, "total_credit": 0.0, "net_balance": 3000.0},
        ]
        pdf = create_landscape_pdf(20260002, "Dual Currency Student", "BUS", rows, totals, student_level="PG", workspace="pg")
        pages = _decode_page_streams(pdf)
        self.assertGreaterEqual(len(pages), 1)
        self.assertIn("Detailed Transaction Ledger", pages[0])
        self.assertIn("EGP-001", pages[0])

        egp_sub_pages = [p for p in pages if "Subtotal (EGP)" in p]
        self.assertEqual(len(egp_sub_pages), 1)
        self.assertIn("EGP-006", egp_sub_pages[0])

        usd_sub_pages = [p for p in pages if "Subtotal (USD)" in p]
        self.assertEqual(len(usd_sub_pages), 1)
        self.assertIn("USD-006", usd_sub_pages[0])


if __name__ == "__main__":
    unittest.main()
