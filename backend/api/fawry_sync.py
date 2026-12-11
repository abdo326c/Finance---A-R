from datetime import date
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api.auth import get_current_user, require_accountant, require_editor
import fawry_bridge
from helpers import bulk_insert_transactions, is_other_fees_mapping, new_batch_id
from helpers import normalize_currency
from linked_payments import (
    fawry_item_names,
    fawry_mappings,
    fawry_payment_amount,
    fawry_reference_amount,
    group_fawry_rows,
    linked_fawry_refs,
)
from concurrency import in_background
from models import (
    PaymentLink,
    Student,
    SystemConfig,
    Transaction,
    get_configured_workspaces,
    get_current_workspace,
    get_db,
    get_engine,
    next_ref_block,
    note_transaction_years,
    open_workspace_session,
    write_audit,
)
from workspace_guard import (
    find_students_in_other_workspace,
    infer_explicit_program_level,
    is_strict_workspace_mode,
    other_workspace,
    workspace_expected_level,
)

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


def _other_workspace_posted_refs(db: Session, refs: list[str], source: Literal["fawry", "bm"]) -> set[str]:
    """Check if Fawry or BM refs are already linked in the other A/R workspace (PG vs UG)
    so a single payment in Student Payments DB can never be double-posted across DBs."""
    if not refs:
        return set()
    current_bind = None
    try:
        current_bind = db.get_bind()
    except Exception:
        pass
    current_ws = get_current_workspace()
    found: set[str] = set()
    for other_ws in get_configured_workspaces():
        if other_ws == current_ws:
            continue
        other_eng = get_engine(other_ws)
        if other_eng is None or other_eng is current_bind:
            continue
        try:
            with open_workspace_session(other_ws) as other_db:
                if source == "bm":
                    prefix = fawry_bridge.BM_REF_PREFIX
                    linked = linked_fawry_refs(other_db, [fawry_bridge.bm_link_ref(r) for r in refs if r])
                    found.update(r[len(prefix):] for r in linked)
                else:
                    found.update(linked_fawry_refs(other_db, refs))
                    for i in range(0, len(refs), 500):
                        chunk = [f"FAWRY:{r}" for r in refs[i:i + 500]]
                        found.update(
                            r[0][len("FAWRY:"):]
                            for r in other_db.query(Transaction.pc_receipt_number)
                            .filter(Transaction.pc_receipt_number.in_(chunk))
                            .all()
                            if r[0]
                        )
        except Exception as exc:
            logger.debug("Skipped cross-workspace %s check in %s: %s", source, other_ws, exc)
    return found


def _already_posted_refs(db: Session, refs: list[str]) -> set[str]:
    """Fawry refs already in A/R (active or sibling workspace): as a payment link, or as a legacy copied row."""
    refs = [r for r in refs if r]
    posted = linked_fawry_refs(db, refs)
    for i in range(0, len(refs), 500):
        chunk = [f"FAWRY:{r}" for r in refs[i:i + 500]]
        posted.update(
            r[0][len("FAWRY:"):]
            for r in db.query(Transaction.pc_receipt_number).filter(Transaction.pc_receipt_number.in_(chunk)).all()
            if r[0]
        )
    posted.update(_other_workspace_posted_refs(db, refs, "fawry"))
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


def _classify_students_by_module(
    db: Session,
    student_ids: set[int],
    fawry_dir: dict,
) -> tuple[dict[int, str], str]:
    """Classify each student ID for Live Sync filtering:
    'current' | 'both' | 'other' | 'unregistered'."""
    sib = other_workspace()
    if not is_strict_workspace_mode() or not student_ids:
        return {sid: "current" for sid in student_ids}, sib

    ids = sorted(student_ids)
    current_ids: set[int] = set()
    for i in range(0, len(ids), 500):
        current_ids.update(
            r[0] for r in db.query(Student.id).filter(Student.id.in_(ids[i:i + 500])).all()
        )
    current_bind = None
    try:
        current_bind = db.get_bind()
    except Exception:
        pass
    other_map = find_students_in_other_workspace(ids, current_bind=current_bind)
    other_level = workspace_expected_level(sib)

    out: dict[int, str] = {}
    for sid in ids:
        in_curr = sid in current_ids
        in_other = sid in other_map
        if in_curr:
            out[sid] = "both" if in_other else "current"
        elif in_other:
            out[sid] = "other"
        else:
            fs = fawry_dir.get(sid)
            prog_lvl = infer_explicit_program_level(getattr(fs, "program", None)) if fs else None
            out[sid] = "other" if prog_lvl == other_level else "unregistered"
    return out, sib


class FawryPreviewFilters(BaseModel):
    # "fawry" = Fawry payments; "bm" = Banque Misr USD deposits (always tuition).
    source: Literal["fawry", "bm"] = "fawry"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    settled_only: bool = True
    mapping: str = "Tuition"
    limit: int = Field(500, ge=1, le=2000)
    include_other_module: bool = False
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
    include_other_module: bool = False,
    current_user=Depends(require_editor),
    db: Session = Depends(get_db),
):
    return _preview(db, FawryPreviewFilters(
        start_date=start_date,
        end_date=end_date,
        settled_only=settled_only,
        mapping=mapping,
        limit=limit,
        include_other_module=include_other_module,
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
    if f.source == "bm" and fawry_bridge.is_fawry_connected():
        return _preview_bm(db, f)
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

    # The filters match item rows; a payment (reference) is shown with ALL its items,
    # read here while the A/R checks below run.
    matched_refs = list(group_fawry_rows(fawry_rows))
    items_future = in_background(fawry_bridge.fetch_fawry_payments_by_refs, matched_refs) if matched_refs else None

    posted_refs = _already_posted_refs(db, matched_refs)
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
    module_status_map, sib_ws = _classify_students_by_module(db, preview_sids, fawry_dir)
    sib_code = sib_ws.upper()
    hidden_other_module_count = 0

    # One Fawry payment (reference) can hold several items, each its own row. It is
    # listed once, with the total of its items, because it is linked as one payment.
    items_by_ref = group_fawry_rows(items_future.result()) if items_future else {}
    matched_by_ref = group_fawry_rows(fawry_rows)
    for ref, matched_rows in matched_by_ref.items():
        row = matched_rows[0]
        item_rows = items_by_ref.get(ref) or matched_rows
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
        amount = fawry_reference_amount(item_rows)
        if amount <= 0:
            continue

        mod_status = module_status_map.get(sid, "unregistered")
        if mod_status == "other":
            hidden_other_module_count += 1
            if not f.include_other_module:
                continue

        fs = fawry_dir.get(sid)
        is_other = mod_status == "other"
        pending.append({
            "reference_number": ref,
            "student_id": sid,
            "student_name": fs.full_name if fs and fs.full_name else f"Student {sid}",
            "college": fs.college if fs else None,
            "payment_date": str(row.get("payment_date") or "")[:10],
            "amount": amount,
            "bank": str(row.get("bank") or "Fawry"),
            "item_name": fawry_item_names(item_rows),
            "mapping": fawry_mappings(item_rows),
            "items": [
                {
                    "item_name": str(r.get("item_name") or ""),
                    "mapping": str(r.get("mapping") or ""),
                    "amount": fawry_payment_amount(r),
                }
                for r in item_rows
            ],
            "is_settled": bool(row.get("is_settled")),
            "erp_batch_number": row.get("erp_batch_number"),
            "currency": "EGP",
            "module_status": mod_status,
            "postable": not is_other,
            "block_reason": f"{sib_code} student — switch to {sib_code}" if is_other else None,
        })
        if not is_other:
            total_pending_amount += amount

    return {
        "connected": True,
        "source": "fawry",
        "currency": "EGP",
        "pending": pending,
        "already_synced_count": already_synced_count,
        "hidden_other_module_count": hidden_other_module_count,
        "other_workspace": sib_ws,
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


def _bm_posted_refs(db: Session, raw_refs: list[str]) -> set[str]:
    """BM references (without the prefix) already linked in A/R (active or sibling workspace)."""
    refs = [r for r in raw_refs if r]
    if not refs:
        return set()
    prefix = fawry_bridge.BM_REF_PREFIX
    linked = linked_fawry_refs(db, [fawry_bridge.bm_link_ref(r) for r in refs])
    posted = {r[len(prefix):] for r in linked}
    posted.update(_other_workspace_posted_refs(db, refs, "bm"))
    return posted


def _bm_block_reason(row: dict) -> Optional[str]:
    """Why a BM deposit can't be posted yet, or None when it can."""
    sid = str(row.get("student_id") or "").strip()
    if not sid.isdigit():
        return "No student ID"
    status = str(row.get("id_status") or "").strip()
    if status != "Valid":
        return f"Student not matched ({status or 'no ID status'})"
    cur = fawry_bridge.bm_deposit_currency(row)
    try:
        normalize_currency(cur)
    except ValueError:
        return f"Unsupported currency ({cur})"
    return None


def _preview_bm(db: Session, f: FawryPreviewFilters) -> dict:
    """BM USD deposits for Live Sync: every row is listed, but only the ones
    matched to a student can be posted (always as tuition)."""
    wanted_refs = list(dict.fromkeys(r.strip() for r in f.reference_numbers if r and r.strip()))
    rows = fawry_bridge.fetch_bm_deposits(
        start_date=f.start_date,
        end_date=f.end_date,
        limit=f.limit,
        refs=wanted_refs or None,
        student_ids=[x.strip() for x in f.student_ids if x and x.strip()] or None,
        search=f.search,
        min_amount=f.min_amount,
        max_amount=f.max_amount,
    )
    refs = [str(r.get("reference_number") or "").strip() for r in rows]
    posted = _bm_posted_refs(db, refs)
    legacy = _legacy_blocked_refs(db, rows)
    sids = {int(str(r.get("student_id")).strip()) for r in rows if str(r.get("student_id") or "").strip().isdigit()}
    directory = fawry_bridge.get_students_by_ids(sids) if sids else {}
    module_status_map, sib_ws = _classify_students_by_module(db, sids, directory)
    sib_code = sib_ws.upper()
    hidden_other_module_count = 0

    pending, already, migrated = [], [], []
    totals: dict[str, float] = {}
    unmatched_count = 0
    for row in rows:
        ref = str(row.get("reference_number") or "").strip()
        if not ref:
            continue
        if ref in legacy:
            migrated.append(ref)
            continue
        if ref in posted:
            already.append(ref)
            continue
        sid_str = str(row.get("student_id") or "").strip()
        sid = int(sid_str) if sid_str.isdigit() else None
        mod_status = module_status_map.get(sid, "unregistered") if sid is not None else "unregistered"
        if mod_status == "other":
            hidden_other_module_count += 1
            if not f.include_other_module:
                continue
        fs = directory.get(sid) if sid is not None else None
        reason = _bm_block_reason(row)
        if not reason and mod_status == "other":
            reason = f"{sib_code} student — switch to {sib_code}"
        amount = round(float(row.get("amount") or 0.0), 2)
        currency = fawry_bridge.bm_deposit_currency(row)
        if reason:
            if mod_status != "other":
                unmatched_count += 1
        else:
            totals[currency] = round(totals.get(currency, 0.0) + amount, 2)
        name = (fs.full_name if fs and fs.full_name else "") or str(
            row.get("matched_student_name") or row.get("extracted_name") or ""
        ).strip()
        pending.append({
            "reference_number": ref,
            "student_id": sid,
            "student_name": name or "—",
            "college": fs.college if fs else None,
            "payment_date": str(row.get("payment_date") or "")[:10],
            "amount": amount,
            "currency": currency,
            "bank": fawry_bridge.BM_BANK,
            "item_name": str(row.get("deposit_method") or "Deposit").strip(),
            "description": str(row.get("description") or "").strip(),
            "mapping": "Tuition",
            "items": [],
            "is_settled": True,
            "erp_batch_number": row.get("erp_batch_number"),
            "module_status": mod_status,
            "postable": reason is None,
            "block_reason": reason,
        })

    currencies = sorted(totals) or ["USD"]
    returned = set(refs)
    return {
        "connected": True,
        "source": "bm",
        "currency": currencies[0] if len(currencies) == 1 else "mixed",
        "pending": pending,
        "already_synced_count": len(already),
        "hidden_other_module_count": hidden_other_module_count,
        "other_workspace": sib_ws,
        "total_pending_amount": round(sum(totals.values()), 2),
        "total_pending_by_currency": totals,
        "unmatched_student_count": unmatched_count,
        "already_synced_refs": sorted(set(already) & set(wanted_refs)),
        "migrated_count": len(migrated),
        "migrated_refs": sorted(set(migrated) & set(wanted_refs)),
        "legacy_cutover_date": _legacy_cutover(db),
        "unmatched_refs": [r for r in wanted_refs if r not in returned],
    }


def _post_bm(db: Session, term: str, year: int, refs: list[str], username: str) -> dict:
    """Link BM deposits matched to a student as tuition payments in their own currency."""
    rows = fawry_bridge.fetch_bm_deposits_by_refs(refs, valid_only=True)
    by_ref = {str(r.get("reference_number") or "").strip(): r for r in rows}
    blocked = _bm_posted_refs(db, list(by_ref)) | _legacy_blocked_refs(db, rows)
    post_sids = {int(str(r.get("student_id")).strip()) for r in rows if str(r.get("student_id") or "").strip().isdigit()}
    post_dir = fawry_bridge.get_students_by_ids(post_sids) if post_sids else {}
    mod_map, sib_ws = _classify_students_by_module(db, post_sids, post_dir)

    to_post = []
    skipped_count = len(set(refs) - by_ref.keys())
    skipped_other = 0
    for ref, row in by_ref.items():
        if ref in blocked or _bm_block_reason(row):
            skipped_count += 1
            continue
        sid_int = int(str(row.get("student_id")).strip())
        if mod_map.get(sid_int) == "other":
            skipped_other += 1
            skipped_count += 1
            continue
        amount = round(float(row.get("amount") or 0.0), 2)
        try:
            currency = normalize_currency(fawry_bridge.bm_deposit_currency(row))
        except ValueError:
            currency = None
        if amount <= 0 or not currency:
            skipped_count += 1
            continue
        to_post.append((ref, sid_int, amount, currency, _parse_fawry_date(row.get("payment_date"))))

    if not to_post:
        if skipped_other > 0:
            raise HTTPException(
                status_code=400,
                detail=f"Selected deposit(s) belong to {sib_ws.upper()} students and cannot be posted in {workspace_expected_level()}.",
            )
        return {"posted_count": 0, "skipped_count": skipped_count, "batch_id": None,
                "total_amount": 0.0, "totals_by_currency": {}, "source": "bm"}

    fawry_bridge.assert_periods_unlocked([item[4] for item in to_post])
    batch_id = new_batch_id("BM-SYNC")
    ref_seq = next_ref_block(db, len(to_post))
    fawry_bridge.ensure_ar_student_stubs(db, {sid for _, sid, _, _, _ in to_post})
    totals: dict[str, float] = {}
    links = []
    for ref, sid, amount, currency, _ in to_post:
        links.append(PaymentLink(
            fawry_ref=fawry_bridge.bm_link_ref(ref),
            reference_no=f"PAY-{ref_seq:06d}",
            student_id=sid,
            term=term,
            academic_year=year,
            currency=currency,
            batch_id=batch_id,
            created_by=username,
        ))
        ref_seq += 1
        totals[currency] = round(totals.get(currency, 0.0) + amount, 2)

    db.add_all(links)
    summary = ", ".join(f"{v:,.2f} {k}" for k, v in sorted(totals.items()))
    write_audit(db, username, "SYNC_BM_DEPOSITS", batch_id,
                f"Posted {len(to_post)} BM deposit(s) as tuition, total={summary} (linked, not copied)")
    db.commit()
    return {
        "posted_count": len(to_post),
        "auto_other_fees_count": 0,
        "skipped_count": skipped_count,
        "batch_id": batch_id,
        "total_amount": round(sum(totals.values()), 2),
        "totals_by_currency": totals,
        "source": "bm",
    }


class FawrySyncPostRequest(BaseModel):
    source: Literal["fawry", "bm"] = "fawry"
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
        raise HTTPException(status_code=400, detail="Select at least one payment to post.")
    if req.source == "bm":
        return _post_bm(db, req.term, req.year, refs, current_user.username)

    fawry_rows = fawry_bridge.fetch_fawry_payments_by_refs(refs)
    if not fawry_rows:
        raise HTTPException(status_code=404, detail="No valid paid Fawry transactions matched the selected references.")

    try:
        currency = normalize_currency(req.currency)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    posted_refs = _already_posted_refs(db, refs) | _legacy_blocked_refs(db, fawry_rows)

    # One Fawry payment (reference) can hold several items, each its own row. It is
    # linked once, for the total of its items.
    by_ref = group_fawry_rows(fawry_rows)
    post_sids = {
        int(str(item_rows[0].get("student_id") or "").strip())
        for item_rows in by_ref.values()
        if str(item_rows[0].get("student_id") or "").strip().isdigit()
    }
    post_dir = fawry_bridge.get_students_by_ids(post_sids) if post_sids else {}
    mod_map, sib_ws = _classify_students_by_module(db, post_sids, post_dir)

    to_post = []
    skipped_count = len(set(refs) - by_ref.keys())
    skipped_other = 0
    for ref, item_rows in by_ref.items():
        row = item_rows[0]
        if ref in posted_refs:
            skipped_count += 1
            continue
        sid_str = str(row.get("student_id") or "").strip()
        if not sid_str.isdigit():
            skipped_count += 1
            continue
        sid_int = int(sid_str)
        if mod_map.get(sid_int) == "other":
            skipped_other += 1
            skipped_count += 1
            continue
        amount = fawry_reference_amount(item_rows)
        if amount <= 0:
            skipped_count += 1
            continue
        to_post.append((item_rows, ref, sid_int, amount, _parse_fawry_date(row.get("payment_date"))))

    if not to_post:
        if skipped_other > 0:
            raise HTTPException(
                status_code=400,
                detail=f"Selected payment(s) belong to {sib_ws.upper()} students and cannot be posted in {workspace_expected_level()}.",
            )
        return {
            "posted_count": 0,
            "skipped_count": skipped_count,
            "batch_id": None,
            "total_amount": 0.0,
        }

    # Respect Fawry Query closed accounting periods
    fawry_bridge.assert_periods_unlocked([item[4] for item in to_post])

    # Every Other Fees item gets its own matching fee invoice (its item name and price).
    def _fee_items(item_rows):
        return [r for r in item_rows if is_other_fees_mapping(r.get("mapping")) and fawry_payment_amount(r) > 0]

    auto_fee_count = sum(len(_fee_items(item_rows)) for item_rows, *_ in to_post)
    batch_id = new_batch_id("FAWRY-SYNC")
    start_ref = next_ref_block(db, len(to_post) + auto_fee_count)
    ref_seq = start_ref

    fee_txns = []
    links = []
    total_amount = 0.0
    fawry_bridge.ensure_ar_student_stubs(db, {sid for _, _, sid, _, _ in to_post})
    for item_rows, ref, sid, amount, entry_dt in to_post:
        fee_refs = []
        for fee_row in _fee_items(item_rows):
            # The matching fee CHARGE is A/R data, so it stays a ledger row.
            fee_ref = f"FEE-{ref_seq:06d}"
            fee_refs.append(fee_ref)
            item_name = str(fee_row.get("item_name") or "").strip()
            fee_txns.append(
                Transaction(
                    reference_no=fee_ref,
                    batch_id=batch_id,
                    student_id=sid,
                    transaction_type="Other Fees",
                    description=item_name or "Other Fees",
                    hours_change=0.0,
                    debit=fawry_payment_amount(fee_row),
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
                fee_invoice_ref=", ".join(fee_refs) or None,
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
    note_transaction_years(fee_txns)

    return {
        "posted_count": len(to_post),
        "auto_other_fees_count": auto_fee_count,
        "skipped_count": skipped_count,
        "batch_id": batch_id,
        "total_amount": round(total_amount, 2),
    }
