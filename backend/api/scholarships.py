from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from typing import List, Optional
from pydantic import BaseModel

from models import (
    get_db, Student, StudentScholarship, ScholarshipType, Transaction,
    next_ref_block, write_audit
)
from helpers import (
    new_batch_id,
    get_retroactive_scholarship_tx, enforce_scholarship_cap, _pct
)
from api.auth import get_current_user, require_editor
from auth_store import is_admin_role
import fawry_bridge
from workspace_guard import assert_students_in_workspace

router = APIRouter()

class ScholarshipResponse(BaseModel):
    id: int
    student_id: int
    scholarship_type_id: int
    scholarship_name: str
    percentage: float
    term: str
    academic_year: int
    is_active: bool
    internal_note: Optional[str]

class AddScholarshipRequest(BaseModel):
    student_id: int
    scholarship_type_id: int
    percentage: float
    term: str
    academic_year: int
    internal_note: Optional[str] = None
    sibling_id: Optional[int] = None

class UpdateScholarshipRequest(BaseModel):
    is_active: Optional[bool] = None
    internal_note: Optional[str] = None
    reverse_past: Optional[bool] = False

@router.get("/student/{student_id}", response_model=List[ScholarshipResponse])
def get_student_scholarships_api(student_id: int, term: str, year: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (
        db.query(StudentScholarship, ScholarshipType)
        .join(ScholarshipType)
        .filter(
            StudentScholarship.student_id == student_id,
            StudentScholarship.term == term,
            StudentScholarship.academic_year == year
        )
        .all()
    )
    
    result = []
    for ss, st_type in rows:
        result.append(ScholarshipResponse(
            id=ss.id,
            student_id=ss.student_id,
            scholarship_type_id=ss.scholarship_type_id,
            scholarship_name=st_type.name,
            percentage=ss.percentage,
            term=ss.term,
            academic_year=ss.academic_year,
            is_active=ss.is_active,
            internal_note=ss.internal_note
        ))
    return result

@router.post("", response_model=dict)  # also without the slash: a redirect would lose the session cookie behind the proxy
@router.post("/", response_model=dict, include_in_schema=False)
def add_scholarship(req: AddScholarshipRequest, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    assert_students_in_workspace(db, [req.student_id])
    student = fawry_bridge.ensure_ar_student_stub(db, req.student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
        
    st_type = db.get(ScholarshipType, req.scholarship_type_id)
    if not st_type:
        raise HTTPException(status_code=404, detail="Scholarship type not found")
        
    if st_type.name == "SCH: Sibiling %" and not req.sibling_id:
        raise HTTPException(status_code=400, detail="Sibling ID is required for Sibling scholarship")
        
    if req.sibling_id:
        student.sibling_id = req.sibling_id
        
    existing = db.query(StudentScholarship).filter_by(
        student_id=req.student_id, 
        scholarship_type_id=req.scholarship_type_id,
        term=req.term, 
        academic_year=req.academic_year
    ).first()
    
    if existing:
        existing.percentage = req.percentage
        existing.is_active = True
        existing.internal_note = req.internal_note
    else:
        new_sch = StudentScholarship(
            student_id=req.student_id,
            scholarship_type_id=req.scholarship_type_id,
            percentage=req.percentage,
            term=req.term,
            academic_year=req.academic_year,
            is_active=True,
            internal_note=req.internal_note
        )
        db.add(new_sch)
        
    enforce_scholarship_cap(db, req.student_id, req.term, req.academic_year)
    db.commit()
    
    # Check if it's still active after cap enforcement
    still_active = db.query(StudentScholarship.is_active).filter_by(
        student_id=req.student_id, 
        scholarship_type_id=req.scholarship_type_id,
        term=req.term, 
        academic_year=req.academic_year
    ).scalar()
    
    retro_ref = None
    if still_active:
        seq = next_ref_block(db, 1)
        r_tx = get_retroactive_scholarship_tx(
            db, req.student_id, req.term, req.academic_year,
            req.scholarship_type_id, st_type.name, req.percentage, seq,
            internal_note=req.internal_note
        )
        if r_tx:
            fawry_bridge.assert_periods_unlocked([r_tx.entry_date])
            db.add(r_tx)
            retro_ref = r_tx.reference_no
            
    write_audit(db, current_user.username, "ADD_SCHOLARSHIP", f"student_id={req.student_id}", f"{st_type.name} {req.percentage}% {req.term} {req.academic_year}")
    db.commit()
    
    return {
        "message": "Scholarship added successfully",
        "reference_no": retro_ref,
        "scholarship_name": st_type.name,
    }

@router.put("/{sch_id}")
def update_scholarship(sch_id: int, req: UpdateScholarshipRequest, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    ss = db.get(StudentScholarship, sch_id)
    if not ss:
        raise HTTPException(status_code=404, detail="Scholarship not found")
        
    st_type = db.get(ScholarshipType, ss.scholarship_type_id)
        
    if req.internal_note is not None:
        ss.internal_note = req.internal_note
        
    if req.is_active is not None and req.is_active != ss.is_active:
        ss.is_active = req.is_active
        db.commit()
        
        if not req.is_active and req.reverse_past:
            if not is_admin_role(current_user.role):
                raise HTTPException(status_code=403, detail="Admin role required to reverse past discounts")
            seq = next_ref_block(db, 1)
            r_tx = get_retroactive_scholarship_tx(
                db, ss.student_id, ss.term, ss.academic_year,
                ss.scholarship_type_id, st_type.name, 0.0, seq,
                internal_note=ss.internal_note
            )
            if r_tx:
                fawry_bridge.assert_periods_unlocked([r_tx.entry_date])
                db.add(r_tx)
                db.commit()
                
        elif req.is_active:
            enforce_scholarship_cap(db, ss.student_id, ss.term, ss.academic_year)
            db.commit()
            still_active = db.query(StudentScholarship.is_active).filter_by(id=ss.id).scalar()
            if still_active:
                seq = next_ref_block(db, 1)
                r_tx = get_retroactive_scholarship_tx(
                    db, ss.student_id, ss.term, ss.academic_year,
                    ss.scholarship_type_id, st_type.name, _pct(ss.percentage), seq,
                    internal_note=ss.internal_note
                )
                if r_tx:
                    fawry_bridge.assert_periods_unlocked([r_tx.entry_date])
                    db.add(r_tx)
                    db.commit()
                    
    db.commit()
    return {"message": "Scholarship updated successfully"}

class SyncRequest(BaseModel):
    term: str
    year: int

@router.post("/sync")
def sync_scholarships(req: SyncRequest, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    active_schs = (
        db.query(StudentScholarship, ScholarshipType)
        .join(ScholarshipType)
        .filter(
            StudentScholarship.term == req.term,
            StudentScholarship.academic_year == req.year,
            StudentScholarship.is_active == True
        )
        .all()
    )
    if not active_schs:
        return {"message": "No active scholarships found for this term", "applied": 0}

    # Bulk pre-fetch billed tuition, total active %, and existing SCH-% discounts (eliminates N+1 queries)
    tuition_rows = (
        db.query(Transaction.student_id, func.sum(Transaction.debit - Transaction.credit))
        .filter(
            Transaction.term == req.term,
            Transaction.academic_year == req.year,
            Transaction.transaction_type.in_([
                "Invoice", "Bulk Invoices (Tuition)",
                "Credit Hours Adjustment", "Credit Hours Adjustments",
            ]),
        )
        .group_by(Transaction.student_id)
        .all()
    )
    net_billed_map = {sid: float(val or 0.0) for sid, val in tuition_rows}

    total_pct_map: dict[int, float] = {}
    for ss, _ in active_schs:
        total_pct_map[ss.student_id] = total_pct_map.get(ss.student_id, 0.0) + float(ss.percentage or 0.0)

    disc_rows = (
        db.query(
            Transaction.student_id,
            Transaction.scholarship_type_id,
            func.sum(Transaction.credit - Transaction.debit),
        )
        .filter(
            Transaction.term == req.term,
            Transaction.academic_year == req.year,
            Transaction.reference_no.like("SCH-%"),
            Transaction.scholarship_type_id.isnot(None),
        )
        .group_by(Transaction.student_id, Transaction.scholarship_type_id)
        .all()
    )
    existing_disc_map = {(sid, st_id): float(val or 0.0) for sid, st_id, val in disc_rows}

    batch_id = new_batch_id("BCH-SYNC")
    curr = next_ref_block(db, len(active_schs))
    retro = []
    
    for ss, st_type in active_schs:
        pct_val = _pct(ss.percentage)
        other_pct = max(0.0, total_pct_map.get(ss.student_id, 0.0) - pct_val)
        r_tx = get_retroactive_scholarship_tx(
            db, ss.student_id, req.term, req.year,
            ss.scholarship_type_id, st_type.name,
            pct_val, curr, batch_id,
            internal_note=ss.internal_note,
            pre_fetched_net_billed=net_billed_map.get(ss.student_id, 0.0),
            pre_fetched_other_pct=other_pct,
            pre_fetched_existing_disc=existing_disc_map.get((ss.student_id, ss.scholarship_type_id), 0.0),
        )
        if r_tx:
            retro.append(r_tx)
            curr += 1
            
    if retro:
        fawry_bridge.assert_periods_unlocked([tx.entry_date for tx in retro])
        chunk_size = 500
        for i in range(0, len(retro), chunk_size):
            db.bulk_save_objects(retro[i:i + chunk_size])
        write_audit(db, current_user.username, "SYNC_SCHOLARSHIPS", batch_id, f"Applied {len(retro)} discounts")
        db.commit()
        return {"message": f"Applied {len(retro)} missing discounts", "applied": len(retro)}
    else:
        return {"message": "All discounts are already aligned", "applied": 0}

@router.get("/report/data")
def get_report_data(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    sql = text("""
        WITH tuition_agg AS (
            SELECT student_id, term, academic_year,
                   COALESCE(SUM(debit - credit), 0) AS tuition_billed
            FROM transactions
            WHERE transaction_type IN ('Invoice','Bulk Invoices (Tuition)','Credit Hours Adjustment','Credit Hours Adjustments')
            GROUP BY student_id, term, academic_year
        ),
        disc_agg AS (
            SELECT student_id, term, academic_year, scholarship_type_id,
                   COALESCE(SUM(credit - debit), 0) AS actual_discount
            FROM transactions
            WHERE reference_no LIKE 'SCH-%' AND scholarship_type_id IS NOT NULL
            GROUP BY student_id, term, academic_year, scholarship_type_id
        )
        SELECT ss.student_id AS "student_id", s.name AS "student_name", s.college AS "college",
            ss.term AS "term", ss.academic_year AS "year", st.name AS "scholarship_name",
            ss.percentage AS "configured_pct",
            CASE WHEN ss.is_active THEN 'Active' ELSE 'Inactive' END AS "status",
            COALESCE(ta.tuition_billed, 0) AS "tuition_billed",
            COALESCE(da.actual_discount, 0) AS "actual_discount"
        FROM student_scholarships ss
        LEFT JOIN students s ON ss.student_id = s.id
        JOIN scholarship_types st ON ss.scholarship_type_id = st.id
        LEFT JOIN tuition_agg ta ON ta.student_id = ss.student_id AND ta.term = ss.term AND ta.academic_year = ss.academic_year
        LEFT JOIN disc_agg da ON da.student_id = ss.student_id AND da.term = ss.term AND da.academic_year = ss.academic_year AND da.scholarship_type_id = ss.scholarship_type_id
        ORDER BY ss.academic_year DESC, ss.term, ss.student_id
    """)
    rows = db.execute(sql).mappings().all()
    fawry_dir = fawry_bridge.get_students_by_ids({int(r["student_id"]) for r in rows})
    out = []
    for r in rows:
        d = dict(r)
        sid = int(d["student_id"])
        fs = fawry_dir.get(sid)
        if fs:
            if fs.full_name:
                d["student_name"] = fs.full_name
            if fs.college:
                d["college"] = fs.college
        out.append(d)
    return out
