import math
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy.sql import func
from pydantic import BaseModel
from typing import Optional, List
from datetime import date

from models import get_db, Student, Transaction, RefCounter, StudentScholarship, ScholarshipType, FinancialStatusHistory, next_ref_block, write_audit, note_transaction_years
from helpers import (
    TUITION_TX_TYPES,
    normalize_currency,
    tuition_currency_for_nationality,
    build_auto_discount_transactions,
    get_semester_rank,
    get_student_effective_rate,
    get_student_scholarships,
    infer_student_level,
    tx_year_to_academic_year_label,
)
from api.auth import get_current_user, require_editor
import fawry_bridge
from models import get_current_workspace
from workspace_guard import (
    check_students_for_workspace,
    find_students_in_other_workspace,
    is_strict_workspace_mode,
    other_workspace,
)

ALLOWED_ACTIONS = {
    "Payment Receipt",
    "Invoice",
    "Credit Hours Adjustment",
    "Other Fees",
    "General Adjustment",
}

router = APIRouter()

class TransactionRequest(BaseModel):
    action_type: str
    student_id: int
    date: date
    term: str
    year: int
    bypass_dup: bool = False
    # EGP/USD for payments, other fees and general adjustments (blank = EGP).
    # Tuition-derived entries always follow the student's tuition currency.
    currency: Optional[str] = None
    
    # Action specific fields
    bank_name: Optional[str] = None
    bank_ref: Optional[str] = None
    amount_paid: Optional[float] = 0.0
    
    reg_hours: Optional[float] = 0.0
    description: Optional[str] = ""
    
    hours_delta: Optional[float] = 0.0
    fee_amount: Optional[float] = 0.0
    
    debit: Optional[float] = 0.0
    credit: Optional[float] = 0.0
    
    internal_note: Optional[str] = ""

@router.get("/preview/{student_id}")
def preview_student(
    student_id: int, 
    term: str = Query(...), 
    year: int = Query(...), 
    db: Session = Depends(get_db), 
    current_user=Depends(get_current_user)
):
    local_student = db.get(Student, student_id)
    fawry_student = fawry_bridge.get_student(student_id)
    if not local_student and is_strict_workspace_mode():
        current_bind = None
        try:
            current_bind = db.get_bind()
        except Exception:
            pass
        other_map = find_students_in_other_workspace([student_id], current_bind=current_bind)
        if student_id in other_map:
            sib = other_map[student_id]
            return {
                "id": student_id,
                "name": (fawry_student.full_name if fawry_student else "") or sib["name"] or f"Student {student_id}",
                "level": sib["level"],
                "college": (fawry_student.college if fawry_student else "") or sib["college"] or "",
                "program": (fawry_student.program if fawry_student else "") or sib["program"] or "",
                "price_per_hr": 0.0,
                "rate_currency": "EGP",
                "rate_source": "wrong_module",
                "academic_year_label": None,
                "student_stored_rate": 0.0,
                "use_custom_rate": False,
                "existing_hours": 0.0,
                "scholarships": [],
                "in_current_workspace": False,
                "wrong_workspace": True,
                "other_workspace": sib["workspace"],
            }
    if not local_student and not fawry_student:
        raise HTTPException(status_code=404, detail="Student not found")

    merged = fawry_bridge.merge_student_view(
        student_id,
        local_student,
        {student_id: fawry_student} if fawry_student else {},
    )
        
    schs = db.query(StudentScholarship, ScholarshipType).join(ScholarshipType).filter(
        StudentScholarship.student_id == student_id,
        StudentScholarship.term == term,
        StudentScholarship.academic_year == year,
        StudentScholarship.is_active == True
    ).all()
    
    scholarships = []
    for ss, st_type in schs:
        scholarships.append({
            "name": st_type.name,
            "percentage": ss.percentage,
            "internal_note": ss.internal_note
        })

    ay_label = tx_year_to_academic_year_label(term, year)
    eff_level = infer_student_level(local_student.level if local_student else None, program=merged.get("program"))
    rate_target = local_student
    if rate_target is None or not rate_target.college or not getattr(rate_target, "level", None):
        from types import SimpleNamespace
        rate_target = SimpleNamespace(
            id=student_id,
            college=merged["college"],
            level=eff_level,
            program=merged.get("program"),
            nationality=local_student.nationality if local_student else None,
            admit_year=merged.get("admit_year"),
            price_per_hr=merged["price_per_hr"],
            use_custom_rate=bool(getattr(local_student, "use_custom_rate", False)) if local_student else False,
        )
    eff_rate, rate_source = get_student_effective_rate(db, rate_target, ay_label)
    existing_hours = float(
        db.query(func.coalesce(func.sum(Transaction.hours_change), 0.0))
        .filter(
            Transaction.student_id == student_id,
            Transaction.term == term,
            Transaction.academic_year == year,
            Transaction.transaction_type.in_(TUITION_TX_TYPES),
        )
        .scalar()
        or 0.0
    )

    return {
        "id": merged["id"],
        "name": merged["name"],
        "level": eff_level,
        "college": merged["college"],
        "program": merged["program"],
        "price_per_hr": eff_rate or 0.0,
        "rate_currency": tuition_currency_for_nationality(
            (local_student.nationality if local_student else None) or merged.get("nationality")
        ),
        "rate_source": rate_source,
        "academic_year_label": ay_label,
        "student_stored_rate": merged["price_per_hr"] or 0.0,
        "use_custom_rate": bool(getattr(local_student, "use_custom_rate", False)) if local_student else False,
        "existing_hours": existing_hours,
        "scholarships": scholarships,
        "in_current_workspace": local_student is not None,
        "wrong_workspace": False,
        "other_workspace": None,
    }

def _check_amounts(req: "TransactionRequest") -> None:
    """Refuse zero, negative or non-numeric amounts before anything is written.
    A -500 payment used to post and raise the student's balance."""
    def bad(value) -> bool:
        return value is None or not math.isfinite(float(value))

    action = req.action_type
    if action == "Payment Receipt":
        if bad(req.amount_paid) or req.amount_paid <= 0:
            raise HTTPException(status_code=400, detail="Payment amount must be greater than zero.")
    elif action == "Other Fees":
        if bad(req.fee_amount) or req.fee_amount <= 0:
            raise HTTPException(status_code=400, detail="Fee amount must be greater than zero.")
    elif action == "Invoice":
        if bad(req.reg_hours) or req.reg_hours <= 0:
            raise HTTPException(status_code=400, detail="Registered hours must be greater than zero.")
    elif action == "Credit Hours Adjustment":
        if bad(req.hours_delta) or req.hours_delta == 0:
            raise HTTPException(status_code=400, detail="Hours change cannot be zero.")
    elif action == "General Adjustment":
        dr, cr = req.debit or 0.0, req.credit or 0.0
        if bad(dr) or bad(cr) or dr < 0 or cr < 0:
            raise HTTPException(status_code=400, detail="Debit and credit cannot be negative.")
        if dr == 0 and cr == 0:
            raise HTTPException(status_code=400, detail="Enter a debit or a credit amount.")


@router.post("/transaction")
def process_transaction(
    req: TransactionRequest, 
    db: Session = Depends(get_db), 
    current_user=Depends(require_editor)
):
    action = req.action_type
    if action not in ALLOWED_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid action_type '{action}'.")
    _check_amounts(req)

    fawry_bridge.assert_periods_unlocked([req.date])

    if is_strict_workspace_mode():
        local_check = db.get(Student, req.student_id)
        fs_check = fawry_bridge.get_student(req.student_id)
        fawry_map = {req.student_id: fs_check} if fs_check else {}
        violations = check_students_for_workspace(db, [req.student_id], fawry_map)
        if violations:
            raise HTTPException(status_code=400, detail=violations[0]["reason"])
        student = local_check
    else:
        student = fawry_bridge.ensure_ar_student_stub(db, req.student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    ay_label = tx_year_to_academic_year_label(req.term, req.year)
    rate = float(student.price_per_hr or 0.0)
    if action in ("Invoice", "Credit Hours Adjustment"):
        rate_target = student
        eff_college = student.college
        eff_program = student.program
        eff_level = infer_student_level(student.level, program=eff_program)
        if not eff_college or not eff_level:
            fs = fawry_bridge.get_student(req.student_id)
            if fs:
                eff_college = eff_college or fs.college
                eff_program = eff_program or fs.program
                eff_level = infer_student_level(student.level, program=eff_program)
            if eff_college != student.college or eff_level != student.level or eff_program != student.program:
                from types import SimpleNamespace
                rate_target = SimpleNamespace(
                    id=req.student_id,
                    college=eff_college,
                    level=eff_level,
                    program=eff_program,
                    nationality=student.nationality,
                    admit_year=student.admit_year,
                    price_per_hr=student.price_per_hr,
                    use_custom_rate=bool(getattr(student, "use_custom_rate", False)),
                )
        resolved_rate, _rate_source = get_student_effective_rate(db, rate_target, ay_label)
        if resolved_rate is None or resolved_rate <= 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No tuition price policy found for college '{eff_college}' "
                    f"(level '{eff_level or 'UNSET'}') in {ay_label}, and student has no fallback rate."
                ),
            )
        rate = resolved_rate
    extra_txs = []
    
    dr, cr, dsc, h_change = 0.0, 0.0, req.description or "", 0.0
    pfx = "TXN"
    
    # Financial Hold Check
    if action == "Invoice":
        latest_status = db.query(FinancialStatusHistory).filter_by(student_id=student.id).order_by(FinancialStatusHistory.created_at.desc()).first()
        if latest_status and latest_status.status == "Financial Hold":
            hold_rank = get_semester_rank(latest_status.term, latest_status.academic_year)
            inv_rank = get_semester_rank(req.term, req.year)
            if inv_rank > hold_rank:
                raise HTTPException(status_code=403, detail=f"Student is on Financial Hold from {latest_status.term} {latest_status.academic_year}. Cannot register for new semesters.")
    
    if action == "Payment Receipt":
        pfx = "PAY"
        dsc = f"Bank: {req.bank_name or ''} | Ref: {req.bank_ref or ''}"
        cr = req.amount_paid
        
    elif action == "Invoice":
        pfx = "INV"
        h_change = req.reg_hours
        val = req.reg_hours * rate
        dr, cr = val, 0.0
        dsc = f"Tuition: {h_change} CH @ {rate:,.2f} ({ay_label}) | {req.description or ''}"
        
        active_schs = get_student_scholarships(db, req.student_id, req.term, req.year)
        start = next_ref_block(db, 1 + len(active_schs))
        extra_txs = build_auto_discount_transactions(
            db, req.student_id, val, req.term, req.year, req.date,
            ref_start=start + 1, pre_fetched_scholarships=active_schs
        )
        
    elif action == "Credit Hours Adjustment":
        existing_hours = db.query(func.sum(Transaction.hours_change)).filter(
            Transaction.student_id == req.student_id,
            Transaction.term == req.term,
            Transaction.academic_year == req.year
        ).scalar() or 0.0
        
        if existing_hours <= 0:
            raise HTTPException(status_code=400, detail=f"Cannot process adjustment: Student has NO registered hours in {req.term} {req.year}.")
            
        if req.hours_delta < 0 and abs(req.hours_delta) > existing_hours:
            raise HTTPException(status_code=400, detail=f"Invalid Adjustment: Trying to drop {abs(req.hours_delta)} hours, but student only has {existing_hours} hours in {req.term} {req.year}.")
            
        pfx = "ADJ"
        h_change = req.hours_delta
        val = abs(h_change * rate)
        dr, cr = (val, 0.0) if h_change > 0 else (0.0, val)
        dsc = f"Adj: {h_change} CH @ {rate:,.2f} ({ay_label})"
        active_schs = get_student_scholarships(db, req.student_id, req.term, req.year)
        start = next_ref_block(db, 1 + len(active_schs))
        extra_txs = build_auto_discount_transactions(
            db, req.student_id, val, req.term, req.year, req.date,
            ref_start=start + 1, pre_fetched_scholarships=active_schs
        )
        if h_change < 0:
            for t in extra_txs:
                t.debit, t.credit = t.credit, t.debit
                
    elif action == "Other Fees":
        pfx = "FEE"
        dr = req.fee_amount
        
    elif action == "General Adjustment":
        pfx = "TXN"
        dr = req.debit
        cr = req.credit
        
    if action not in ["Credit Hours Adjustment", "Invoice"]:
        start = next_ref_block(db, 1)

    tx_currency = None
    if action not in ("Credit Hours Adjustment", "Invoice"):
        try:
            tx_currency = normalize_currency(req.currency)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        
    check_val = dr if dr > 0 else cr
    if not req.bypass_dup and check_val > 0:
        dup = db.query(Transaction).filter(
            Transaction.student_id == req.student_id,
            Transaction.transaction_type == action,
            Transaction.entry_date == req.date,
            (Transaction.debit == check_val) | (Transaction.credit == check_val),
            *( [Transaction.currency == tx_currency] if tx_currency else [] ),
        ).first()
        if dup:
            raise HTTPException(status_code=409, detail=f"Duplicate: a {action} of {check_val:,.2f} {tx_currency or dup.currency or 'EGP'} was already posted today for this student. Enable 'Bypass Duplicate Check' to force it.")
            
    new_tx = Transaction(
        reference_no = f"{pfx}-{start:06d}",
        student_id = req.student_id,
        transaction_type = action,
        description = dsc,
        internal_note = req.internal_note,
        debit = dr, credit = cr,
        currency = tx_currency,
        hours_change = h_change,
        entry_date = req.date,
        term = req.term,
        academic_year = req.year
    )
    db.add(new_tx)
    for t in extra_txs:
        db.add(t)
        
    write_audit(
        db, current_user.username,
        "POST_TX", f"student_id={req.student_id}",
        f"{action} | {new_tx.reference_no} | dr={dr} cr={cr}"
    )
    
    try:
        db.commit()
        note_transaction_years([new_tx])
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail="Database Integrity Error: Reference Number conflict.")
        
    suffix = f" + {len(extra_txs)} auto-discount(s)" if extra_txs else ""
    return {
        "message": f"Posted {new_tx.reference_no} for {student.name}{suffix}!",
        "reference_no": new_tx.reference_no,
    }
