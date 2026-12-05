"""One-off backfill for the new transactions.currency column.

When the column is added every existing row defaults to EGP. This script flips the
TUITION-family rows (tuition invoices, credit-hour adjustments, scholarship discounts)
of non-Egyptian students to USD, because those amounts were billed with USD rates.
Other fees, payments and general adjustments stay EGP.

Payments are not touched: non-Egyptian students may have paid in USD or EGP, so the
script writes a review file listing them. Mark any that were really USD with
--usd-refs (comma-separated reference numbers, e.g. PAY-001234,PAY-001240).

Usage (from backend/, with the same env vars as the API):
    python backfill_currency.py --dry-run          # show what would change
    python backfill_currency.py                    # apply
    python backfill_currency.py --usd-refs PAY-001234,PAY-001240
"""
import argparse
import csv
import os
import sys

from dotenv import load_dotenv

load_dotenv()

from models import SessionLocal, Transaction, init_db  # noqa: E402
from helpers import TUITION_CURRENCY_TX_TYPES, get_tuition_currency_map  # noqa: E402

PAYMENT_TYPES = ("Payment Receipt", "Bulk Payments")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    parser.add_argument("--usd-refs", default="", help="comma-separated reference numbers to mark USD")
    parser.add_argument("--review-file", default="currency_backfill_review.csv")
    args = parser.parse_args()

    init_db()  # ensures the currency column exists
    usd_refs = [r.strip() for r in args.usd_refs.split(",") if r.strip()]

    with SessionLocal() as db:
        student_ids = [r[0] for r in db.query(Transaction.student_id).distinct().all() if r[0] is not None]
        cur_map = get_tuition_currency_map(db, student_ids)
        usd_students = sorted(sid for sid, cur in cur_map.items() if cur == "USD")
        print(f"Students with transactions: {len(student_ids)}; non-Egyptian (USD tuition): {len(usd_students)}")

        to_flip = []
        review = []
        for i in range(0, len(usd_students), 500):
            chunk = usd_students[i:i + 500]
            rows = db.query(Transaction).filter(Transaction.student_id.in_(chunk)).all()
            for tx in rows:
                is_tuition_family = (
                    tx.transaction_type in TUITION_CURRENCY_TX_TYPES
                    or (tx.reference_no or "").startswith("SCH-")
                )
                if is_tuition_family and tx.currency != "USD":
                    to_flip.append(tx)
                elif tx.transaction_type in PAYMENT_TYPES:
                    review.append(tx)

        print(f"Tuition/scholarship rows to set USD: {len(to_flip)}")

        ref_rows = []
        if usd_refs:
            ref_rows = db.query(Transaction).filter(Transaction.reference_no.in_(usd_refs)).all()
            missing = set(usd_refs) - {t.reference_no for t in ref_rows}
            if missing:
                print(f"WARNING: reference numbers not found: {', '.join(sorted(missing))}")
            print(f"Rows explicitly marked USD via --usd-refs: {len(ref_rows)}")

        with open(args.review_file, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["reference_no", "student_id", "transaction_type", "entry_date", "debit", "credit", "currency", "description"])
            for tx in review:
                w.writerow([tx.reference_no, tx.student_id, tx.transaction_type, tx.entry_date, tx.debit, tx.credit, tx.currency, tx.description])
        print(f"{len(review)} payment row(s) of non-Egyptian students left as-is; review them in {os.path.abspath(args.review_file)}")

        if args.dry_run:
            print("Dry run: nothing written.")
            return 0

        for tx in to_flip + ref_rows:
            tx.currency = "USD"
        db.commit()
        print(f"Updated {len(to_flip) + len(ref_rows)} row(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
