"""Find linked Fawry payments whose Other Fees items have no matching fee invoice.

One Fawry payment (reference) can hold several items. Before multi-item payments
were handled, posting looked only at the FIRST item row to decide whether to
create an Other Fees invoice. So a linked payment whose Other Fees item was not
the first row may be missing its fee invoice, leaving the student with a credit
equal to that fee.

For every payment link this script reads all of the payment's items from Fawry and
compares its Other Fees items with the fee invoices A/R already has for it (the
link's fee_invoice_ref, or an Other Fees invoice in the same batch for the same
student and amount).

Writes an Excel file with two sheets:
  * "Missing fee invoices"  - the gaps (one row per Other Fees item with no invoice)
  * "Multi-item payments"   - every linked payment with more than one item, with the
                              total A/R now shows for it

Default is report only. --apply posts the missing fee invoices (term, year and
currency of the link, dated on the payment date) in their own batch
FEEFIX-<yymmdd-HHMMSS>-<random>, which can be removed from Batch Management if needed.

Usage (from backend/, with the same env vars as the API):
    python audit_fawry_fee_invoices.py
    python audit_fawry_fee_invoices.py --apply
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

import pandas as pd  # noqa: E402

import fawry_bridge  # noqa: E402
from helpers import bulk_insert_transactions, is_other_fees_mapping, new_batch_id  # noqa: E402
from linked_payments import (  # noqa: E402
    fawry_item_names,
    fawry_payment_amount,
    fawry_reference_amount,
    group_fawry_rows,
    parse_fawry_date,
)
from models import PaymentLink, SessionLocal, Transaction, init_db, next_ref_block, write_audit  # noqa: E402


@dataclass
class MissingFee:
    link: PaymentLink
    item_name: str
    amount: float
    payment_date: object
    payment_total: float
    items: str


@dataclass
class Audit:
    missing: list[MissingFee] = field(default_factory=list)
    multi_item: list[dict] = field(default_factory=list)
    links_checked: int = 0
    not_in_fawry: int = 0


def _split_refs(raw) -> list[str]:
    return [r.strip() for r in str(raw or "").split(",") if r.strip()]


def build_audit(db, links: list[PaymentLink], rows_by_ref: dict[str, list[dict]]) -> Audit:
    audit = Audit(links_checked=len(links))

    # Existing Other Fees invoices that could belong to these links.
    referenced = {r for link in links for r in _split_refs(link.fee_invoice_ref)}
    fees_by_ref: dict[str, Transaction] = {}
    for chunk_start in range(0, len(referenced), 500):
        chunk = list(referenced)[chunk_start:chunk_start + 500]
        for tx in db.query(Transaction).filter(Transaction.reference_no.in_(chunk)).all():
            fees_by_ref[tx.reference_no] = tx
    batch_ids = sorted({link.batch_id for link in links if link.batch_id})
    batch_fees: dict[tuple[str, int], list[Transaction]] = {}
    for chunk_start in range(0, len(batch_ids), 500):
        chunk = batch_ids[chunk_start:chunk_start + 500]
        for tx in (
            db.query(Transaction)
            .filter(Transaction.batch_id.in_(chunk), Transaction.transaction_type == "Other Fees")
            .order_by(Transaction.id)
            .all()
        ):
            batch_fees.setdefault((tx.batch_id, tx.student_id), []).append(tx)
    claimed: set[str] = set()

    for link in links:
        item_rows = rows_by_ref.get(link.fawry_ref)
        if not item_rows:
            audit.not_in_fawry += 1
            continue
        total = fawry_reference_amount(item_rows)
        items = fawry_item_names(item_rows)
        pay_date = parse_fawry_date(item_rows[0].get("payment_date"))
        if len(item_rows) > 1:
            audit.multi_item.append({
                "Fawry Ref": link.fawry_ref,
                "A/R Ref": link.reference_no,
                "Student ID": link.student_id,
                "Term": link.term,
                "Year": link.academic_year,
                "Currency": link.currency,
                "Items": items,
                "Item Count": len(item_rows),
                "Item Amounts": " + ".join(f"{fawry_payment_amount(r):,.2f}" for r in item_rows),
                "Payment Total (A/R now shows)": total,
                "Fee Invoices": link.fee_invoice_ref or "",
            })

        fee_items = [r for r in item_rows if is_other_fees_mapping(r.get("mapping")) and fawry_payment_amount(r) > 0]
        if not fee_items:
            continue

        # Invoices already there for this link: the ones it references, else
        # unclaimed Other Fees invoices in its batch for the same student.
        existing = [fees_by_ref[r] for r in _split_refs(link.fee_invoice_ref) if r in fees_by_ref]
        candidates = [
            tx for tx in batch_fees.get((link.batch_id, link.student_id), [])
            if tx.reference_no not in claimed and tx not in existing
        ]
        for fee_row in fee_items:
            amount = fawry_payment_amount(fee_row)
            match = next((tx for tx in existing if abs(float(tx.debit or 0) - amount) < 0.01), None)
            if match is None:
                match = next((tx for tx in candidates if abs(float(tx.debit or 0) - amount) < 0.01), None)
                if match is not None:
                    candidates.remove(match)
            else:
                existing.remove(match)
            if match is not None:
                claimed.add(match.reference_no)
                continue
            audit.missing.append(MissingFee(
                link=link,
                item_name=str(fee_row.get("item_name") or "").strip() or "Other Fees",
                amount=amount,
                payment_date=pay_date,
                payment_total=total,
                items=items,
            ))
    return audit


def write_report(audit: Audit, path: str) -> None:
    missing_df = pd.DataFrame([{
        "Fawry Ref": m.link.fawry_ref,
        "A/R Ref": m.link.reference_no,
        "Student ID": m.link.student_id,
        "Term": m.link.term,
        "Year": m.link.academic_year,
        "Currency": m.link.currency,
        "Payment Date": m.payment_date,
        "Payment Items": m.items,
        "Payment Total": m.payment_total,
        "Missing Fee Item": m.item_name,
        "Missing Fee Amount": m.amount,
        "Existing Fee Invoices": m.link.fee_invoice_ref or "",
        "Batch": m.link.batch_id or "",
    } for m in audit.missing])
    if missing_df.empty:
        missing_df = pd.DataFrame([{"Result": "No missing fee invoices found."}])
    multi_df = pd.DataFrame(audit.multi_item) if audit.multi_item else pd.DataFrame(
        [{"Result": "No linked payment has more than one item."}]
    )
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        missing_df.to_excel(xw, sheet_name="Missing fee invoices", index=False)
        multi_df.to_excel(xw, sheet_name="Multi-item payments", index=False)


def apply_missing(db, audit: Audit, actor: str = "fee_invoice_audit") -> str:
    """Post one Other Fees invoice per missing item; returns the batch id."""
    fawry_bridge.assert_periods_unlocked([m.payment_date for m in audit.missing])
    batch_id = new_batch_id("FEEFIX")
    seq = next_ref_block(db, len(audit.missing))
    txns = []
    for m in audit.missing:
        ref = f"FEE-{seq:06d}"
        seq += 1
        txns.append(Transaction(
            reference_no=ref,
            batch_id=batch_id,
            student_id=m.link.student_id,
            transaction_type="Other Fees",
            description=m.item_name,
            hours_change=0.0,
            debit=m.amount,
            credit=0.0,
            currency=m.link.currency or "EGP",
            entry_date=m.payment_date,
            term=m.link.term,
            academic_year=m.link.academic_year,
            internal_note=f"Fee invoice for Fawry {m.link.fawry_ref} ({m.link.reference_no}), missing from the original posting",
        ))
        m.link.fee_invoice_ref = ", ".join(_split_refs(m.link.fee_invoice_ref) + [ref])
    bulk_insert_transactions(db, txns)
    total = sum(m.amount for m in audit.missing)
    write_audit(db, actor, "FIX_MISSING_FEE_INVOICES", batch_id,
                f"Posted {len(txns)} missing Other Fees invoice(s), total={total:,.2f}")
    db.commit()
    return batch_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="post the missing fee invoices (default: report only)")
    parser.add_argument("--review-file", default="fawry_fee_invoice_review.xlsx")
    args = parser.parse_args()

    init_db()
    if not fawry_bridge.is_fawry_connected():
        print("Fawry Query database is not connected; aborting.")
        return 1

    with SessionLocal() as db:
        # BM deposits never carry fee invoices; only Fawry links are audited.
        links = [l for l in db.query(PaymentLink).order_by(PaymentLink.id).all() if not fawry_bridge.is_bm_ref(l.fawry_ref)]
        print(f"Linked Fawry payments: {len(links)}")
        rows = fawry_bridge.fetch_fawry_payments_by_refs([link.fawry_ref for link in links])
        audit = build_audit(db, links, group_fawry_rows(rows))

        print(f"Not valid/paid in Fawry any more (skipped): {audit.not_in_fawry}")
        print(f"Linked payments with more than one item: {len(audit.multi_item)}")
        print(f"Other Fees items with no fee invoice: {len(audit.missing)}"
              + (f" (total {sum(m.amount for m in audit.missing):,.2f})" if audit.missing else ""))
        for m in audit.missing[:20]:
            print(f"  {m.link.student_id}  {m.link.fawry_ref}  {m.link.term} {m.link.academic_year}  "
                  f"{m.item_name}  {m.amount:,.2f} {m.link.currency}")
        if len(audit.missing) > 20:
            print(f"  ... and {len(audit.missing) - 20} more (see the review file)")

        write_report(audit, args.review_file)
        print(f"Review file: {os.path.abspath(args.review_file)}")

        if not args.apply:
            print("Report only: nothing written. Re-run with --apply to post the missing fee invoices.")
            return 0
        if not audit.missing:
            print("Nothing to post.")
            return 0
        batch_id = apply_missing(db, audit)
        print(f"Posted {len(audit.missing)} fee invoice(s) in batch {batch_id}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
