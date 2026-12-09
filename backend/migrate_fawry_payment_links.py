"""Convert Fawry payments that were COPIED into A/R's ledger into payment links.

Before this change, posting a Fawry payment inserted a "Payment Receipt" row into
A/R's `transactions` (pc_receipt_number = "FAWRY:<ref>"). Now the payment stays in
Fawry and A/R keeps only a `payment_links` row (term, year, currency).

For each copied row this script:
  * checks the payment still exists in Fawry as valid/paid with the same amount,
  * creates a payment_links row with the same PAY- reference, term, year,
    currency and batch, and
  * deletes the copied transaction row.

Rows whose Fawry payment is missing, voided, or has a different amount are left
untouched and listed in a review file, so no balance changes silently.

Usage (from backend/, with the same env vars as the API):
    python migrate_fawry_payment_links.py --dry-run
    python migrate_fawry_payment_links.py
"""
import argparse
import csv
import os
import sys

from dotenv import load_dotenv

load_dotenv()

import fawry_bridge  # noqa: E402
from linked_payments import fawry_reference_amount, group_fawry_rows, linked_fawry_refs  # noqa: E402
from models import PaymentLink, SessionLocal, Transaction, init_db  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    parser.add_argument("--review-file", default="fawry_link_migration_review.csv")
    args = parser.parse_args()

    init_db()  # creates payment_links if missing
    if not fawry_bridge.is_fawry_connected():
        print("Fawry Query database is not connected; aborting.")
        return 1

    with SessionLocal() as db:
        copied = (
            db.query(Transaction)
            .filter(Transaction.pc_receipt_number.like("FAWRY:%"))
            .filter(Transaction.credit > 0)
            .order_by(Transaction.id)
            .all()
        )
        print(f"Copied Fawry payment rows in A/R: {len(copied)}")
        if not copied:
            return 0

        refs = [tx.pc_receipt_number[len("FAWRY:"):] for tx in copied]
        # A reference can hold several item rows; the payment is all of them.
        fawry_rows = group_fawry_rows(fawry_bridge.fetch_fawry_payments_by_refs(refs))
        already = linked_fawry_refs(db, refs)

        convert, review = [], []
        for tx in copied:
            ref = tx.pc_receipt_number[len("FAWRY:"):]
            row = fawry_rows.get(ref)
            if ref in already:
                review.append((tx, "already linked; copied row is a duplicate"))
            elif not row:
                review.append((tx, "not valid/paid in Fawry (missing or voided)"))
            elif abs(fawry_reference_amount(row) - float(tx.credit or 0.0)) > 0.01:
                review.append((tx, f"amount differs: Fawry {fawry_reference_amount(row):,.2f} vs A/R {tx.credit:,.2f}"))
            else:
                convert.append((tx, ref))

        print(f"Will convert to links: {len(convert)}")
        print(f"Left as ledger rows for review: {len(review)}")

        with open(args.review_file, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["reference_no", "fawry_ref", "student_id", "term", "year", "credit", "currency", "reason"])
            for tx, reason in review:
                w.writerow([tx.reference_no, tx.pc_receipt_number[len("FAWRY:"):], tx.student_id, tx.term,
                            tx.academic_year, tx.credit, tx.currency, reason])
        if review:
            print(f"Review file: {os.path.abspath(args.review_file)}")

        if args.dry_run:
            print("Dry run: nothing written.")
            return 0

        for tx, ref in convert:
            fee = None
            if tx.batch_id:
                fee = (
                    db.query(Transaction.reference_no)
                    .filter(
                        Transaction.batch_id == tx.batch_id,
                        Transaction.student_id == tx.student_id,
                        Transaction.transaction_type == "Other Fees",
                        Transaction.debit == tx.credit,
                    )
                    .first()
                )
            db.add(PaymentLink(
                fawry_ref=ref,
                reference_no=tx.reference_no,
                student_id=tx.student_id,
                term=tx.term,
                academic_year=tx.academic_year,
                currency=(tx.currency or "EGP"),
                fee_invoice_ref=fee[0] if fee else None,
                batch_id=tx.batch_id,
                created_by="migration",
            ))
            db.delete(tx)
        db.commit()
        print(f"Converted {len(convert)} payment(s) to links.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
