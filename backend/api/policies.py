import datetime
import logging
import mimetypes
import os
import re
import uuid
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, defer

from api.auth import get_current_user, require_admin
from api.lookups import get_db_config_list
import fawry_bridge
import file_compression
import r2_storage
from config import VALID_COLLEGES, VALID_LEVELS, VALID_TERMS
from helpers import (
    new_batch_id,
    TUITION_TX_TYPES,
    academic_year_label_to_tx_year,
    build_scholarship_recalc_transactions,
    bulk_insert_transactions,
    default_cohorts_for_academic_year,
    get_active_academic_period,
    infer_student_level,
    load_policy_map_for_year,
    map_college_code,
    normalize_academic_year_label,
    normalize_cohort_key,
    normalize_student_level,
    resolve_student_tuition_rates,
)
from models import (
    PolicyDocument,
    ScholarshipType,
    Student,
    StudentScholarship,
    Transaction,
    TuitionPricePolicy,
    get_current_workspace,
    get_db,
    note_transaction_years,
    next_ref_block,
    write_audit,
)
from security import read_upload_bounded, safe_filename

router = APIRouter()
logger = logging.getLogger(__name__)


STORAGE_UNAVAILABLE = "File storage is not available right now. Please try again later or contact an administrator."
STORAGE_FAILED = "The file could not be read or saved in storage. Please try again."


def _storage_error(exc: Exception, status_code: int) -> HTTPException:
    """Log the storage detail (bucket keys, provider codes) here; tell the browser only
    that storage failed."""
    logger.warning("File storage error: %s", exc, exc_info=exc)
    return HTTPException(
        status_code=status_code,
        detail=STORAGE_UNAVAILABLE if status_code == 503 else STORAGE_FAILED,
    )

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
ALLOWED_POLICY_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".png", ".jpg", ".jpeg", ".webp", ".txt")
_MAGIC_CHECK_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}


class PricePolicyItem(BaseModel):
    college: str
    level: str
    cohort: str = "ALL"
    price_per_hr: Optional[float] = None
    price_per_hr_usd: Optional[float] = None
    remedial_price_per_hr: Optional[float] = None
    remedial_price_per_hr_usd: Optional[float] = None
    notes: Optional[str] = None


class PricePolicyBulkUpsert(BaseModel):
    academic_year: str
    items: List[PricePolicyItem]


class CopyPricePolicyRequest(BaseModel):
    source_year: str
    target_year: str
    percent_change: float = 0.0
    overwrite: bool = False


class RecalcTermRequest(BaseModel):
    academic_year: Optional[str] = None
    term: Optional[str] = None


@router.get("/pricing/years")
def get_pricing_years(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    active_period = get_active_academic_period(db)
    db_years = [r[0] for r in db.query(TuitionPricePolicy.academic_year).distinct().all() if r[0]]
    all_years = sorted(set(db_years) | {active_period["academic_year"]}, reverse=True)
    return all_years


@router.get("/pricing")
def get_pricing_policies(
    academic_year: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    active_period = get_active_academic_period(db)
    target_ay = academic_year if academic_year else active_period["academic_year"]
    try:
        ay_label = normalize_academic_year_label(target_ay)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
    levels = get_db_config_list(db, "VALID_LEVELS", VALID_LEVELS)

    rows = (
        db.query(TuitionPricePolicy)
        .filter(TuitionPricePolicy.academic_year == ay_label)
        .order_by(TuitionPricePolicy.college.asc(), TuitionPricePolicy.level.asc(), TuitionPricePolicy.cohort.asc())
        .all()
    )

    default_cohorts = default_cohorts_for_academic_year(ay_label)
    saved_cohorts = [normalize_cohort_key(getattr(p, "cohort", "ALL")) for p in rows]
    extra_cohorts = sorted(
        {c for c in saved_cohorts if c not in default_cohorts},
        reverse=True,
    )
    cohorts = [c for c in default_cohorts if c != "ALL"] + extra_cohorts + ["ALL"]

    return {
        "academic_year": ay_label,
        "active_academic_year": active_period["academic_year"],
        "active_term": active_period["term"],
        "active_tx_year": active_period["tx_year"],
        "colleges": colleges,
        "levels": levels,
        "cohorts": cohorts,
        "policies": [
            {
                "id": p.id,
                "academic_year": p.academic_year,
                "college": p.college,
                "level": p.level,
                "cohort": normalize_cohort_key(getattr(p, "cohort", "ALL")),
                "price_per_hr": float(p.price_per_hr) if (p.price_per_hr is not None and float(p.price_per_hr) > 0) else None,
                "price_per_hr_usd": float(p.price_per_hr_usd) if (getattr(p, "price_per_hr_usd", None) is not None and float(p.price_per_hr_usd) > 0) else None,
                "remedial_price_per_hr": float(p.remedial_price_per_hr) if (getattr(p, "remedial_price_per_hr", None) is not None and float(p.remedial_price_per_hr) > 0) else None,
                "remedial_price_per_hr_usd": float(p.remedial_price_per_hr_usd) if (getattr(p, "remedial_price_per_hr_usd", None) is not None and float(p.remedial_price_per_hr_usd) > 0) else None,
                "notes": p.notes,
                "updated_by": p.updated_by,
                "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            }
            for p in rows
        ],
    }


@router.put("/pricing")
def upsert_pricing_policies(
    req: PricePolicyBulkUpsert,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        ay_label = normalize_academic_year_label(req.academic_year)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    valid_colleges = {c.strip().upper(): c.strip() for c in get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)}
    valid_levels = {lv.strip().upper() for lv in get_db_config_list(db, "VALID_LEVELS", VALID_LEVELS)}

    existing_rows = (
        db.query(TuitionPricePolicy)
        .filter(TuitionPricePolicy.academic_year == ay_label)
        .all()
    )
    existing_map = {
        (p.college.strip().upper(), p.level.strip().upper(), normalize_cohort_key(getattr(p, "cohort", "ALL"))): p
        for p in existing_rows
    }

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    saved_count = 0

    valid_college_list = list(valid_colleges.values())
    for item in req.items:
        col_key = map_college_code(item.college, valid_college_list).strip().upper() if (item.college or "").strip() else ""
        if col_key not in valid_colleges:
            raise HTTPException(status_code=400, detail=f"Invalid college code '{item.college}'.")
        lvl_norm = normalize_student_level(item.level) or (item.level or "").strip().upper()
        if lvl_norm not in valid_levels:
            raise HTTPException(status_code=400, detail=f"Invalid level '{item.level}'.")
        try:
            cohort_key = normalize_cohort_key(item.cohort)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        for rate_val in (
            item.price_per_hr,
            item.price_per_hr_usd,
            item.remedial_price_per_hr,
            item.remedial_price_per_hr_usd,
        ):
            if rate_val is not None and rate_val < 0:
                raise HTTPException(status_code=400, detail="Price per hour cannot be negative.")

        canonical_college = valid_colleges[col_key]
        fields_set = item.model_fields_set
        notes_val = item.notes.strip() if item.notes and item.notes.strip() else None

        def _norm_opt(v: Optional[float]) -> Optional[float]:
            if v is None:
                return None
            r = round(float(v), 2)
            return r if r > 0 else None

        is_ug_policy = (get_current_workspace() == "ug") or (lvl_norm == "UG")
        existing = existing_map.get((col_key, lvl_norm, cohort_key))
        if existing:
            if "price_per_hr" in fields_set:
                existing.price_per_hr = round(float(item.price_per_hr), 2) if item.price_per_hr and item.price_per_hr > 0 else 0.0
            if "price_per_hr_usd" in fields_set:
                existing.price_per_hr_usd = _norm_opt(item.price_per_hr_usd)
            if is_ug_policy:
                existing.remedial_price_per_hr = None
                existing.remedial_price_per_hr_usd = None
            else:
                if "remedial_price_per_hr" in fields_set:
                    existing.remedial_price_per_hr = _norm_opt(item.remedial_price_per_hr)
                if "remedial_price_per_hr_usd" in fields_set:
                    existing.remedial_price_per_hr_usd = _norm_opt(item.remedial_price_per_hr_usd)
            if "notes" in fields_set:
                existing.notes = notes_val
            existing.updated_by = current_user.username
            existing.updated_at = now_utc
        else:
            new_policy = TuitionPricePolicy(
                academic_year=ay_label,
                college=canonical_college,
                level=lvl_norm,
                cohort=cohort_key,
                price_per_hr=round(float(item.price_per_hr), 2) if item.price_per_hr and item.price_per_hr > 0 else 0.0,
                price_per_hr_usd=_norm_opt(item.price_per_hr_usd),
                remedial_price_per_hr=None if is_ug_policy else _norm_opt(item.remedial_price_per_hr),
                remedial_price_per_hr_usd=None if is_ug_policy else _norm_opt(item.remedial_price_per_hr_usd),
                notes=notes_val,
                updated_by=current_user.username,
                updated_at=now_utc,
            )
            db.add(new_policy)
            existing_map[(col_key, lvl_norm, cohort_key)] = new_policy
        saved_count += 1

    write_audit(
        db,
        current_user.username,
        "UPSERT_PRICE_POLICY",
        f"academic_year={ay_label}",
        f"Saved {saved_count} college/level rate(s)",
    )
    db.commit()

    return {
        "message": f"Saved {saved_count} tuition price policy entries for {ay_label}.",
        "saved_count": saved_count,
        "academic_year": ay_label,
    }


@router.post("/pricing/copy")
def copy_pricing_policies(
    req: CopyPricePolicyRequest,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        src_ay = normalize_academic_year_label(req.source_year)
        tgt_ay = normalize_academic_year_label(req.target_year)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if src_ay == tgt_ay:
        raise HTTPException(status_code=400, detail="Source and target academic years must be different.")

    src_rows = (
        db.query(TuitionPricePolicy)
        .filter(TuitionPricePolicy.academic_year == src_ay)
        .all()
    )
    if not src_rows:
        raise HTTPException(status_code=404, detail=f"No price policies found for source year {src_ay}.")

    tgt_rows = (
        db.query(TuitionPricePolicy)
        .filter(TuitionPricePolicy.academic_year == tgt_ay)
        .all()
    )
    tgt_map = {
        (p.college.strip().upper(), p.level.strip().upper(), normalize_cohort_key(getattr(p, "cohort", "ALL"))): p
        for p in tgt_rows
    }

    factor = 1.0 + (float(req.percent_change or 0.0) / 100.0)
    if factor < 0:
        raise HTTPException(status_code=400, detail="Percent change results in negative tuition rates.")

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    copied_count = 0

    for src in src_rows:
        src_cohort = normalize_cohort_key(getattr(src, "cohort", "ALL"))
        key = (src.college.strip().upper(), src.level.strip().upper(), src_cohort)
        new_price = round(float(src.price_per_hr) * factor, 2) if (src.price_per_hr is not None and float(src.price_per_hr) > 0) else 0.0
        new_usd = round(float(src.price_per_hr_usd) * factor, 2) if (getattr(src, "price_per_hr_usd", None) is not None and float(src.price_per_hr_usd) > 0) else None
        new_rem = round(float(src.remedial_price_per_hr) * factor, 2) if (getattr(src, "remedial_price_per_hr", None) is not None and float(src.remedial_price_per_hr) > 0) else None
        new_rem_usd = round(float(src.remedial_price_per_hr_usd) * factor, 2) if (getattr(src, "remedial_price_per_hr_usd", None) is not None and float(src.remedial_price_per_hr_usd) > 0) else None
        existing = tgt_map.get(key)
        if existing:
            if not req.overwrite:
                continue
            existing.price_per_hr = new_price
            existing.price_per_hr_usd = new_usd
            existing.remedial_price_per_hr = new_rem
            existing.remedial_price_per_hr_usd = new_rem_usd
            existing.notes = src.notes
            existing.updated_by = current_user.username
            existing.updated_at = now_utc
        else:
            db.add(
                TuitionPricePolicy(
                    academic_year=tgt_ay,
                    college=src.college,
                    level=src.level,
                    cohort=src_cohort,
                    price_per_hr=new_price,
                    price_per_hr_usd=new_usd,
                    remedial_price_per_hr=new_rem,
                    remedial_price_per_hr_usd=new_rem_usd,
                    notes=src.notes,
                    updated_by=current_user.username,
                    updated_at=now_utc,
                )
            )
        copied_count += 1

    write_audit(
        db,
        current_user.username,
        "COPY_PRICE_POLICY",
        f"{src_ay} -> {tgt_ay}",
        f"Copied {copied_count} policy rows (pct_change={req.percent_change}%, overwrite={req.overwrite})",
    )
    db.commit()

    return {
        "message": f"Copied {copied_count} policy rate(s) from {src_ay} to {tgt_ay}.",
        "copied_count": copied_count,
        "target_year": tgt_ay,
    }


@router.delete("/pricing/{policy_id}")
def delete_pricing_policy(
    policy_id: int,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    policy = db.get(TuitionPricePolicy, policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Price policy entry not found")

    detail = f"{policy.academic_year} {policy.college} ({policy.level} cohort={getattr(policy, 'cohort', 'ALL')}) = {policy.price_per_hr}"
    db.delete(policy)
    write_audit(db, current_user.username, "DELETE_PRICE_POLICY", f"policy_id={policy_id}", detail)
    db.commit()
    return {"message": "Price policy entry deleted"}


@router.post("/pricing/recalculate-term")
def recalculate_term_from_policy(
    req: Optional[RecalcTermRequest] = None,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    active_period = get_active_academic_period(db)
    raw_ay = req.academic_year if (req and req.academic_year) else active_period["academic_year"]
    try:
        ay_label = normalize_academic_year_label(raw_ay)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    target_term = (req.term if (req and req.term) else active_period["term"]).strip()
    valid_terms = get_db_config_list(db, "VALID_TERMS", VALID_TERMS)
    if target_term not in valid_terms:
        raise HTTPException(status_code=400, detail=f"Invalid term '{target_term}'.")

    tx_year = academic_year_label_to_tx_year(ay_label, target_term)
    policy_map = load_policy_map_for_year(db, ay_label)

    tuition_rows = (
        db.query(
            Transaction.student_id,
            func.coalesce(func.sum(Transaction.hours_change), 0.0),
            func.coalesce(func.sum(Transaction.remedial_hours_change), 0.0),
            func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0),
        )
        .filter(
            Transaction.term == target_term,
            Transaction.academic_year == tx_year,
            Transaction.transaction_type.in_(TUITION_TX_TYPES),
        )
        .group_by(Transaction.student_id)
        .all()
    )

    if not tuition_rows:
        return {
            "message": f"No billed students found for {target_term} {tx_year} ({ay_label}).",
            "batch_id": None,
            "students_scanned": 0,
            "recalculated_count": 0,
            "scholarship_adjustments_count": 0,
            "skipped_missing_rate": 0,
        }

    student_ids = [int(r[0]) for r in tuition_rows]
    students_map: dict[int, Student] = {}
    schs_by_student: dict[int, list[dict]] = {}
    disc_by_student: dict[int, dict[int, float]] = {}

    for i in range(0, len(student_ids), 500):
        chunk = student_ids[i:i + 500]
        for st in db.query(Student).filter(Student.id.in_(chunk)).all():
            students_map[st.id] = st

        sch_rows = (
            db.query(StudentScholarship, ScholarshipType)
            .join(ScholarshipType)
            .filter(
                StudentScholarship.student_id.in_(chunk),
                StudentScholarship.term == target_term,
                StudentScholarship.academic_year == tx_year,
                StudentScholarship.is_active == True,
            )
            .order_by(StudentScholarship.id.asc())
            .all()
        )
        for ss, st_type in sch_rows:
            schs_by_student.setdefault(ss.student_id, []).append({
                "scholarship_type_id": ss.scholarship_type_id,
                "name": st_type.name,
                "percentage": float(ss.percentage or 0.0),
                "internal_note": ss.internal_note,
            })

        disc_rows = (
            db.query(
                Transaction.student_id,
                Transaction.scholarship_type_id,
                func.coalesce(func.sum(Transaction.credit - Transaction.debit), 0.0),
            )
            .filter(
                Transaction.student_id.in_(chunk),
                Transaction.term == target_term,
                Transaction.academic_year == tx_year,
                Transaction.reference_no.like("SCH-%"),
                Transaction.scholarship_type_id.isnot(None),
            )
            .group_by(Transaction.student_id, Transaction.scholarship_type_id)
            .all()
        )
        for sid_r, st_r, val_r in disc_rows:
            disc_by_student.setdefault(int(sid_r), {})[int(st_r)] = float(val_r or 0.0)

    sch_name_map = {st.id: st.name for st in db.query(ScholarshipType).all()}
    fawry_dir = fawry_bridge.get_student_directory()
    batch_id = new_batch_id("BCH-RECALC")
    today = datetime.date.today()

    pending_txs: list[tuple[str, Transaction]] = []
    recalculated_count = 0
    scholarship_adjustments_count = 0
    skipped_missing_rate = 0

    for sid_r, hrs_r, rem_hrs_r, billed_r in tuition_rows:
        sid = int(sid_r)
        student = students_map.get(sid)
        if not student:
            skipped_missing_rate += 1
            continue

        fs = fawry_dir.get(sid)
        eff_college = student.college or (fs.college if fs else None)
        eff_program = student.program or (fs.program if fs else None)
        eff_level = infer_student_level((fs.level if fs else None) or student.level, program=eff_program)
        rate_target = student
        if eff_college != student.college or eff_level != student.level or eff_program != student.program:
            from types import SimpleNamespace
            rate_target = SimpleNamespace(
                id=sid,
                college=eff_college,
                level=eff_level,
                program=eff_program,
                nationality=student.nationality,
                admit_year=student.admit_year,
                price_per_hr=student.price_per_hr,
                use_custom_rate=bool(getattr(student, "use_custom_rate", False)),
            )
        rates = resolve_student_tuition_rates(rate_target, ay_label, policy_map)
        regular_rate = rates["regular_rate"]
        remedial_rate = rates["remedial_rate"]
        currency = rates["currency"]

        existing_total_hours = max(0.0, float(hrs_r or 0.0))
        existing_remedial_hours = max(0.0, min(existing_total_hours, float(rem_hrs_r or 0.0)))
        existing_regular_hours = max(0.0, round(existing_total_hours - existing_remedial_hours, 4))

        if existing_regular_hours > 0 and regular_rate is None:
            skipped_missing_rate += 1
            continue
        if existing_remedial_hours > 0 and remedial_rate is None:
            skipped_missing_rate += 1
            continue

        existing_tuition = float(billed_r or 0.0)
        target_tuition = round(
            existing_regular_hours * float(regular_rate or 0.0)
            + existing_remedial_hours * float(remedial_rate or 0.0),
            2,
        )
        tuition_delta = round(target_tuition - existing_tuition, 2)

        if abs(tuition_delta) > 0.01:
            if existing_remedial_hours > 0:
                recalc_desc = (
                    f"Tuition Policy Rate Recalc ({existing_regular_hours:g} CH @ {float(regular_rate or 0.0):,.2f} {currency} + "
                    f"{existing_remedial_hours:g} Remedial CH @ {float(remedial_rate or 0.0):,.2f} {currency} | {ay_label})"
                )
            else:
                recalc_desc = (
                    f"Tuition Policy Rate Recalc ({existing_regular_hours:g} CH @ {float(regular_rate or 0.0):,.2f} {currency} | {ay_label})"
                )
            pending_txs.append((
                "ADJ",
                Transaction(
                    reference_no="",
                    batch_id=batch_id,
                    student_id=sid,
                    scholarship_type_id=None,
                    transaction_type="Credit Hours Adjustments",
                    description=recalc_desc,
                    hours_change=0.0,
                    remedial_hours_change=0.0,
                    debit=tuition_delta if tuition_delta > 0 else 0.0,
                    credit=abs(tuition_delta) if tuition_delta < 0 else 0.0,
                    entry_date=today,
                    term=target_term,
                    academic_year=tx_year,
                ),
            ))
            recalculated_count += 1

        sch_txs = build_scholarship_recalc_transactions(
            student_id=sid,
            target_tuition=target_tuition,
            term=target_term,
            academic_year=tx_year,
            entry_date=today,
            active_scholarships=schs_by_student.get(sid, []),
            existing_disc_by_type=disc_by_student.get(sid, {}),
            sch_name_map=sch_name_map,
            batch_id=batch_id,
        )
        if sch_txs:
            pending_txs.extend(sch_txs)
            scholarship_adjustments_count += len(sch_txs)

    if pending_txs:
        fawry_bridge.assert_periods_unlocked([today])
        start_ref = next_ref_block(db, len(pending_txs))
        objs = []
        for idx, (pfx, tx) in enumerate(pending_txs):
            tx.reference_no = f"{pfx}-{(start_ref + idx):06d}"
            objs.append(tx)
        bulk_insert_transactions(db, objs)

        write_audit(
            db,
            current_user.username,
            "RECALC_TERM_TUITION",
            batch_id,
            f"{ay_label} {target_term} ({tx_year}) | tuition_adj={recalculated_count} | sch_adj={scholarship_adjustments_count}",
        )
        db.commit()
        note_transaction_years([tx_year])

    return {
        "message": (
            f"Recalculated {recalculated_count} tuition record(s) and {scholarship_adjustments_count} scholarship adjustment(s)"
            if pending_txs
            else f"All {len(tuition_rows)} billed student(s) are already aligned with {ay_label} policy."
        ),
        "batch_id": batch_id if pending_txs else None,
        "students_scanned": len(tuition_rows),
        "recalculated_count": recalculated_count,
        "scholarship_adjustments_count": scholarship_adjustments_count,
        "skipped_missing_rate": skipped_missing_rate,
    }


@router.get("")  # also without the slash: a redirect would lose the session cookie behind the proxy
@router.get("/", include_in_schema=False)
def get_documents(academic_year: str = None, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    query = db.query(PolicyDocument).options(defer(PolicyDocument.file_data))
    if academic_year:
        query = query.filter(PolicyDocument.academic_year == academic_year)

    docs = query.order_by(PolicyDocument.uploaded_at.desc()).all()

    return [{
        "id": d.id,
        "title": d.title,
        "academic_year": d.academic_year,
        "file_name": d.file_name,
        "content_type": d.content_type,
        "size_bytes": d.size_bytes,
        "storage_backend": "r2" if d.storage_key else "db",
        "uploaded_by": d.uploaded_by,
        "uploaded_at": d.uploaded_at,
    } for d in docs]


@router.get("/years")
def get_document_years(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    years = db.query(PolicyDocument.academic_year).distinct().all()
    return [y[0] for y in years]


@router.post("/upload")
def upload_document(
    title: str = Form(...),
    academic_year: str = Form(...),
    file: UploadFile = File(...),
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    # Check the file first: a bad file is the caller's error (400/413) whether
    # or not storage is set up.
    contents = read_upload_bounded(file, max_bytes=MAX_FILE_SIZE, allowed_exts=ALLOWED_POLICY_EXTS)
    if not contents:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    if not r2_storage.is_r2_configured():
        raise HTTPException(
            status_code=503,
            detail="Cloudflare R2 storage is not configured on this server.",
        )

    clean_name = safe_filename(file.filename or "policy.pdf", "policy.pdf")
    stem, ext = os.path.splitext(clean_name)
    ext_low = ext.lower()

    if ext_low in _MAGIC_CHECK_EXTS:
        detected_ct = file_compression.detect_magic_media_type(ext_low, contents)
        if not detected_ct:
            raise HTTPException(
                status_code=400,
                detail="Uploaded file contents do not match its file extension.",
            )
    else:
        detected_ct = mimetypes.guess_type(clean_name)[0] or "application/octet-stream"

    final_bytes, final_ext, final_ct = file_compression.optimize_file(contents, ext_low, detected_ct)
    stored_name = f"{stem}{final_ext}"[:180] if final_ext != ext_low else clean_name

    clean_ay = academic_year.strip()
    safe_ay = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_ay).strip("._-") or "general"
    ws = get_current_workspace()
    date_part = datetime.date.today().strftime("%Y%m%d")
    storage_key = f"{ws}/policies/{safe_ay}/{date_part}_{uuid.uuid4().hex[:12]}{final_ext}"

    try:
        r2_storage.upload_object(storage_key, final_bytes, final_ct)
    except r2_storage.R2NotConfiguredError as exc:
        raise _storage_error(exc, 503) from exc
    except r2_storage.R2StorageError as exc:
        raise _storage_error(exc, 502) from exc

    new_doc = PolicyDocument(
        title=title.strip(),
        academic_year=clean_ay,
        file_name=stored_name,
        file_data=b"",
        storage_key=storage_key,
        content_type=final_ct,
        size_bytes=len(final_bytes),
        uploaded_by=current_user.username,
    )

    try:
        db.add(new_doc)
        db.flush()
        write_audit(
            db,
            current_user.username,
            "UPLOAD_POLICY",
            f"doc_id={new_doc.id}",
            f"{stored_name} ({len(final_bytes)} B)",
        )
        db.commit()
        db.refresh(new_doc)
    except Exception:
        db.rollback()
        try:
            r2_storage.delete_object(storage_key)
        except Exception:
            logger.warning("Failed to clean up orphaned R2 object %s after DB error", storage_key, exc_info=True)
        raise

    return {
        "message": "Document uploaded successfully",
        "id": new_doc.id,
        "size_bytes": len(final_bytes),
        "original_size_bytes": len(contents),
    }


@router.delete("/{doc_id}")
def delete_document(doc_id: int, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    doc = db.query(PolicyDocument).options(defer(PolicyDocument.file_data)).filter(PolicyDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.storage_key:
        if not r2_storage.is_r2_configured():
            raise HTTPException(
                status_code=503,
                detail="Cloudflare R2 storage is not configured on this server.",
            )
        try:
            r2_storage.delete_object(doc.storage_key)
        except r2_storage.R2NotConfiguredError as exc:
            raise _storage_error(exc, 503) from exc
        except r2_storage.R2StorageError as exc:
            raise _storage_error(exc, 502) from exc

    clean_name = doc.file_name
    db.delete(doc)
    write_audit(db, current_user.username, "DELETE_POLICY", f"doc_id={doc_id}", clean_name)
    db.commit()
    return {"message": "Document deleted successfully"}


@router.get("/{doc_id}/download")
def download_document(
    doc_id: int,
    inline: bool = False,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc = (
        db.query(PolicyDocument)
        .options(defer(PolicyDocument.file_data))
        .filter(PolicyDocument.id == doc_id)
        .first()
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    clean_name = safe_filename(doc.file_name, "policy.pdf")
    if doc.storage_key:
        try:
            payload, r2_ct = r2_storage.download_object(doc.storage_key)
        except r2_storage.R2NotConfiguredError as exc:
            raise _storage_error(exc, 503) from exc
        except r2_storage.R2ObjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Policy document file missing from storage.") from exc
        except r2_storage.R2StorageError as exc:
            raise _storage_error(exc, 502) from exc
        content_type = doc.content_type or r2_ct or mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
    else:
        payload = doc.file_data
        content_type = doc.content_type or mimetypes.guess_type(clean_name)[0] or "application/octet-stream"

    disp = "inline" if inline else "attachment"
    return Response(
        content=payload,
        media_type=content_type,
        headers={
            "Content-Disposition": f'{disp}; filename="{clean_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
