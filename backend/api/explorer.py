import io
import datetime
import logging
from typing import Optional, Union
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel

from models import get_db, Student, StudentStatus, StudentScholarship, ScholarshipType, Transaction, FinancialStatusHistory, write_audit
from api.auth import get_current_user, require_editor
from helpers import (
    clean_excel_str,
    get_active_academic_period,
    get_student_effective_rate,
    normalize_student_level,
)
from security import escape_pdf_text, safe_filename, sanitize_dataframe_for_excel

logger = logging.getLogger(__name__)

router = APIRouter()

class MasterDataUpdate(BaseModel):
    name: str
    level: Optional[str] = None
    arabic_name: Optional[str] = None
    college: str
    program: Optional[str] = None
    email: Optional[str] = None
    personal_email: Optional[str] = None
    mobile: Optional[str] = None
    guardian_name: Optional[str] = None
    guardian_mobile: Optional[str] = None
    price_per_hr: Optional[float] = 0.0
    use_custom_rate: Optional[bool] = False
    is_sponsored: Optional[bool] = False
    sponsor_name: Optional[str] = None
    sibling_id: Optional[Union[int, str]] = None
    general_notes: Optional[str] = None

class StatusUpdate(BaseModel):
    term: str
    year: int
    status: str

class FinancialStatusUpdate(BaseModel):
    term: str
    year: int
    status: str
    comment: str

@router.get("/profile/{student_id}")
def get_student_profile(student_id: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    student = db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
        
    # Status history (single query provides both latest status and full history)
    statuses = db.query(StudentStatus).filter_by(student_id=student.id).order_by(StudentStatus.academic_year.desc(), StudentStatus.id.desc()).all()
    status_val = statuses[0].status if statuses else "Active"
    
    # Financial history
    fin_history = db.query(FinancialStatusHistory).filter_by(student_id=student.id).order_by(FinancialStatusHistory.created_at.desc()).all()
    current_fin_status = fin_history[0].status if fin_history else "Good Standing"
    
    # Scholarships
    sch_rows = db.query(StudentScholarship, ScholarshipType).join(ScholarshipType).filter(StudentScholarship.student_id == student.id).order_by(StudentScholarship.academic_year.desc()).all()

    active_period = get_active_academic_period(db)
    eff_rate, rate_source = get_student_effective_rate(db, student, active_period["academic_year"])
    
    return {
        "student": {
            "id": student.id,
            "name": student.name,
            "level": student.level,
            "arabic_name": student.arabic_name,
            "college": student.college,
            "program": student.program,
            "email": student.email,
            "personal_email": student.personal_email,
            "mobile": student.mobile,
            "national_id": student.national_id,
            "nationality": student.nationality,
            "admit_year": student.admit_year,
            "birth_date": student.birth_date.isoformat() if student.birth_date else None,
            "guardian_name": student.guardian_name,
            "guardian_mobile": student.guardian_mobile,
            "price_per_hr": student.price_per_hr,
            "use_custom_rate": bool(getattr(student, "use_custom_rate", False)),
            "effective_rate": eff_rate,
            "rate_source": rate_source,
            "active_academic_year": active_period["academic_year"],
            "is_sponsored": student.is_sponsored,
            "sponsor_name": student.sponsor_name,
            "sibling_id": student.sibling_id,
            "general_notes": student.general_notes
        },
        "status": status_val,
        "financial_status": current_fin_status,
        "status_history": [{"term": s.term, "year": s.academic_year, "status": s.status} for s in statuses],
        "financial_history": [{"term": h.term, "year": h.academic_year, "status": h.status, "comment": h.comment, "created_at": h.created_at.isoformat(), "created_by": h.created_by} for h in fin_history],
        "scholarships": [{"term": ss.term, "year": ss.academic_year, "name": st.name, "percentage": ss.percentage, "is_active": ss.is_active} for ss, st in sch_rows]
    }

@router.put("/profile/{student_id}")
def update_student_profile(student_id: int, data: MasterDataUpdate, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    student = db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if data.level is not None and str(data.level).strip() != "":
        norm_level = normalize_student_level(data.level)
        if not norm_level:
            raise HTTPException(status_code=400, detail="Invalid academic level. Must be UG or PG.")
        student.level = norm_level
    elif data.level == "":
        student.level = None

    student.name = data.name
    student.arabic_name = clean_excel_str(data.arabic_name)
    student.college = data.college
    student.program = data.program
    student.email = clean_excel_str(data.email)
    student.personal_email = clean_excel_str(data.personal_email)
    student.mobile = clean_excel_str(data.mobile)
    student.guardian_name = clean_excel_str(data.guardian_name)
    student.guardian_mobile = clean_excel_str(data.guardian_mobile)
    student.price_per_hr = data.price_per_hr or 0.0
    if data.use_custom_rate is not None:
        student.use_custom_rate = bool(data.use_custom_rate)
    student.is_sponsored = bool(data.is_sponsored)
    student.sponsor_name = data.sponsor_name if data.is_sponsored else None
    student.general_notes = data.general_notes
    if isinstance(data.sibling_id, int):
        student.sibling_id = data.sibling_id if data.sibling_id > 0 else None
    elif isinstance(data.sibling_id, str) and data.sibling_id.strip().isdigit():
        student.sibling_id = int(data.sibling_id.strip())
    else:
        student.sibling_id = None
    
    write_audit(db, current_user.username, "EDIT_STUDENT", f"student_id={student.id}", "Master data & Notes updated")
    db.commit()
    return {"message": "Student data updated successfully"}

@router.post("/status/{student_id}")
def update_student_status(student_id: int, data: StatusUpdate, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    existing = db.query(StudentStatus).filter_by(student_id=student_id, term=data.term, academic_year=data.year).first()
    if existing:
        existing.status = data.status
    else:
        db.add(StudentStatus(student_id=student_id, term=data.term, academic_year=data.year, status=data.status))
        
    write_audit(db, current_user.username, "UPDATE_STATUS", f"student_id={student_id}", f"{data.term} {data.year} -> {data.status}")
    db.commit()
    return {"message": "Status updated successfully"}

@router.get("/clearance/{student_id}")
def issue_clearance(student_id: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    student = db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
        
    net_bal = float(
        db.query(func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0))
        .filter(Transaction.student_id == student.id)
        .scalar()
        or 0.0
    )
    
    if net_bal > 0:
        raise HTTPException(status_code=400, detail="Cannot issue clearance for a student with an outstanding balance.")
        
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors
        
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=54, leftMargin=54, topMargin=54, bottomMargin=54)
        story = []
        styles = getSampleStyleSheet()
        
        title_style = ParagraphStyle('ClearanceTitle', parent=styles['Heading1'], fontSize=24, textColor=colors.HexColor('#0d47a1'), spaceAfter=20, alignment=1)
        body_style = ParagraphStyle('ClearanceBody', parent=styles['Normal'], fontSize=12, leading=20, spaceAfter=15)
        meta_style = ParagraphStyle('ClearanceMeta', parent=styles['Normal'], fontSize=11, leading=16, spaceAfter=8)
        footer_style = ParagraphStyle('ClearanceFooter', parent=styles['Normal'], fontSize=9, textColor=colors.grey, alignment=1)
        
        story.append(Paragraph("Nile University", title_style))
        story.append(Paragraph("<b>FINANCIAL CLEARANCE CERTIFICATE</b>", ParagraphStyle('Sub', parent=title_style, fontSize=16, spaceAfter=30)))
        story.append(Spacer(1, 15))
        
        serial_no = f"NU-CL-{student.id}-{datetime.date.today().strftime('%Y%m%d')}"
        story.append(Paragraph(f"<b>Certificate No:</b> {serial_no}", meta_style))
        story.append(Paragraph(f"<b>Date of Issue:</b> {datetime.date.today().strftime('%d %B %Y')}", meta_style))
        story.append(Spacer(1, 20))
        
        body_text = (
            f"This is to officially certify that the student listed below has fully settled all financial accounts, tuition fees, and administrative charges with the Finance Department at Nile University."
            f"<br/><br/><b>Student Name:</b> {escape_pdf_text(student.name)}"
            f"<br/><b>Student ID:</b> {student.id}"
            f"<br/><b>College / Department:</b> {escape_pdf_text(student.college)}{f' ({escape_pdf_text(student.level)})' if student.level else ''} - {escape_pdf_text(student.program or '---')}"
            f"<br/><b>Current Status:</b> Account Fully Settled and Cleared (Balance: {abs(net_bal):,.2f} EGP credit / balanced)."
            f"<br/><br/>Accordingly, the student is hereby granted full financial clearance, and is cleared of any outstanding liabilities towards the University Accounts Receivable as of this date."
        )
        
        story.append(Paragraph(body_text, body_style))
        story.append(Spacer(1, 40))
        
        sig_data = [
            ["Prepared By:", "Approved By:"],
            ["________________________", "________________________"],
            ["Accounts Receivable Team", "Director of Finance"],
            ["Nile University", "Nile University"]
        ]
        sig_table = Table(sig_data, colWidths=[250, 250])
        sig_table.setStyle(TableStyle([
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE', (0,0), (-1,-1), 10),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(sig_table)
        story.append(Spacer(1, 50))
        story.append(Paragraph("<i>This is an official document issued by Nile University Finance Office. Any alteration voids this certificate.</i>", footer_style))
        
        doc.build(story)
        pdf_bytes = buffer.getvalue()
        
        write_audit(db, current_user.username, "ISSUE_CLEARANCE", f"student_id={student.id}", "Generated Financial Clearance PDF")
        db.commit()
        
        fname = safe_filename(f"Clearance_{student.id}.pdf", "Clearance.pdf")
        return Response(content=pdf_bytes, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{fname}"'})
    except Exception:
        logger.exception("Failed to generate clearance PDF for student %s", student_id)
        raise HTTPException(status_code=500, detail="Failed to generate clearance certificate.")

@router.get("/export")
def export_all_students(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    students = db.query(Student).all()
    if not students:
        raise HTTPException(status_code=404, detail="No students found")
        
    df = pd.DataFrame([{
        "Student ID": s.id, "Name": s.name, "Level": s.level, "Arabic Name": s.arabic_name,
        "College": s.college, "Program": s.program,
        "Email": s.email, "Personal Email": s.personal_email, "Mobile": s.mobile,
        "National ID": s.national_id, "Nationality": s.nationality, "Admit Year": s.admit_year,
        "Guardian Name": s.guardian_name, "Guardian Mobile": s.guardian_mobile,
        "Price / Hr (EGP)": s.price_per_hr, "Is Sponsored": s.is_sponsored,
        "Sponsor Name": s.sponsor_name, "Sibling ID": s.sibling_id,
        "General Notes": s.general_notes
    } for s in students])
    
    df = sanitize_dataframe_for_excel(df)
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    
    write_audit(db, current_user.username, "EXPORT_ALL_STUDENTS", "master_data", "Exported Master Data to Excel")
    db.commit()
    
    return Response(content=buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": "attachment; filename=All_Students_Master_Data.xlsx"})


@router.post("/financial_status/{student_id}")
def update_financial_status(student_id: int, req: FinancialStatusUpdate, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    student = db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
        
    new_fin = FinancialStatusHistory(
        student_id=student.id,
        term=req.term,
        academic_year=req.year,
        status=req.status,
        comment=req.comment,
        created_by=current_user.username
    )
    db.add(new_fin)
    write_audit(db, current_user.username, "UPDATE_FINANCIAL_STATUS", f"student={student.id}", f"{req.term} {req.year} => {req.status} ({req.comment})")
    db.commit()
    
    return {"message": "Financial status updated successfully"}
