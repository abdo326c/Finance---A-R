from datetime import date, datetime
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from api.auth import get_current_user, require_accountant, require_editor
import fawry_bridge
from helpers import bulk_insert_transactions, is_other_fees_mapping
from models import Transaction, get_db, get_static_lookups, next_ref_block, write_audit

logger = logging.getLogger(__name__)

router = APIRouter()


def _parse_fawry_date(raw: Optional[str]) -> date:
    if raw:
        text_val = str(raw).strip()[:10]
        try:
            return date.fromisoformat(text_val)
        except ValueError:
            pass
    return date.today()


def _fawry_amount(row: dict) -> float:
    val = row.get("item_price")
    if val is None:
        val = row.get("total_amount")
    try:
        return round(float(val or 0.0), 2)
    except (TypeError, ValueError):
        return 0.0


@router.get("/status")
def get_fawry_sync_status(current_user=Depends(get_current_user)):
    connected = fawry_bridge.is_fawry_connected()
    if not connected:
        return {
            "connected": False,
            "closed_periods": [],
            "student_master_count": 0,
        }
    return {
        "connected": True,
        "closed_periods": fawry_bridge.get_closed_periods(),
        "student_master_count": fawry_bridge.get_student_master_count(),
    }


@router.get("/preview")
def preview_fawry_payments(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    settled_only: bool = True,
    mapping: str = "Tuition",
    limit: int = Query(500, ge=1, le=2000),
    current_user=Depends(require_editor),
    db: Session = Depends(get_db),
):
    if not fawry_bridge.is_fawry_connected():
        return {
            "connected": False,
            "pending": [],
            "already_synced_count": 0,
            "total_pending_amount": 0.0,
        }

    fawry_rows = fawry_bridge.fetch_fawry_payments(
        start_date=start_date,
        end_date=end_date,
        settled_only=settled_only,
        mapping=mapping,
        limit=limit,
    )

    existing_receipts = {
        r[0]
        for r in db.query(Transaction.pc_receipt_number)
        .filter(Transaction.pc_receipt_number.like("FAWRY:%"))
        .all()
        if r[0]
    }
    preview_sids = {
        int(str(row.get("student_id") or "").strip())
        for row in fawry_rows
        if str(row.get("student_id") or "").strip().isdigit()
    }
    fawry_dir = fawry_bridge.get_students_by_ids(preview_sids)

    pending = []
    already_synced_count = 0
    total_pending_amount = 0.0

    for row in fawry_rows:
        ref = str(row.get("reference_number") or "").strip()
        if not ref:
            continue
        if f"FAWRY:{ref}" in existing_receipts:
            already_synced_count += 1
            continue

        sid_str = str(row.get("student_id") or "").strip()
        if not sid_str.isdigit():
            continue
        sid = int(sid_str)
        amount = _fawry_amount(row)
        if amount <= 0:
            continue

        fs = fawry_dir.get(sid)
        pending.append({
            "reference_number": ref,
            "student_id": sid,
            "student_name": fs.full_name if fs and fs.full_name else f"Student {sid}",
            "college": fs.college if fs else None,
            "payment_date": str(row.get("payment_date") or "")[:10],
            "amount": amount,
            "bank": str(row.get("bank") or "Fawry"),
            "item_name": str(row.get("item_name") or ""),
            "mapping": str(row.get("mapping") or ""),
            "is_settled": bool(row.get("is_settled")),
            "erp_batch_number": row.get("erp_batch_number"),
        })
        total_pending_amount += amount

    return {
        "connected": True,
        "pending": pending,
        "already_synced_count": already_synced_count,
        "total_pending_amount": round(total_pending_amount, 2),
    }


class FawrySyncPostRequest(BaseModel):
    term: str
    year: int
    reference_numbers: list[str]


@router.post("/post")
def post_fawry_payments(
    req: FawrySyncPostRequest,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    if not fawry_bridge.is_fawry_connected():
        raise HTTPException(status_code=400, detail="Fawry Query database is not connected.")

    refs = [str(r).strip() for r in req.reference_numbers if str(r).strip()]
    if not refs:
        raise HTTPException(status_code=400, detail="Select at least one Fawry payment to post.")

    fawry_rows = fawry_bridge.fetch_fawry_payments_by_refs(refs)
    if not fawry_rows:
        raise HTTPException(status_code=404, detail="No valid paid Fawry transactions matched the selected references.")

    existing_receipts = {
        r[0]
        for r in db.query(Transaction.pc_receipt_number)
        .filter(Transaction.pc_receipt_number.in_([f"FAWRY:{r}" for r in refs]))
        .all()
        if r[0]
    }

    to_post = []
    skipped_count = 0
    seen_refs: set[str] = set()
    for row in fawry_rows:
        ref = str(row.get("reference_number") or "").strip()
        if not ref or ref in seen_refs or f"FAWRY:{ref}" in existing_receipts:
            skipped_count += 1
            continue
        sid_str = str(row.get("student_id") or "").strip()
        if not sid_str.isdigit():
            skipped_count += 1
            continue
        amount = _fawry_amount(row)
        if amount <= 0:
            skipped_count += 1
            continue
        seen_refs.add(ref)
        to_post.append((row, ref, int(sid_str), amount, _parse_fawry_date(row.get("payment_date"))))

    if not to_post:
        return {
            "posted_count": 0,
            "skipped_count": skipped_count,
            "batch_id": None,
            "total_amount": 0.0,
        }

    # Respect Fawry Query closed accounting periods
    fawry_bridge.assert_periods_unlocked([item[4] for item in to_post])

    auto_fee_count = sum(1 for row, *_ in to_post if is_other_fees_mapping(row.get("mapping")))
    batch_id = f"FAWRY-SYNC-{datetime.now().strftime('%y%m%d-%H%M%S')}"
    start_ref = next_ref_block(db, len(to_post) + auto_fee_count)
    ref_seq = start_ref

    txns = []
    total_amount = 0.0
    ensured_sids: set[int] = set()
    for row, ref, sid, amount, entry_dt in to_post:
        if sid not in ensured_sids:
            fawry_bridge.ensure_ar_student_stub(db, sid)
            ensured_sids.add(sid)

        bank = str(row.get("bank") or "Fawry").strip()
        item_name = str(row.get("item_name") or "").strip()
        if is_other_fees_mapping(row.get("mapping")):
            txns.append(
                Transaction(
                    reference_no=f"FEE-{ref_seq:06d}",
                    batch_id=batch_id,
                    student_id=sid,
                    transaction_type="Other Fees",
                    description=item_name or "Other Fees",
                    hours_change=0.0,
                    debit=amount,
                    credit=0.0,
                    entry_date=entry_dt,
                    term=req.term,
                    academic_year=req.year,
                )
            )
            ref_seq += 1

        txns.append(
            Transaction(
                reference_no=f"PAY-{ref_seq:06d}",
                batch_id=batch_id,
                student_id=sid,
                transaction_type="Payment Receipt",
                description=f"Fawry Sync | Bank: {bank} | Ref: {ref} | {item_name}".strip(" |"),
                pc_receipt_number=f"FAWRY:{ref}",
                hours_change=0.0,
                debit=0.0,
                credit=amount,
                entry_date=entry_dt,
                term=req.term,
                academic_year=req.year,
            )
        )
        ref_seq += 1
        total_amount += amount

    bulk_insert_transactions(db, txns)
    write_audit(
        db,
        current_user.username,
        "SYNC_FAWRY_PAYMENTS",
        batch_id,
        (
            f"Posted {len(to_post)} Fawry payment(s)"
            + (f" and {auto_fee_count} auto Other Fees invoice(s)" if auto_fee_count else "")
            + f", total={total_amount:,.2f} EGP"
        ),
    )
    db.commit()
    get_static_lookups.cache_clear()

    return {
        "posted_count": len(to_post),
        "auto_other_fees_count": auto_fee_count,
        "skipped_count": skipped_count,
        "batch_id": batch_id,
        "total_amount": round(total_amount, 2),
    }
