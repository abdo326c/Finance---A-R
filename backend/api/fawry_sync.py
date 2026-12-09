from datetime import date, datetime
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api.auth import get_current_user, require_accountant, require_editor
import fawry_bridge
from helpers import bulk_insert_transactions, is_other_fees_mapping
from helpers import normalize_currency
from linked_payments import linked_fawry_refs
from models import PaymentLink, SystemConfig, Transaction, get_db, get_static_lookups, next_ref_block, write_audit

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


def _already_posted_refs(db: Session, refs: list[str]) -> set[str]:
    """Fawry refs already in A/R: as a payment link, or as a legacy copied row."""
    refs = [r for r in refs if r]
    posted = linked_fawry_refs(db, refs)
    for i in range(0, len(refs), 500):
        chunk = [f"FAWRY:{r}" for r in refs[i:i + 500]]
        posted.update(
            r[0][len("FAWRY:"):]
            for r in db.query(Transaction.pc_receipt_number).filter(Transaction.pc_receipt_number.in_(chunk)).all()
            if r[0]
        )
    return posted


# Payments migrated from the old PG A/R system are copied ledger rows marked
# pc_receipt_number = "PGMIG:<original reference>", in batches named "PGMIG-...".
LEGACY_REF_PREFIX = "PGMIG:"
LEGACY_BATCH_PREFIX = "PGMIG-"
LEGACY_CUTOVER_KEY = "LEGACY_CUTOVER_DATE"


def _legacy_cutover(db: Session) -> Optional[str]:
    row = db.query(SystemConfig).filter(SystemConfig.key == LEGACY_CUTOVER_KEY).first()
    val = str(row.value).strip()[:10] if row and row.value else ""
    return val or None


def _legacy_blocked_refs(db: Session, fawry_rows: list[dict]) -> set[str]:
    """Fawry payments that are already in A/R as migrated history, so they must
    never be linked again:
      * the same reference was migrated (PGMIG:<ref>), or
      * the payment is dated before the migration cut-over and belongs to a
        student whose history was migrated (the old system already counted it,
        possibly under a bank-statement reference instead of the Fawry one)."""
    refs = [str(r.get("reference_number") or "").strip() for r in fawry_rows]
    refs = [r for r in refs if r]
    blocked: set[str] = set()
    for i in range(0, len(refs), 500):
        chunk = [f"{LEGACY_REF_PREFIX}{r}" for r in refs[i:i + 500]]
        blocked.update(
            r[0][len(LEGACY_REF_PREFIX):]
            for r in db.query(Transaction.pc_receipt_number).filter(Transaction.pc_receipt_number.in_(chunk)).all()
            if r[0]
        )

    cutover = _legacy_cutover(db)
    if not cutover:
        return blocked
    early: dict[str, int] = {}
    for r in fawry_rows:
        ref = str(r.get("reference_number") or "").strip()
        sid = str(r.get("student_id") or "").strip()
        day = str(r.get("payment_date") or "").strip()[:10]
        if ref and sid.isdigit() and day and day < cutover:
            early[ref] = int(sid)
    if early:
        sids = sorted(set(early.values()))
        migrated: set[int] = set()
        for i in range(0, len(sids), 500):
            migrated.update(
                r[0] for r in db.query(Transaction.student_id)
                .filter(Transaction.student_id.in_(sids[i:i + 500]),
                        Transaction.batch_id.like(f"{LEGACY_BATCH_PREFIX}%"))
                .distinct().all()
            )
        blocked.update(ref for ref, sid in early.items() if sid in migrated)
    return blocked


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


class FawryPreviewFilters(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    settled_only: bool = True
    mapping: str = "Tuition"
    limit: int = Field(500, ge=1, le=2000)
    # Exact matches; pasted lists may be separated by newlines, commas or spaces.
    reference_numbers: list[str] = Field(default_factory=list, max_length=2000)
    student_ids: list[str] = Field(default_factory=list, max_length=2000)
    # Case-insensitive "contains" filters.
    search: Optional[str] = None
    bank: Optional[str] = None
    item_name: Optional[str] = None
    min_amount: Optional[float] = None
    max_amount: Optional[float] = None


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
    return _preview(db, FawryPreviewFilters(
        start_date=start_date, end_date=end_date, settled_only=settled_only, mapping=mapping, limit=limit,
    ))


@router.post("/preview")
def preview_fawry_payments_filtered(
    filters: FawryPreviewFilters,
    current_user=Depends(require_editor),
    db: Session = Depends(get_db),
):
    """Same as GET /preview, with the extra filters (lists of references can be long)."""
    return _preview(db, filters)


def _preview(db: Session, f: FawryPreviewFilters) -> dict:
    if not fawry_bridge.is_fawry_connected():
        return {
            "connected": False,
            "pending": [],
            "already_synced_count": 0,
            "total_pending_amount": 0.0,
            "already_synced_refs": [],
            "unmatched_refs": [],
            "migrated_count": 0,
            "migrated_refs": [],
        }

    wanted_refs = list(dict.fromkeys(r.strip() for r in f.reference_numbers if r and r.strip()))
    fawry_rows = fawry_bridge.fetch_fawry_payments(
        start_date=f.start_date,
        end_date=f.end_date,
        settled_only=f.settled_only,
        mapping=f.mapping,
        limit=f.limit,
        refs=wanted_refs or None,
        student_ids=[s.strip() for s in f.student_ids if s and s.strip()] or None,
        search=f.search,
        bank=f.bank,
        item_name=f.item_name,
        min_amount=f.min_amount,
        max_amount=f.max_amount,
    )

    posted_refs = _already_posted_refs(
        db, [str(r.get("reference_number") or "").strip() for r in fawry_rows]
    )
    preview_sids = {
        int(str(row.get("student_id") or "").strip())
        for row in fawry_rows
        if str(row.get("student_id") or "").strip().isdigit()
    }
    fawry_dir = fawry_bridge.get_students_by_ids(preview_sids)

    pending = []
    already_synced_count = 0
    total_pending_amount = 0.0

    returned_refs = {str(x.get("reference_number") or "").strip() for x in fawry_rows}
    legacy_refs = _legacy_blocked_refs(db, fawry_rows)
    already_synced_refs: list[str] = []
    migrated_refs: list[str] = []
    for row in fawry_rows:
        ref = str(row.get("reference_number") or "").strip()
        if not ref:
            continue
        if ref in legacy_refs:
            migrated_refs.append(ref)
            continue
        if ref in posted_refs:
            already_synced_count += 1
            already_synced_refs.append(ref)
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
        # For pasted reference lists: which were already linked, and which did not
        # match (not in Fawry, not valid/paid, or excluded by the other filters).
        "already_synced_refs": sorted(set(already_synced_refs) & set(wanted_refs)),
        # Already in A/R as history migrated from the old PG system - cannot be linked.
        "migrated_count": len(migrated_refs),
        "migrated_refs": sorted(set(migrated_refs) & set(wanted_refs)),
        "legacy_cutover_date": _legacy_cutover(db),
        "unmatched_refs": [r for r in wanted_refs if r not in returned_refs],
    }


class FawrySyncPostRequest(BaseModel):
    term: str
    year: int
    reference_numbers: list[str]
    # Fawry collects EGP; set USD only for payments that were really in dollars.
    currency: str = "EGP"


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

    try:
        currency = normalize_currency(req.currency)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    posted_refs = _already_posted_refs(db, refs) | _legacy_blocked_refs(db, fawry_rows)

    to_post = []
    skipped_count = 0
    seen_refs: set[str] = set()
    for row in fawry_rows:
        ref = str(row.get("reference_number") or "").strip()
        if not ref or ref in seen_refs or ref in posted_refs:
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

    fee_txns = []
    links = []
    total_amount = 0.0
    ensured_sids: set[int] = set()
    for row, ref, sid, amount, entry_dt in to_post:
        if sid not in ensured_sids:
            fawry_bridge.ensure_ar_student_stub(db, sid)
            ensured_sids.add(sid)

        item_name = str(row.get("item_name") or "").strip()
        fee_ref = None
        if is_other_fees_mapping(row.get("mapping")):
            # The matching fee CHARGE is A/R data, so it stays a ledger row.
            fee_ref = f"FEE-{ref_seq:06d}"
            fee_txns.append(
                Transaction(
                    reference_no=fee_ref,
                    batch_id=batch_id,
                    student_id=sid,
                    transaction_type="Other Fees",
                    description=item_name or "Other Fees",
                    hours_change=0.0,
                    debit=amount,
                    credit=0.0,
                    currency=currency,
                    entry_date=entry_dt,
                    term=req.term,
                    academic_year=req.year,
                )
            )
            ref_seq += 1

        # The payment itself stays in Fawry; A/R only records term/year/currency.
        links.append(
            PaymentLink(
                fawry_ref=ref,
                reference_no=f"PAY-{ref_seq:06d}",
                student_id=sid,
                term=req.term,
                academic_year=req.year,
                currency=currency,
                fee_invoice_ref=fee_ref,
                batch_id=batch_id,
                created_by=current_user.username,
            )
        )
        ref_seq += 1
        total_amount += amount

    bulk_insert_transactions(db, fee_txns)
    db.add_all(links)
    write_audit(
        db,
        current_user.username,
        "SYNC_FAWRY_PAYMENTS",
        batch_id,
        (
            f"Posted {len(to_post)} Fawry payment(s)"
            + (f" and {auto_fee_count} auto Other Fees invoice(s)" if auto_fee_count else "")
            + f", total={total_amount:,.2f} {currency} (linked, not copied)"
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
