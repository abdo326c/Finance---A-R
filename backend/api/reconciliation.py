import hmac
import io
import json
import datetime
import logging
import os
import pandas as pd
import polars as pl
from typing import List, Optional, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Header, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, case, and_

from models import get_db, Student, Transaction, write_audit, next_ref_block, DisputeLog, PaymentLink, SystemConfig, get_current_workspace
from api.auth import get_current_user, require_editor
import fawry_bridge
from workspace_guard import assert_students_in_workspace
from helpers import normalize_currency
from linked_payments import get_linked_payments
from concurrency import in_background
import fawry_daily_check
import notifications
from security import read_upload_bounded

logger = logging.getLogger(__name__)

router = APIRouter()

def map_term_name(term):
    t = str(term).strip().upper()
    if "SPRING" in t or "SPRG" in t:
        return "SPRG"
    if "FALL" in t:
        return "FALL"
    if "SUMMER" in t or "SUMR" in t:
        return "SUMR"
    return t

def _pandas_to_polars(df: pd.DataFrame) -> pl.DataFrame:
    """pl.from_pandas needs pyarrow for text columns, and pyarrow isn't installed
    (it isn't in requirements.txt). Build the frame column by column instead:
    numbers as floats, everything else as text."""
    cols = []
    for c in df.columns:
        s = df[c]
        name = str(c)
        if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s):
            cols.append(pl.Series(name, pd.to_numeric(s, errors="coerce").astype("float64").tolist(), dtype=pl.Float64))
        else:
            cols.append(pl.Series(name, [None if pd.isna(v) else str(v) for v in s.tolist()], dtype=pl.String))
    return pl.DataFrame(cols)


@router.post("/analyze")
def analyze_reconciliation(
    file: UploadFile = File(...),
    target_term: str = Form(...),
    target_year: int = Form(...),
    recon_mode: str = Form(...),
    cohort_scope: str = Form(...),
    pay_cutoff: Optional[str] = Form(None),
    enable_charge_date: bool = Form(False),
    charge_cutoff: Optional[str] = Form(None),
    id_col: str = Form(...),
    fname_col: str = Form(...),
    lname_col: str = Form(...),
    type_col: str = Form(...),
    amount_col: str = Form(...),
    date_col: str = Form(...),
    desc_col: str = Form(...),
    code_col: str = Form(...),
    term_col: str = Form(...),
    year_col: str = Form(...),
    currency: str = Form("EGP"),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        target_currency = normalize_currency(currency) or "EGP"
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    content = read_upload_bounded(file, max_bytes=25 * 1024 * 1024, allowed_exts=(".csv", ".xlsx", ".xls"))
    try:
        if (file.filename or "").lower().endswith(".csv"):
            df_ext = None
            for enc in ['utf-8', 'utf-8-sig', 'windows-1256', 'cp1252', 'latin1', 'iso-8859-1']:
                try:
                    df_ext = pd.read_csv(io.BytesIO(content), encoding=enc)
                    break
                except Exception:
                    continue
            if df_ext is None:
                df_ext = pd.read_csv(io.BytesIO(content))
        else:
            df_ext = pd.read_excel(io.BytesIO(content))
    except Exception:
        logger.warning("Failed to parse reconciliation upload")
        raise HTTPException(status_code=400, detail="Failed to parse uploaded file.")

    df_pl = _pandas_to_polars(df_ext)
    
    # Ensure proper types
    df_pl = df_pl.with_columns([
        pl.col(id_col).cast(pl.String).str.replace(".0", "", literal=True).str.strip_chars(),
        pl.col(amount_col).cast(pl.Float64, strict=False).fill_null(0.0),
        pl.col(type_col).cast(pl.String).str.to_uppercase().str.strip_chars()
    ])
    
    target_pc_term = map_term_name(target_term)

    charges_discounts_mask = (
        (pl.col(type_col).is_in(['C', 'D'])) &
        (pl.col(term_col).cast(pl.String).map_elements(map_term_name, return_dtype=pl.String) == target_pc_term) &
        (pl.col(year_col).cast(pl.String).str.contains(str(target_year)))
    )
    
    if enable_charge_date and charge_cutoff:
        try:
            cutoff_date = datetime.datetime.strptime(charge_cutoff, "%Y-%m-%d").date()
            df_pl = df_pl.with_columns(pl.col(date_col).cast(pl.Datetime, strict=False).cast(pl.Date, strict=False))
            charges_discounts_mask = charges_discounts_mask & (pl.col(date_col) >= cutoff_date)
        except:
            pass

    payments_mask = (pl.col(type_col) == 'R')
    if pay_cutoff:
        try:
            cutoff_date = datetime.datetime.strptime(pay_cutoff, "%Y-%m-%d").date()
            df_pl = df_pl.with_columns(pl.col(date_col).cast(pl.Datetime, strict=False).cast(pl.Date, strict=False))
            payments_mask = payments_mask & (pl.col(date_col) >= cutoff_date)
        except:
            pass

    df_charges_discounts = df_pl.filter(charges_discounts_mask)
    df_payments = df_pl.filter(payments_mask)
    df_filtered = pl.concat([df_charges_discounts, df_payments], how="vertical")

    if df_filtered.is_empty():
        return {"matched": [], "mismatched": [], "missing_local": [], "missing_ext": [], "currency": target_currency, "message": "No matching records"}

    ext_students = {}
    for row in df_filtered.iter_rows(named=True):
        sid = str(row[id_col])
        tx_type = row[type_col]
        amt = float(row[amount_col])
        
        f_name = str(row.get(fname_col, "")) if fname_col in row and row[fname_col] is not None else ""
        l_name = str(row.get(lname_col, "")) if lname_col in row and row[lname_col] is not None else ""
        full_name = f"{f_name} {l_name}".replace("  ", " ").strip()
        
        code_val = str(row[code_col]) if code_col in row and row[code_col] is not None else ""
        desc_val = str(row[desc_col]) if desc_col in row and row[desc_col] is not None else ""
        tx_date = row[date_col]
        
        if sid not in ext_students:
            ext_students[sid] = {
                "name": full_name or f"Student {sid}",
                "charges": 0.0, "discounts": 0.0, "payments": 0.0,
                "transactions": []
            }
        
        ext_students[sid]["transactions"].append({
            "type": tx_type, "amount": amt, "code": code_val, "desc": desc_val, "date": str(tx_date)
        })

        if tx_type == 'C':
            ext_students[sid]["charges"] += amt
        elif tx_type == 'D':
            ext_students[sid]["discounts"] += amt
        elif tx_type == 'R':
            ext_students[sid]["payments"] += amt

    for sid, details in ext_students.items():
        details["net_balance"] = details["charges"] - details["discounts"] - details["payments"]

    # Look up only the students in the export (not every student in A/R and Fawry).
    ext_ids = sorted({int(s) for s in ext_students if str(s).isdigit()})
    fawry_future = in_background(fawry_bridge.get_students_by_ids, ext_ids)
    local_ext_ids: set[int] = set()
    for i in range(0, len(ext_ids), 500):
        local_ext_ids.update(r[0] for r in db.query(Student.id).filter(Student.id.in_(ext_ids[i:i + 500])).all())
    fawry_dir = dict(fawry_future.result())
    local_active_student_ids = {str(sid) for sid in local_ext_ids} | {str(sid) for sid in fawry_dir.keys()}
    
    is_local_only = "Active Local Student" in cohort_scope
    if is_local_only:
        ext_students = {sid: data for sid, data in ext_students.items() if sid in local_active_student_ids}

    local_students = {}
    
    disc_types = ['Discount', 'Bulk Scholarships']
    pay_types = ['Payment Receipt', 'Bulk Payments', 'Payment']
    cur_filter = func.upper(func.coalesce(Transaction.currency, "EGP")) == target_currency
    loc_agg = (
        db.query(
            Transaction.student_id,
            Student.name,
            func.sum(case((Transaction.transaction_type.notin_(disc_types + pay_types), Transaction.debit - Transaction.credit), else_=0.0)).label("charges"),
            func.sum(case((Transaction.transaction_type.in_(disc_types), Transaction.credit - Transaction.debit), else_=0.0)).label("discounts"),
            func.sum(case((Transaction.transaction_type.in_(pay_types), Transaction.credit - Transaction.debit), else_=0.0)).label("payments")
        )
        .select_from(Transaction)
        .outerjoin(Student, Transaction.student_id == Student.id)
        .filter(Transaction.term == target_term, Transaction.academic_year == target_year, cur_filter)
        .group_by(Transaction.student_id, Student.name)
        .all()
    )
    
    linked_payments = [
        p for p in get_linked_payments(db, terms=[target_term], years=[target_year])
        if (p.currency or "EGP").upper() == target_currency
    ]
    # Fawry names for A/R students in this term that weren't in the export
    need_names = ({int(r[0]) for r in loc_agg if r[0] is not None} | {int(p.student_id) for p in linked_payments}) - set(ext_ids)
    if need_names:
        fawry_dir.update(fawry_bridge.get_students_by_ids(need_names))

    for sid, name, chg, disc, pay in loc_agg:
        sid_str = str(sid)
        fs = fawry_dir.get(int(sid))
        eff_name = (fs.full_name if fs and fs.full_name else None) or name or f"Student {sid}"
        local_students[sid_str] = {
            "name": eff_name,
            "charges": float(chg or 0.0),
            "discounts": float(disc or 0.0),
            "payments": float(pay or 0.0),
            "net_balance": float(chg or 0.0) - float(disc or 0.0) - float(pay or 0.0),
            "transactions": []
        }

    # Fetch transaction details
    db_txs = (
        db.query(Transaction)
        .filter(Transaction.term == target_term, Transaction.academic_year == target_year, cur_filter)
        .all()
    )
    
    for tx in db_txs:
        sid_str = str(tx.student_id)
        if sid_str in local_students:
            local_students[sid_str]["transactions"].append({
                "type": tx.transaction_type,
                "debit": float(tx.debit),
                "credit": float(tx.credit),
                "desc": tx.description,
                "date": str(tx.entry_date)
            })

    # Fawry payments are linked (not copied): add them to payments and details.
    for p in linked_payments:
        sid_str = str(p.student_id)
        entry = local_students.get(sid_str)
        if entry is None:
            fs = fawry_dir.get(int(p.student_id))
            entry = local_students[sid_str] = {
                "name": (fs.full_name if fs and fs.full_name else None) or f"Student {p.student_id}",
                "charges": 0.0, "discounts": 0.0, "payments": 0.0, "net_balance": 0.0,
                "transactions": [],
            }
        entry["payments"] += p.credit
        entry["net_balance"] -= p.credit
        entry["transactions"].append({
            "type": p.transaction_type,
            "debit": 0.0,
            "credit": float(p.credit),
            "desc": p.description,
            "date": str(p.entry_date),
        })

    matched_list = []
    mismatch_list = []
    missing_local_list = []
    missing_ext_list = []
    
    # Fetch dispute statuses in bulk
    disputes = {}
    for i in range(0, len(ext_ids), 500):
        for d in db.query(DisputeLog).filter(DisputeLog.student_id.in_(ext_ids[i:i + 500])).all():
            disputes[str(d.student_id)] = {"is_disputed": d.is_disputed, "notes": d.notes}

    for sid, ext_data in ext_students.items():
        ext_bal = ext_data["net_balance"]
        disp = disputes.get(sid, {"is_disputed": False, "notes": ""})
        
        if sid in local_students:
            loc_data = local_students[sid]
            loc_bal = loc_data["net_balance"]
            diff = ext_bal - loc_bal
            
            record = {
                "student_id": sid,
                "name": ext_data["name"],
                "pc_charges": ext_data["charges"],
                "pc_discounts": ext_data["discounts"],
                "pc_payments": ext_data["payments"],
                "pc_balance": ext_bal,
                "loc_charges": loc_data["charges"],
                "loc_discounts": loc_data["discounts"],
                "loc_payments": loc_data["payments"],
                "loc_balance": loc_bal,
                "discrepancy": diff,
                "is_disputed": disp["is_disputed"],
                "dispute_notes": disp["notes"],
                "ext_transactions": ext_data["transactions"],
                "loc_transactions": loc_data["transactions"]
            }
            
            if abs(diff) < 0.01:
                matched_list.append(record)
            else:
                mismatch_list.append(record)
        else:
            missing_local_list.append({
                "student_id": sid,
                "name": ext_data["name"],
                "pc_charges": ext_data["charges"],
                "pc_discounts": ext_data["discounts"],
                "pc_payments": ext_data["payments"],
                "pc_balance": ext_bal,
                "ext_transactions": ext_data["transactions"],
            })

    for sid, loc_data in local_students.items():
        if sid not in ext_students:
            missing_ext_list.append({
                "student_id": sid,
                "name": loc_data["name"],
                "loc_charges": loc_data["charges"],
                "loc_discounts": loc_data["discounts"],
                "loc_payments": loc_data["payments"],
                "loc_balance": loc_data["net_balance"],
                "loc_transactions": loc_data["transactions"]
            })

    return {
        "matched": matched_list,
        "mismatched": mismatch_list,
        "missing_local": missing_local_list,
        "missing_ext": missing_ext_list,
        "currency": target_currency,
    }

@router.get("/missing-fawry-payments")
def missing_fawry_payments(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    """Linked payments whose Fawry payment is no longer valid and paid.

    A/R reads linked payment amounts live from Fawry, so when Fawry voids or
    reverses a payment it simply stops counting and the student's balance goes up.
    This lists those links so the change can be checked and explained."""
    links = db.query(PaymentLink).order_by(PaymentLink.created_at.desc(), PaymentLink.id.desc()).all()
    if not links:
        return {"count": 0, "items": []}
    try:
        valid = fawry_bridge.fetch_valid_fawry_refs([l.fawry_ref for l in links])
        gone = [l for l in links if l.fawry_ref not in valid]
        statuses = fawry_bridge.fetch_fawry_ref_statuses([l.fawry_ref for l in gone]) if gone else {}
    except Exception as exc:
        logger.exception("Fawry read failed for the missing payments check")
        raise HTTPException(
            status_code=503,
            detail="Student Payments Database is unavailable, so linked payments can't be checked. Please retry.",
        ) from exc

    sids = {l.student_id for l in gone}
    fawry_dir = fawry_bridge.get_students_by_ids(sids) if sids else {}
    local = {st.id: st for st in db.query(Student).filter(Student.id.in_(sids)).all()} if sids else {}
    items = []
    for l in gone:
        merged = fawry_bridge.merge_student_view(l.student_id, local.get(l.student_id), fawry_dir)
        items.append({
            "student_id": l.student_id,
            "student_name": merged["name"],
            "fawry_ref": l.fawry_ref,
            "reference_no": l.reference_no,
            "term": l.term,
            "year": l.academic_year,
            "currency": l.currency,
            "batch_id": l.batch_id,
            "fee_invoice_ref": l.fee_invoice_ref,
            "linked_at": l.created_at.isoformat() if hasattr(l.created_at, "isoformat") else (str(l.created_at) if l.created_at else None),
            "linked_by": l.created_by,
            "fawry_status": statuses.get(
                l.fawry_ref,
                "Not in Student Payments Database any more" if fawry_bridge.is_bm_ref(l.fawry_ref) else "Not in Fawry any more",
            ),
        })
    return {"count": len(items), "items": items, "links_checked": len(links)}


# The latest daily-check run of each kind, kept so the Reconciliation page can show
# "Last automatic check: …" without re-running it. Totals only, no student data.
DAILY_CHECK_LAST_KEYS = {
    "scheduled": "fawry_daily_check.last_scheduled",
    "manual": "fawry_daily_check.last_manual",
}


def _record_daily_check_run(db: Session, source: str, result: Optional[dict] = None,
                            error: Optional[str] = None, user: Optional[str] = None) -> None:
    """Store a short summary of this run. Never lets a storage problem fail the check."""
    key = DAILY_CHECK_LAST_KEYS[source]
    summary: Dict[str, Any] = {
        "run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "user": user,
    }
    if error is not None:
        summary.update({"ok": False, "error": error})
    else:
        r = result or {}
        bm = r.get("bm") or {}
        summary.update({
            "ok": bool(r.get("ok")),
            "start_date": r.get("start_date"),
            "end_date": r.get("end_date"),
            "modules": r.get("modules"),
            "fawry_count": r.get("fawry_count", 0),
            "unposted_count": r.get("unposted_count", 0),
            "unposted_amount": r.get("unposted_amount", 0.0),
            "unposted_day_count": len(r.get("unposted_days") or []),
            "bm_unposted_count": bm.get("unposted_count", 0),
            "bm_unposted_amount": bm.get("unposted_amount", 0.0),
            "bm_currency": bm.get("currency"),
            "vanished_count": r.get("vanished_count", 0),
            "workspace_errors": len(r.get("workspace_errors") or []),
        })
    try:
        row = db.query(SystemConfig).filter(SystemConfig.key == key).first()
        value = json.dumps(summary)
        if row:
            row.value = value
        else:
            db.add(SystemConfig(key=key, value=value))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Could not record the Fawry daily check run", exc_info=True)


def _notify_daily_check(result: Optional[dict] = None, error: Optional[str] = None) -> None:
    """Tell both apps when the morning check fails or finds gaps (once a day). A clean run is quiet."""
    ws = get_current_workspace()
    day = datetime.date.today().isoformat()
    link = f"/reconciliation?workspace={ws}"
    if error is not None:
        notifications.add_notification(
            category="daily_check", severity="error", audience=notifications.module_audience(ws),
            title=f"Daily Fawry check could not run ({ws.upper()})",
            body=error, link_app="ar", link_path=link, actor="Daily check",
            dedupe_key=f"daily-check:{ws}:{day}",
        )
        return
    r = result or {}
    if r.get("ok"):
        return
    bm = r.get("bm") or {}
    fawry_n = int(r.get("unposted_count") or 0)
    bm_n = int(bm.get("unposted_count") or 0)
    parts = []
    if fawry_n or bm_n:
        parts.append(f"{fawry_n} Fawry and {bm_n} BM payment(s) not posted in A/R ({r.get('start_date')} to {r.get('end_date')}).")
    if r.get("vanished_count"):
        parts.append(f"{r['vanished_count']} linked payment(s) are no longer valid in Student Payments.")
    if r.get("workspace_errors"):
        parts.append("An A/R module could not be read.")
    notifications.add_notification(
        category="daily_check", severity="warning", audience=notifications.module_audience(ws),
        title=f"Daily Fawry check found gaps ({ws.upper()})",
        body=" ".join(parts) or "The check needs attention.",
        link_app="ar", link_path=link, actor="Daily check",
        dedupe_key=f"daily-check:{ws}:{day}",
    )


def _daily_check(db: Session, as_of: Optional[datetime.date], days: int, grace_days: int, modules=None) -> dict:
    try:
        return fawry_daily_check.run_check(db, today=as_of, days=days, grace_days=grace_days, modules=modules)
    except Exception as exc:
        logger.exception("Fawry daily check failed")
        raise HTTPException(
            status_code=503,
            detail="Student Payments Database is unavailable, so the Fawry check can't run. Please retry.",
        ) from exc


@router.get("/daily-check")
def fawry_daily_check_report(
    as_of: Optional[datetime.date] = None,
    days: int = Query(fawry_daily_check.DEFAULT_DAYS, ge=1, le=fawry_daily_check.MAX_DAYS),
    grace_days: int = Query(fawry_daily_check.DEFAULT_GRACE_DAYS, ge=0, le=30),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Per payment day: settled Fawry Tuition payments vs the ones posted to A/R."""
    result = _daily_check(db, as_of, days, grace_days)
    if as_of is None:
        # A back-dated check is a what-if, not the current state; don't record it.
        _record_daily_check_run(db, "manual", result=result, user=getattr(current_user, "username", None))
    return result


@router.get("/daily-check/last")
def fawry_daily_check_last(
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The latest automatic (scheduled) and manual daily-check runs, as stored summaries."""
    out: Dict[str, Any] = {}
    rows = db.query(SystemConfig).filter(SystemConfig.key.in_(list(DAILY_CHECK_LAST_KEYS.values()))).all()
    by_key = {r.key: r.value for r in rows}
    for source, key in DAILY_CHECK_LAST_KEYS.items():
        try:
            out[source] = json.loads(by_key[key]) if key in by_key else None
        except (TypeError, ValueError):
            out[source] = None
    return out


@router.get("/daily-check/scheduled", include_in_schema=False)
def fawry_daily_check_scheduled(
    x_check_token: str = Header("", alias="X-Check-Token"),
    db: Session = Depends(get_db),
):
    """The same check for the scheduled GitHub workflow, which has no user login.

    Needs DAILY_CHECK_TOKEN set on the server and sent as X-Check-Token. Returns
    totals and counts only (no student data), since CI logs print it."""
    expected = os.getenv("DAILY_CHECK_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=404, detail="Not Found")
    if not hmac.compare_digest(x_check_token.strip().encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid check token")
    # Only modules that are live in A/R (posting Fawry payments) can fail the check.
    modules = [m for m in os.getenv("DAILY_CHECK_MODULES", "pg").replace(" ", "").lower().split(",") if m in ("pg", "ug")]
    try:
        result = _daily_check(
            db, None, fawry_daily_check.DEFAULT_DAYS, fawry_daily_check.DEFAULT_GRACE_DAYS, modules=modules or ["pg"]
        )
    except HTTPException as exc:
        _record_daily_check_run(db, "scheduled", error=str(exc.detail))
        _notify_daily_check(error=str(exc.detail))
        raise
    _record_daily_check_run(db, "scheduled", result=result)
    _notify_daily_check(result=result)
    return {k: v for k, v in result.items() if k != "days"}


class DisputeRequest(BaseModel):
    is_disputed: bool
    notes: str

@router.post("/dispute/{student_id}")
def update_dispute(
    student_id: int,
    req: DisputeRequest,
    current_user = Depends(require_editor),
    db: Session = Depends(get_db)
):
    entry = db.query(DisputeLog).filter_by(student_id=student_id).first()
    newly_flagged = bool(req.is_disputed) and not (entry and entry.is_disputed)
    if entry:
        entry.is_disputed = req.is_disputed
        entry.notes = req.notes
        entry.updated_by = current_user.username
    else:
        db.add(DisputeLog(
            student_id=student_id,
            is_disputed=req.is_disputed,
            notes=req.notes,
            updated_by=current_user.username
        ))
    write_audit(db, current_user.username, "RECON_DISPUTE_UPDATE", f"student_id={student_id}", f"Disputed={req.is_disputed}")
    db.commit()
    if newly_flagged:
        ws = get_current_workspace()
        notifications.add_notification(
            category="dispute", severity="warning", audience=notifications.module_audience(ws),
            title=f"Student {student_id} flagged as disputed",
            body=(req.notes or "").strip()[:300] or None,
            link_app="ar", link_path=f"/statement?sid={student_id}&workspace={ws}",
            actor=current_user.username,
            dedupe_key=f"dispute:{ws}:{student_id}:{datetime.date.today().isoformat()}",
        )
    return {"message": "Dispute updated"}

class ResolveRequest(BaseModel):
    student_id: int
    term: str
    year: int
    amount: float
    currency: Optional[str] = "EGP"
    description: str = "Reconciliation Adjustment"

@router.post("/resolve/{action}")
def resolve_discrepancy(
    action: str,
    req: ResolveRequest,
    current_user = Depends(require_editor),
    db: Session = Depends(get_db)
):
    try:
        tx_currency = normalize_currency(req.currency) or "EGP"
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    fawry_bridge.assert_periods_unlocked([datetime.date.today()])
    assert_students_in_workspace(db, [req.student_id])
    student = fawry_bridge.ensure_ar_student_stub(db, req.student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in local DB or Fawry master.")
        
    start_ref_num = next_ref_block(db, 1)
    
    if action == "payment":
        new_ref_no = f"PAY-{start_ref_num:06d}"
        tx_type = "Payment Receipt"
        if req.amount >= 0:
            debit, credit = 0.0, req.amount
        else:
            debit, credit = abs(req.amount), 0.0
    elif action == "charge":
        new_ref_no = f"INV-{start_ref_num:06d}"
        tx_type = "Invoice"
        if req.amount >= 0:
            debit, credit = req.amount, 0.0
        else:
            debit, credit = 0.0, abs(req.amount)
    elif action == "discount":
        new_ref_no = f"DSC-{start_ref_num:06d}"
        tx_type = "Discount"
        if req.amount >= 0:
            debit, credit = 0.0, req.amount
        else:
            debit, credit = abs(req.amount), 0.0
    elif action == "adjustment":
        new_ref_no = f"ADJ-{start_ref_num:06d}"
        tx_type = "General Adjustment"
        if req.amount >= 0:
            debit, credit = req.amount, 0.0
        else:
            debit, credit = 0.0, abs(req.amount)
    else:
        raise HTTPException(status_code=400, detail="Invalid action.")
        
    tx = Transaction(
        reference_no=new_ref_no,
        batch_id="RECONCILIATION",
        student_id=req.student_id,
        transaction_type=tx_type,
        description=req.description,
        internal_note="Reconciliation Engine Resolution",
        debit=debit,
        credit=credit,
        currency=tx_currency,
        hours_change=0.0,
        entry_date=datetime.date.today(),
        term=req.term,
        academic_year=req.year
    )
    db.add(tx)
    write_audit(db, current_user.username, f"RECON_RESOLVE_{action.upper()}", f"student_id={req.student_id}", f"Amount={req.amount}")
    db.commit()
    return {"message": "Resolution applied successfully"}
