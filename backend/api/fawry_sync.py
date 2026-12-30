from datetime import date
import json
import logging
import threading
import time
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from api.auth import get_current_user, require_accountant, require_editor
import fawry_bridge
from helpers import (
    bulk_insert_transactions,
    get_active_academic_period,
    get_semester_rank,
    is_other_fees_mapping,
    new_batch_id,
    normalize_currency,
)
from linked_payments import (
    fawry_item_names,
    fawry_mappings,
    fawry_payment_amount,
    fawry_reference_amount,
    group_fawry_rows,
    linked_fawry_refs,
    query_links,
    resolve_links,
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
    round_money,
    write_audit,
)
from workspace_guard import (
    find_students_in_other_workspace,
    master_program_level,
    is_strict_workspace_mode,
    other_workspace,
    workspace_expected_level,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_INBOX_CACHE_LOCK = threading.Lock()
_INBOX_COMPUTE_LOCKS: dict[str, threading.Lock] = {}
_INBOX_CACHE: dict[str, tuple[float, dict]] = {}
_INBOX_CACHE_TTL_SECONDS = 180.0


def invalidate_inbox_cache(workspace: Optional[str] = None) -> None:
    """Clear cached unposted inbox counters (clears all workspaces because
    cross-workspace ref checks couple PG & UG counts)."""
    with _INBOX_CACHE_LOCK:
        if workspace is None or True:
            _INBOX_CACHE.clear()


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
            logger.warning("Skipped cross-workspace %s check in %s: %s", source, other_ws, exc)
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
        from read_cache import get_or_compute
        migrated_list = get_or_compute(
            get_current_workspace(),
            "pgmig_student_ids",
            300.0,
            lambda: [
                int(r[0])
                for r in db.query(Transaction.student_id)
                .filter(Transaction.student_id.isnot(None), Transaction.batch_id.like(f"{LEGACY_BATCH_PREFIX}%"))
                .distinct()
                .all()
            ],
        )
        migrated_all = set(migrated_list)
        blocked.update(ref for ref, sid in early.items() if sid in migrated_all)
    return blocked


ACTIVE_TERM_BANKS_KEY = "FAWRY_ACTIVE_TERM_BANKS"
DEFAULT_ACTIVE_TERM_BANKS = ["ADIB64"]


def _norm_bank_token(raw: Optional[str]) -> str:
    return "".join(ch for ch in str(raw or "").lower() if ch.isalnum())


def get_active_term_banks(db: Session) -> list[str]:
    """Return configured bank identifiers whose online integration payments settle
    the current active year & term first (default ['ADIB64'])."""
    row = db.query(SystemConfig).filter(SystemConfig.key == ACTIVE_TERM_BANKS_KEY).first()
    if row and row.value:
        raw = str(row.value).strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                cleaned = [str(x).strip() for x in parsed if str(x).strip()]
                if cleaned:
                    return cleaned
        except ValueError:
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            if parts:
                return parts
    return list(DEFAULT_ACTIVE_TERM_BANKS)


def is_active_term_first_bank(bank: Optional[str], active_banks: list[str]) -> bool:
    norm_bank = _norm_bank_token(bank)
    if not norm_bank:
        return False
    for token in active_banks:
        nt = _norm_bank_token(token)
        if nt and (nt == norm_bank or nt in norm_bank or norm_bank in nt):
            return True
    return False


class AllocationConfigUpdate(BaseModel):
    active_term_banks: list[str] = Field(min_length=1, max_length=50)


def _load_student_semester_balances(
    db: Session,
    student_ids: set[int],
) -> tuple[dict[tuple[int, str], dict[tuple[str, int], float]], dict[tuple[int, str], tuple[str, int]]]:
    """Build mutable {(sid, currency): {(term, year): open_balance}} and
    {(sid, currency): latest (term, year)} from A/R transactions + existing PaymentLinks."""
    ids = sorted({int(s) for s in student_ids if s is not None})
    balances: dict[tuple[int, str], dict[tuple[str, int], float]] = {}
    latest_sem: dict[tuple[int, str], tuple[str, int]] = {}
    if not ids:
        return balances, latest_sem

    def _note_latest(key: tuple[int, str], sem: tuple[str, int]) -> None:
        cur_best = latest_sem.get(key)
        if cur_best is None or get_semester_rank(sem[0], sem[1]) > get_semester_rank(cur_best[0], cur_best[1]):
            latest_sem[key] = sem

    sql = text("""
        SELECT
            student_id,
            UPPER(COALESCE(NULLIF(TRIM(currency), ''), 'EGP')) AS cur,
            term,
            academic_year,
            COALESCE(SUM(debit - credit), 0.0) AS net_bal
        FROM transactions
        WHERE student_id IN :ids
        GROUP BY student_id, UPPER(COALESCE(NULLIF(TRIM(currency), ''), 'EGP')), term, academic_year
    """).bindparams(bindparam("ids", expanding=True))

    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in db.execute(sql, {"ids": chunk}).mappings().all():
            sid = int(r["student_id"])
            cur = str(r["cur"] or "EGP").upper()
            sem = (str(r["term"] or "").strip(), int(r["academic_year"] or 0))
            if not sem[0] or sem[1] <= 0:
                continue
            key = (sid, cur)
            balances.setdefault(key, {})[sem] = round_money(
                balances.get(key, {}).get(sem, 0.0) + float(r["net_bal"] or 0.0)
            )
            _note_latest(key, sem)

    links = query_links(db, student_ids=ids)
    if links:
        try:
            resolved = resolve_links(links)
        except Exception as exc:
            logger.warning("Skipping live link read while computing allocation balances: %s", exc)
            resolved = []
        for lp in resolved:
            sem = (str(lp.term or "").strip(), int(lp.academic_year or 0))
            if not sem[0] or sem[1] <= 0:
                continue
            key = (int(lp.student_id), str(lp.currency or "EGP").upper())
            amt = float(lp.credit or 0.0) - float(lp.debit or 0.0)
            sem_map = balances.setdefault(key, {})
            sem_map[sem] = round_money(sem_map.get(sem, 0.0) - amt)
            _note_latest(key, sem)

    return balances, latest_sem


def _allocate_payment(
    *,
    student_id: int,
    currency: str,
    bank: str,
    tuition_amount: float,
    other_fees_amount: float,
    open_balances: dict[tuple[int, str], dict[tuple[str, int], float]],
    latest_sem_map: dict[tuple[int, str], tuple[str, int]],
    active_term: str,
    active_tx_year: int,
    active_banks: list[str],
    fallback_term: str,
    fallback_year: int,
) -> dict:
    """Allocate a payment across unsettled semesters according to the bank rule:
      - Integration/active banks (e.g. ADIB64, future Banque Misr): active semester first,
        then previous unsettled semesters (oldest first), excess back to active semester.
      - Other/post-semester banks (e.g. ADCB136): oldest unsettled semester first, then more
        recent semesters, excess to latest active/invoiced semester (or fallback).
      - Other Fees items (and their payment slice) always settle with their payment date
        into the current active term & year.
    Mutates open_balances[(student_id, currency)] sequentially within the batch."""
    active_first = is_active_term_first_bank(bank, active_banks)
    active_key = (active_term, int(active_tx_year))
    active_rank = get_semester_rank(active_key[0], active_key[1])
    key = (int(student_id), currency.upper())
    stu_bals = open_balances.setdefault(key, {})

    unsettled = [(sem, round_money(bal)) for sem, bal in stu_bals.items() if bal > 0.01]
    if active_first:
        active_open = [item for item in unsettled if item[0] == active_key]
        prior_open = sorted(
            [item for item in unsettled if get_semester_rank(item[0][0], item[0][1]) < active_rank],
            key=lambda x: get_semester_rank(x[0][0], x[0][1]),
        )
        future_open = sorted(
            [item for item in unsettled if item[0] != active_key and get_semester_rank(item[0][0], item[0][1]) >= active_rank],
            key=lambda x: get_semester_rank(x[0][0], x[0][1]),
        )
        ordered = active_open + prior_open + future_open
    else:
        ordered = sorted(unsettled, key=lambda x: get_semester_rank(x[0][0], x[0][1]))

    tuition_slices: list[tuple[tuple[str, int], float]] = []
    remaining = round_money(max(0.0, tuition_amount))
    for sem, open_bal in ordered:
        if remaining <= 0.01:
            break
        take = round_money(min(remaining, open_bal))
        if take > 0.005:
            tuition_slices.append((sem, take))
            stu_bals[sem] = round_money(open_bal - take)
            remaining = round_money(remaining - take)

    if remaining > 0.005:
        overflow_sem = (
            active_key
            if active_first
            else (latest_sem_map.get(key) or (fallback_term, int(fallback_year)))
        )
        tuition_slices.append((overflow_sem, remaining))
        stu_bals[overflow_sem] = round_money(stu_bals.get(overflow_sem, 0.0) - remaining)

    other_fees_target = active_key

    combined: dict[tuple[str, int], float] = {}
    for sem, amt in tuition_slices:
        combined[sem] = round_money(combined.get(sem, 0.0) + amt)
    if other_fees_amount > 0.005:
        combined[other_fees_target] = round_money(combined.get(other_fees_target, 0.0) + other_fees_amount)

    alloc_list = [
        {"term": sem[0], "academic_year": int(sem[1]), "amount": round_money(amt)}
        for sem, amt in combined.items()
        if amt > 0.005
    ]
    if not alloc_list:
        alloc_list = [
            {"term": other_fees_target[0], "academic_year": int(other_fees_target[1]), "amount": round_money(tuition_amount + other_fees_amount)}
        ]

    return {
        "allocation_rule": "active_first" if active_first else "oldest_first",
        "allocations": alloc_list,
        "other_fees_term": other_fees_target,
    }


def _fee_items_for_rows(item_rows: list[dict]) -> list[dict]:
    return [r for r in item_rows if is_other_fees_mapping(r.get("mapping")) and fawry_payment_amount(r) > 0]


@router.get("/status")
def get_fawry_sync_status(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    period = get_active_academic_period(db)
    active_banks = get_active_term_banks(db)
    connected = fawry_bridge.is_fawry_connected()
    if not connected:
        return {
            "connected": False,
            "closed_periods": [],
            "student_master_count": 0,
            "active_term_banks": active_banks,
            "active_term": period["term"],
            "active_academic_year": period["academic_year"],
            "active_tx_year": period["tx_year"],
        }
    return {
        "connected": True,
        "closed_periods": fawry_bridge.get_closed_periods(),
        "student_master_count": fawry_bridge.get_student_master_count(),
        "active_term_banks": active_banks,
        "active_term": period["term"],
        "active_academic_year": period["academic_year"],
        "active_tx_year": period["tx_year"],
    }


def _compute_inbox_summary(db: Session) -> dict:
    """Count unposted postable Fawry Tuition payments & BM deposits for this workspace."""
    ws = get_current_workspace()
    if not fawry_bridge.is_fawry_connected():
        return {
            "connected": False,
            "workspace": ws,
            "fawry_count": 0,
            "bm_count": 0,
            "total_count": 0,
            "fawry_amount_egp": 0.0,
            "bm_amounts": {},
        }

    now = time.monotonic()
    with _INBOX_CACHE_LOCK:
        cached = _INBOX_CACHE.get(ws)
        if cached and (now - cached[0]) < _INBOX_CACHE_TTL_SECONDS:
            return dict(cached[1])
        compute_lock = _INBOX_COMPUTE_LOCKS.get(ws)
        if compute_lock is None:
            compute_lock = threading.Lock()
            _INBOX_COMPUTE_LOCKS[ws] = compute_lock

    with compute_lock:
        now = time.monotonic()
        with _INBOX_CACHE_LOCK:
            cached = _INBOX_CACHE.get(ws)
            if cached and (now - cached[0]) < _INBOX_CACHE_TTL_SECONDS:
                return dict(cached[1])
        return _compute_inbox_summary_uncached(db, ws)


def _compute_inbox_summary_uncached(db: Session, ws: str) -> dict:

    bm_future = in_background(fawry_bridge.fetch_bm_deposits, limit=2000)
    fawry_rows = fawry_bridge.fetch_fawry_payments(settled_only=True, mapping="Tuition", limit=2000)
    bm_rows = bm_future.result()

    by_ref = group_fawry_rows(fawry_rows)
    fawry_refs = list(by_ref)
    posted_fawry = _already_posted_refs(db, fawry_refs)
    legacy_fawry = _legacy_blocked_refs(db, fawry_rows)

    bm_refs = [str(r.get("reference_number") or "").strip() for r in bm_rows if str(r.get("reference_number") or "").strip()]
    posted_bm = _bm_posted_refs(db, bm_refs)
    legacy_bm = _legacy_blocked_refs(db, bm_rows)

    candidate_sids: set[int] = set()
    fawry_candidates: list[tuple[str, int, float]] = []
    for ref, rows in by_ref.items():
        if ref in posted_fawry or ref in legacy_fawry:
            continue
        sid_str = str(rows[0].get("student_id") or "").strip()
        if not sid_str.isdigit():
            continue
        amount = fawry_reference_amount(rows)
        if amount <= 0:
            continue
        sid_int = int(sid_str)
        candidate_sids.add(sid_int)
        fawry_candidates.append((ref, sid_int, amount))

    bm_candidates: list[tuple[str, int, float, str]] = []
    for row in bm_rows:
        ref = str(row.get("reference_number") or "").strip()
        if not ref or ref in posted_bm or ref in legacy_bm or _bm_block_reason(row):
            continue
        sid_str = str(row.get("student_id") or "").strip()
        if not sid_str.isdigit():
            continue
        amount = round(float(row.get("amount") or 0.0), 2)
        if amount <= 0:
            continue
        cur = normalize_currency(fawry_bridge.bm_deposit_currency(row))
        sid_int = int(sid_str)
        candidate_sids.add(sid_int)
        bm_candidates.append((ref, sid_int, amount, cur))

    directory = fawry_bridge.get_students_by_ids(candidate_sids) if candidate_sids else {}
    mod_map, _ = _classify_students_by_module(db, candidate_sids, directory)

    fawry_count = 0
    fawry_amount_egp = 0.0
    for _ref, sid, amt in fawry_candidates:
        if mod_map.get(sid) == "other":
            continue
        fawry_count += 1
        fawry_amount_egp += amt

    bm_count = 0
    bm_amounts: dict[str, float] = {}
    for _ref, sid, amt, cur in bm_candidates:
        if mod_map.get(sid) == "other":
            continue
        bm_count += 1
        bm_amounts[cur] = round(bm_amounts.get(cur, 0.0) + amt, 2)

    summary = {
        "connected": True,
        "workspace": ws,
        "fawry_count": fawry_count,
        "bm_count": bm_count,
        "total_count": fawry_count + bm_count,
        "fawry_amount_egp": round(fawry_amount_egp, 2),
        "bm_amounts": bm_amounts,
    }
    with _INBOX_CACHE_LOCK:
        _INBOX_CACHE[ws] = (time.monotonic(), dict(summary))
    return summary


@router.get("/inbox-summary")
def get_fawry_inbox_summary(current_user=Depends(require_editor), db: Session = Depends(get_db)):
    return _compute_inbox_summary(db)


@router.put("/allocation-config")
def update_fawry_allocation_config(
    payload: AllocationConfigUpdate,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    cleaned: list[str] = []
    seen_norms: set[str] = set()
    for b in payload.active_term_banks:
        label = str(b or "").strip()
        norm = _norm_bank_token(label)
        if label and norm and norm not in seen_norms:
            seen_norms.add(norm)
            cleaned.append(label)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Provide at least one active-term integration bank (e.g. ADIB64).")

    val = json.dumps(cleaned)

    def _upsert(sess: Session) -> None:
        row = sess.query(SystemConfig).filter(SystemConfig.key == ACTIVE_TERM_BANKS_KEY).first()
        if row:
            row.value = val
        else:
            sess.add(SystemConfig(key=ACTIVE_TERM_BANKS_KEY, value=val))
        write_audit(sess, current_user.username, "SET_FAWRY_ALLOCATION_BANKS", ACTIVE_TERM_BANKS_KEY, ", ".join(cleaned))

    _upsert(db)
    db.commit()

    current_bind = None
    try:
        current_bind = db.get_bind()
    except Exception:
        pass
    for ws in get_configured_workspaces():
        eng = get_engine(ws)
        if eng is None or eng is current_bind:
            continue
        try:
            with open_workspace_session(ws) as other_db:
                _upsert(other_db)
                other_db.commit()
        except Exception as exc:
            logger.warning("Failed to sync %s to %s: %s", ACTIVE_TERM_BANKS_KEY, ws, exc)

    return {"active_term_banks": cleaned}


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
            prog_lvl = master_program_level(fs)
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
        other_fees_amt = round_money(sum(fawry_payment_amount(fr) for fr in _fee_items_for_rows(item_rows)))
        tuition_amt = round_money(max(0.0, amount - other_fees_amt))
        pending.append({
            "reference_number": ref,
            "student_id": sid,
            "student_name": fs.full_name if fs and fs.full_name else f"Student {sid}",
            "college": fs.college if fs else None,
            "payment_date": str(row.get("payment_date") or "")[:10],
            "amount": amount,
            "tuition_amount": tuition_amt,
            "other_fees_amount": other_fees_amt,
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
            "allocation_rule": None,
            "allocations": [],
        })
        if not is_other:
            total_pending_amount += amount

    period = get_active_academic_period(db)
    active_banks = get_active_term_banks(db)
    postable_sids = {int(p["student_id"]) for p in pending if p.get("postable") and p.get("student_id") is not None}
    open_balances, latest_sem_map = _load_student_semester_balances(db, postable_sids)
    # Preview chronological order so sequential payments for the same student don't overlap
    chron_items = sorted(
        [p for p in pending if p.get("postable") and p.get("student_id") is not None],
        key=lambda p: (str(p.get("payment_date") or "9999-99-99"), str(p.get("reference_number") or "")),
    )
    for item in chron_items:
        alloc = _allocate_payment(
            student_id=int(item["student_id"]),
            currency=str(item.get("currency") or "EGP"),
            bank=str(item.get("bank") or ""),
            tuition_amount=float(item.get("tuition_amount") or 0.0),
            other_fees_amount=float(item.get("other_fees_amount") or 0.0),
            open_balances=open_balances,
            latest_sem_map=latest_sem_map,
            active_term=period["term"],
            active_tx_year=period["tx_year"],
            active_banks=active_banks,
            fallback_term=period["term"],
            fallback_year=period["tx_year"],
        )
        item["allocation_rule"] = alloc["allocation_rule"]
        item["allocations"] = alloc["allocations"]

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
        "active_term_banks": active_banks,
        "active_term": period["term"],
        "active_academic_year": period["academic_year"],
        "active_tx_year": period["tx_year"],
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
            "allocation_rule": None,
            "allocations": [],
        })

    period = get_active_academic_period(db)
    active_banks = get_active_term_banks(db)
    postable_sids = {int(p["student_id"]) for p in pending if p.get("postable") and p.get("student_id") is not None}
    open_balances, latest_sem_map = _load_student_semester_balances(db, postable_sids)
    chron_items = sorted(
        [p for p in pending if p.get("postable") and p.get("student_id") is not None],
        key=lambda p: (str(p.get("payment_date") or "9999-99-99"), str(p.get("reference_number") or "")),
    )
    for item in chron_items:
        alloc = _allocate_payment(
            student_id=int(item["student_id"]),
            currency=str(item.get("currency") or "USD"),
            bank=str(item.get("bank") or fawry_bridge.BM_BANK),
            tuition_amount=float(item.get("amount") or 0.0),
            other_fees_amount=0.0,
            open_balances=open_balances,
            latest_sem_map=latest_sem_map,
            active_term=period["term"],
            active_tx_year=period["tx_year"],
            active_banks=active_banks,
            fallback_term=period["term"],
            fallback_year=period["tx_year"],
        )
        item["allocation_rule"] = alloc["allocation_rule"]
        item["allocations"] = alloc["allocations"]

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
        "active_term_banks": active_banks,
        "active_term": period["term"],
        "active_academic_year": period["academic_year"],
        "active_tx_year": period["tx_year"],
    }


def _post_bm(
    db: Session,
    term: str,
    year: int,
    refs: list[str],
    username: str,
    allocation_mode: Literal["auto", "manual"] = "manual",
) -> dict:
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
                "total_amount": 0.0, "totals_by_currency": {}, "source": "bm",
                "allocation_mode": allocation_mode, "split_count": 0}

    fawry_bridge.assert_periods_unlocked([item[4] for item in to_post])
    batch_id = new_batch_id("BM-SYNC")
    ref_seq = next_ref_block(db, len(to_post))
    fawry_bridge.ensure_ar_student_stubs(db, {sid for _, sid, _, _, _ in to_post})

    use_auto = allocation_mode == "auto"
    if use_auto:
        period = get_active_academic_period(db)
        active_banks = get_active_term_banks(db)
        open_balances, latest_sem_map = _load_student_semester_balances(db, {sid for _, sid, _, _, _ in to_post})
        to_post.sort(key=lambda item: (item[4], item[0]))

    totals: dict[str, float] = {}
    links = []
    split_count = 0
    for ref, sid, amount, currency, _ in to_post:
        alloc_json = None
        link_term = term
        link_year = year
        if use_auto:
            alloc = _allocate_payment(
                student_id=sid,
                currency=currency,
                bank=fawry_bridge.BM_BANK,
                tuition_amount=amount,
                other_fees_amount=0.0,
                open_balances=open_balances,
                latest_sem_map=latest_sem_map,
                active_term=period["term"],
                active_tx_year=period["tx_year"],
                active_banks=active_banks,
                fallback_term=term,
                fallback_year=year,
            )
            slices = alloc["allocations"]
            link_term = slices[0]["term"]
            link_year = int(slices[0]["academic_year"])
            if len(slices) > 1:
                alloc_json = json.dumps(slices)
                split_count += 1

        links.append(PaymentLink(
            fawry_ref=fawry_bridge.bm_link_ref(ref),
            reference_no=f"PAY-{ref_seq:06d}",
            student_id=sid,
            term=link_term,
            academic_year=link_year,
            currency=currency,
            allocations_json=alloc_json,
            batch_id=batch_id,
            created_by=username,
        ))
        ref_seq += 1
        totals[currency] = round(totals.get(currency, 0.0) + amount, 2)

    db.add_all(links)
    summary = ", ".join(f"{v:,.2f} {k}" for k, v in sorted(totals.items()))
    write_audit(db, username, "SYNC_BM_DEPOSITS", batch_id,
                f"Posted {len(to_post)} BM deposit(s) as tuition [{allocation_mode}], total={summary} (linked, not copied)")
    db.commit()
    invalidate_inbox_cache()
    return {
        "posted_count": len(to_post),
        "auto_other_fees_count": 0,
        "skipped_count": skipped_count,
        "batch_id": batch_id,
        "total_amount": round(sum(totals.values()), 2),
        "totals_by_currency": totals,
        "source": "bm",
        "allocation_mode": allocation_mode,
        "split_count": split_count,
    }


class FawrySyncPostRequest(BaseModel):
    source: Literal["fawry", "bm"] = "fawry"
    term: str
    year: int
    reference_numbers: list[str]
    # Fawry collects EGP; set USD only for payments that were really in dollars.
    currency: str = "EGP"
    allocation_mode: Literal["auto", "manual"] = "manual"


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
        return _post_bm(db, req.term, req.year, refs, current_user.username, allocation_mode=req.allocation_mode)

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
            "allocation_mode": req.allocation_mode,
            "split_count": 0,
        }

    # Respect Fawry Query closed accounting periods
    fawry_bridge.assert_periods_unlocked([item[4] for item in to_post])

    use_auto = req.allocation_mode == "auto"
    if use_auto:
        period = get_active_academic_period(db)
        active_banks = get_active_term_banks(db)
        open_balances, latest_sem_map = _load_student_semester_balances(db, {item[2] for item in to_post})
        to_post.sort(key=lambda item: (item[4], item[1]))

    auto_fee_count = sum(len(_fee_items_for_rows(item_rows)) for item_rows, *_ in to_post)
    batch_id = new_batch_id("FAWRY-SYNC")
    start_ref = next_ref_block(db, len(to_post) + auto_fee_count)
    ref_seq = start_ref

    fee_txns = []
    links = []
    total_amount = 0.0
    split_count = 0
    fawry_bridge.ensure_ar_student_stubs(db, {sid for _, _, sid, _, _ in to_post})
    for item_rows, ref, sid, amount, entry_dt in to_post:
        fee_rows = _fee_items_for_rows(item_rows)
        other_fees_amt = round_money(sum(fawry_payment_amount(fr) for fr in fee_rows))
        tuition_amt = round_money(max(0.0, amount - other_fees_amt))
        bank_name = str(item_rows[0].get("bank") or "Fawry")

        link_term = req.term
        link_year = req.year
        fee_term = req.term
        fee_year = req.year
        alloc_json = None

        if use_auto:
            alloc = _allocate_payment(
                student_id=sid,
                currency=currency,
                bank=bank_name,
                tuition_amount=tuition_amt,
                other_fees_amount=other_fees_amt,
                open_balances=open_balances,
                latest_sem_map=latest_sem_map,
                active_term=period["term"],
                active_tx_year=period["tx_year"],
                active_banks=active_banks,
                fallback_term=req.term,
                fallback_year=req.year,
            )
            slices = alloc["allocations"]
            link_term = slices[0]["term"]
            link_year = int(slices[0]["academic_year"])
            fee_term, fee_year = alloc["other_fees_term"]
            if len(slices) > 1:
                alloc_json = json.dumps(slices)
                split_count += 1

        fee_refs = []
        for fee_row in fee_rows:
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
                    term=fee_term,
                    academic_year=fee_year,
                )
            )
            ref_seq += 1

        # The payment itself stays in Fawry; A/R only records term/year/currency (+ optional split slices).
        links.append(
            PaymentLink(
                fawry_ref=ref,
                reference_no=f"PAY-{ref_seq:06d}",
                student_id=sid,
                term=link_term,
                academic_year=link_year,
                currency=currency,
                fee_invoice_ref=", ".join(fee_refs) or None,
                allocations_json=alloc_json,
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
            f"Posted {len(to_post)} Fawry payment(s) [{req.allocation_mode}"
            + (f", {split_count} split" if split_count else "")
            + "]"
            + (f" and {auto_fee_count} auto Other Fees invoice(s)" if auto_fee_count else "")
            + f", total={total_amount:,.2f} {currency} (linked, not copied)"
        ),
    )
    db.commit()
    note_transaction_years(fee_txns)
    invalidate_inbox_cache()

    return {
        "posted_count": len(to_post),
        "auto_other_fees_count": auto_fee_count,
        "skipped_count": skipped_count,
        "batch_id": batch_id,
        "total_amount": round(total_amount, 2),
        "allocation_mode": req.allocation_mode,
        "split_count": split_count,
    }
