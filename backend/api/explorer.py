import io
import datetime
import logging
from typing import Optional, Union
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel

from models import (
    get_db,
    get_current_workspace,
    is_workspace_configured,
    open_workspace_session,
    workspace_context,
    Student,
    StudentStatus,
    StudentScholarship,
    ScholarshipType,
    Transaction,
    FinancialStatusHistory,
    PowerCampusHoldState,
    PaymentLink,
    round_money,
    write_audit,
    get_static_lookups,
)
from auth_store import AuthUser, role_level
from api.auth import authorize_bridge_or_session, get_current_user, require_editor
from api.lookups import get_db_config_list
from api.payment_plans import get_student_next_installment
from config import VALID_COLLEGES
import fawry_bridge
from concurrency import in_background
from linked_payments import get_linked_payments
from export_utils import dataframe_to_compressed_excel
from helpers import (
    STANDARD_COLLEGE_CODES,
    clean_excel_str,
    get_active_academic_period,
    get_student_effective_rate,
    tuition_currency_for_nationality,
    infer_student_level,
    map_college_code,
    normalize_student_level,
)
from program_catalog import known_program_level, recognize_program
from security import escape_pdf_text, safe_filename, sanitize_dataframe_for_excel
from workspace_guard import assert_students_in_workspace, is_strict_workspace_mode, other_workspace, workspace_expected_level

BRIDGE_360_PURPOSE = "fawry-bridge-360"

logger = logging.getLogger(__name__)

router = APIRouter()

class MasterDataUpdate(BaseModel):
    name: str
    level: Optional[str] = None
    arabic_name: Optional[str] = None
    college: Optional[str] = None
    program: Optional[str] = None
    national_id: Optional[str] = None
    email: Optional[str] = None
    personal_email: Optional[str] = None
    mobile: Optional[str] = None
    guardian_name: Optional[str] = None
    guardian_mobile: Optional[str] = None
    nationality: Optional[str] = None
    admit_year: Optional[Union[int, str]] = None
    price_per_hr: Optional[float] = 0.0
    use_custom_rate: Optional[bool] = False
    is_sponsored: Optional[bool] = False
    sponsor_name: Optional[str] = None
    sibling_id: Optional[Union[int, str]] = None
    general_notes: Optional[str] = None
    # The identity values the form was opened with. Only fields the user changed
    # from these are written to the shared student master, so an older A/R form
    # never overwrites a newer edit made in Student Payments.
    original: Optional[dict[str, Optional[str]]] = None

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
    # Always the current shared master record: an edit made in Student Payments a
    # moment ago must show here (no per-instance cache for a single student).
    fawry_future = in_background(fawry_bridge.get_student, student_id, True)  # overlaps the A/R read
    local_student = db.get(Student, student_id)
    fawry_student = fawry_future.result()
    if not local_student and not fawry_student:
        raise HTTPException(status_code=404, detail="Student not found")

    merged = fawry_bridge.merge_student_view(
        student_id,
        local_student,
        {student_id: fawry_student} if fawry_student else {},
    )

    # Status history (single query provides both latest status and full history)
    statuses = db.query(StudentStatus).filter_by(student_id=student_id).order_by(StudentStatus.academic_year.desc(), StudentStatus.id.desc()).all()
    status_val = statuses[0].status if statuses else "Active"
    
    # Financial history
    fin_history = db.query(FinancialStatusHistory).filter_by(student_id=student_id).order_by(FinancialStatusHistory.created_at.desc()).all()
    current_fin_status = fin_history[0].status if fin_history else "Good Standing"
    
    # Scholarships
    sch_rows = db.query(StudentScholarship, ScholarshipType).join(ScholarshipType).filter(StudentScholarship.student_id == student_id).order_by(StudentScholarship.academic_year.desc()).all()

    active_period = get_active_academic_period(db)
    eff_level = merged.get("level")
    if local_student is not None and eff_level and local_student.level != eff_level:
        # Reports and dashboards read the A/R copy of the level; keep it in step
        # with the shared master's (PG)/(UG) program tag.
        try:
            local_student.level = eff_level
            db.commit()
        except Exception:
            db.rollback()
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
    eff_rate, rate_source = get_student_effective_rate(db, rate_target, active_period["academic_year"])
    merged["level"] = eff_level
    if not merged.get("personal_email") and local_student and local_student.personal_email:
        merged["personal_email"] = local_student.personal_email
    merged["use_custom_rate"] = bool(getattr(local_student, "use_custom_rate", False)) if local_student else False
    merged["effective_rate"] = eff_rate
    merged["rate_currency"] = tuition_currency_for_nationality(
        (local_student.nationality if local_student else None) or merged.get("nationality")
    )
    merged["rate_source"] = rate_source
    merged["active_academic_year"] = active_period["academic_year"]

    return {
        # The clean program name, also for a record saved before the names were cleaned.
        "student": {**merged, "program": recognize_program(merged.get("program")).program},
        "status": status_val,
        "financial_status": current_fin_status,
        "status_history": [{"term": s.term, "year": s.academic_year, "status": s.status} for s in statuses],
        "financial_history": [{"term": h.term, "year": h.academic_year, "status": h.status, "comment": h.comment, "created_at": h.created_at.isoformat(), "created_by": h.created_by} for h in fin_history],
        "scholarships": [{"term": ss.term, "year": ss.academic_year, "name": st.name, "percentage": ss.percentage, "is_active": ss.is_active} for ss, st in sch_rows]
    }


def _authorize_student_360(request: Request) -> AuthUser:
    return authorize_bridge_or_session(request, BRIDGE_360_PURPOSE)


def _collect_workspace_360(ws: str, student_id: int, fawry_student) -> dict:
    with workspace_context(ws, explicit=True):
        with open_workspace_session(ws) as sess:
            local_student = sess.get(Student, student_id)
            merged = fawry_bridge.merge_student_view(
                student_id,
                local_student,
                {student_id: fawry_student} if fawry_student else {},
            )

            latest_status = (
                sess.query(StudentStatus)
                .filter_by(student_id=student_id)
                .order_by(StudentStatus.academic_year.desc(), StudentStatus.id.desc())
                .first()
            )
            latest_fin = (
                sess.query(FinancialStatusHistory)
                .filter_by(student_id=student_id)
                .order_by(FinancialStatusHistory.created_at.desc(), FinancialStatusHistory.id.desc())
                .first()
            )
            pc_hold = sess.get(PowerCampusHoldState, student_id)

            tx_aggs = (
                sess.query(
                    Transaction.currency,
                    func.count(Transaction.id),
                    func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0),
                )
                .filter(Transaction.student_id == student_id)
                .group_by(Transaction.currency)
                .all()
            )
            tx_count = sum(int(cnt or 0) for _, cnt, _ in tx_aggs)
            balances: dict[str, float] = {}
            for cur, _cnt, bal in tx_aggs:
                code = str(cur or "EGP").strip().upper() or "EGP"
                balances[code] = balances.get(code, 0.0) + float(bal or 0.0)

            link_count = sess.query(func.count(PaymentLink.id)).filter(PaymentLink.student_id == student_id).scalar() or 0
            if link_count:
                try:
                    for lp in get_linked_payments(sess, student_ids=[student_id]):
                        code = str(lp.currency or "EGP").strip().upper() or "EGP"
                        balances[code] = balances.get(code, 0.0) + float(lp.debit or 0.0) - float(lp.credit or 0.0)
                except Exception as exc:
                    logger.warning("Linked payments lookup skipped in student-360 (%s): %s", ws, exc)

            has_activity = bool(local_student or tx_count or link_count or pc_hold or latest_status or latest_fin)
            eff_level = (
                merged.get("level")
                or ws.upper()
            )
            fin_status = latest_fin.status if latest_fin else "Good Standing"
            is_hold = bool((pc_hold and pc_hold.is_held) or fin_status == "Financial Hold")
            if pc_hold and pc_hold.is_held and fin_status != "Financial Hold":
                fin_status = "Financial Hold"

            rate_cur = tuition_currency_for_nationality(
                (local_student.nationality if local_student else None) or merged.get("nationality")
            )
            next_installment = get_student_next_installment(sess, student_id, currency=rate_cur) if has_activity else None

            formatted_balances = [
                {"currency": cur, "balance": round_money(val)}
                for cur, val in sorted(balances.items())
            ]
            if not formatted_balances and has_activity:
                formatted_balances = [{"currency": rate_cur, "balance": 0.0}]

            return {
                "found_in_ar": has_activity,
                "_score": (2 if (tx_count or link_count) else (1 if has_activity else 0)),
                "student_id": student_id,
                "workspace": ws,
                "module_level": eff_level,
                "academic_status": latest_status.status if latest_status else ("Active" if has_activity else None),
                "financial_status": fin_status if has_activity else None,
                "is_financial_hold": is_hold,
                "hold_reason": pc_hold.hold_reason if (pc_hold and pc_hold.is_held) else None,
                "is_sponsored": bool(merged.get("is_sponsored")),
                "sponsor_name": merged.get("sponsor_name") if merged.get("is_sponsored") else None,
                "balances": formatted_balances,
                "next_installment": next_installment,
                "statement_path": f"/statement?sid={student_id}&workspace={ws}",
            }


@router.get("/student-360/{student_id}")
def get_student_360(student_id: int, request: Request):
    user = _authorize_student_360(request)
    primary_ws = get_current_workspace()
    sib_ws = other_workspace(primary_ws)

    def _can_ws(ws: str) -> bool:
        if not is_workspace_configured(ws):
            return False
        ws_role = user.pg_role if ws == "pg" else user.ug_role
        return role_level(ws_role) > 0

    candidates = [ws for ws in (primary_ws, sib_ws) if _can_ws(ws)]
    if not candidates:
        raise HTTPException(status_code=403, detail="Your account does not have access to PG or UG A/R modules.")

    fawry_student = fawry_bridge.get_student(student_id, force_refresh=True)
    snapshots = [_collect_workspace_360(ws, student_id, fawry_student) for ws in candidates]
    best = max(snapshots, key=lambda snap: (snap["_score"], 1 if snap["workspace"] == primary_ws else 0))
    best.pop("_score", None)
    return best

# Form field -> student_master column, for the identity fields A/R lets you edit.
_IDENTITY_FIELDS = (
    ("name", "full_name"), ("arabic_name", "arabic_name"), ("college", "college"),
    ("program", "program"), ("national_id", "national_id"), ("email", "email"), ("personal_email", "personal_email"),
    ("mobile", "mobile"), ("guardian_name", "guardian_name"), ("guardian_mobile", "guardian_mobile"),
)


def _norm_text(value) -> Optional[str]:
    cleaned = clean_excel_str(value)
    return str(cleaned).strip() or None if cleaned is not None else None


def _save_identity_to_master(student_id: int, data: "MasterDataUpdate", norm_college: Optional[str]) -> None:
    """Write the identity fields the user changed to the shared student master
    (Student Payments). The program decides the level; the level chosen here counts when
    the program is empty or not on the clean list."""
    current = fawry_bridge.get_student(student_id, force_refresh=True)
    current_view = {
        "name": current.full_name if current else None,
        "arabic_name": current.arabic_name if current else None,
        "college": current.college if current else None,  # already the mapped code
        "program": current.program if current else None,
        "national_id": current.national_id if current else None,
        "email": current.email if current else None,
        "personal_email": current.personal_email if current else None,
        "mobile": current.mobile if current else None,
        "guardian_name": current.guardian_name if current else None,
        "guardian_mobile": current.guardian_mobile if current else None,
    }
    baseline = data.original if isinstance(data.original, dict) else current_view

    changes: dict[str, Optional[str]] = {}
    for field, column in _IDENTITY_FIELDS:
        if field == "national_id" and field not in data.model_fields_set:
            continue  # sent by a page opened before the form had this field
        submitted = norm_college if field == "college" else _norm_text(getattr(data, field, None))
        before = baseline.get(field)
        before = (
            map_college_code(before, STANDARD_COLLEGE_CODES) if field == "college" and before else _norm_text(before)
        )
        if field == "program":
            # An old name and its clean one are the same program, not a change.
            submitted, before = recognize_program(submitted).program, recognize_program(before).program
        if submitted != before:
            changes[column] = submitted

    # No level chosen: a new program that does not state one keeps the student's level.
    new_level = normalize_student_level(data.level) or (
        infer_student_level(current.level, program=current.program) if current else None
    )
    program = changes.get("program", current.program if current else None)
    if new_level and infer_student_level(current.level if current else None, program=program) != new_level:
        # Writing the program too replaces an old "(UG) name" whose tag says otherwise.
        # A known program still decides: the bridge then saves that program's level.
        if recognize_program(program).program:
            changes["program"] = recognize_program(program).program
        changes["level"] = new_level

    if changes or current is None:
        if current is None and "full_name" not in changes:
            changes["full_name"] = _norm_text(data.name)
        fawry_bridge.update_student_master_fields(student_id, changes)


@router.put("/profile/{student_id}")
def update_student_profile(student_id: int, data: MasterDataUpdate, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    assert_students_in_workspace(db, [student_id])
    student = fawry_bridge.ensure_ar_student_stub(db, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if data.level is not None and str(data.level).strip() != "":
        norm_level = normalize_student_level(data.level)
        if not norm_level:
            raise HTTPException(status_code=400, detail="Invalid academic level. Must be UG or PG.")
        student.level = known_program_level(data.program) or norm_level
    elif data.level == "":
        student.level = None

    if data.nationality is not None:
        student.nationality = clean_excel_str(data.nationality)
    if data.admit_year is not None and str(data.admit_year).strip() != "":
        try:
            ay_val = int(float(str(data.admit_year).strip()))
            if ay_val > 1900:
                student.admit_year = ay_val
        except (ValueError, TypeError):
            pass

    valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES) or STANDARD_COLLEGE_CODES
    norm_college = (
        map_college_code(data.college, valid_colleges)
        if data.college and str(data.college).strip()
        else None
    )

    if fawry_bridge.has_student_master_table():
        _save_identity_to_master(student_id, data, norm_college)
        # Identity lives only in the shared student master; drop any old A/R copies.
        student.name = None
        student.college = None
        student.program = None
        student.email = None
        student.mobile = None
        student.national_id = None
        student.arabic_name = None
        student.personal_email = None
        student.guardian_name = None
        student.guardian_mobile = None
    else:
        student.name = data.name
        student.college = norm_college
        student.program = recognize_program(data.program).program
        if "national_id" in data.model_fields_set:
            student.national_id = clean_excel_str(data.national_id)
        student.email = clean_excel_str(data.email)
        student.mobile = clean_excel_str(data.mobile)
        if data.arabic_name is not None:
            student.arabic_name = clean_excel_str(data.arabic_name)
        if data.personal_email is not None:
            student.personal_email = clean_excel_str(data.personal_email)
        if data.guardian_name is not None:
            student.guardian_name = clean_excel_str(data.guardian_name)
        if data.guardian_mobile is not None:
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
    get_static_lookups.cache_clear()
    return {"message": "Student data updated successfully"}

@router.post("/status/{student_id}")
def update_student_status(student_id: int, data: StatusUpdate, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    assert_students_in_workspace(db, [student_id])
    student = fawry_bridge.ensure_ar_student_stub(db, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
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
    # Always the current shared master record: an edit made in Student Payments a
    # moment ago must show here (no per-instance cache for a single student).
    fawry_future = in_background(fawry_bridge.get_student, student_id, True)  # overlaps the A/R read
    local_student = db.get(Student, student_id)
    fawry_student = fawry_future.result()
    if not local_student and not fawry_student:
        raise HTTPException(status_code=404, detail="Student not found")

    merged = fawry_bridge.merge_student_view(
        student_id,
        local_student,
        {student_id: fawry_student} if fawry_student else {},
    )
        
    # Check each currency on its own: an EGP credit must not offset USD tuition owed.
    balances: dict[str, float] = {}
    for cur, bal in (
        db.query(
            Transaction.currency,
            func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0),
        )
        .filter(Transaction.student_id == student_id)
        .group_by(Transaction.currency)
        .all()
    ):
        balances[(cur or "EGP").upper()] = balances.get((cur or "EGP").upper(), 0.0) + float(bal or 0.0)
    # Fawry payments are linked, not copied into transactions.
    for p in get_linked_payments(db, student_ids=[student_id]):
        balances[p.currency] = balances.get(p.currency, 0.0) - p.credit
    owed = [(cur, bal) for cur, bal in sorted(balances.items()) if bal > 0.01]

    if owed:
        detail = ", ".join(f"{bal:,.2f} {cur}" for cur, bal in owed)
        raise HTTPException(status_code=400, detail=f"Cannot issue clearance: outstanding balance of {detail}.")
        
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors
        
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=54, leftMargin=54, topMargin=54, bottomMargin=54, pageCompression=1)
        story = []
        styles = getSampleStyleSheet()
        
        title_style = ParagraphStyle('ClearanceTitle', parent=styles['Heading1'], fontSize=24, textColor=colors.HexColor('#0d47a1'), spaceAfter=20, alignment=1)
        body_style = ParagraphStyle('ClearanceBody', parent=styles['Normal'], fontSize=12, leading=20, spaceAfter=15)
        meta_style = ParagraphStyle('ClearanceMeta', parent=styles['Normal'], fontSize=11, leading=16, spaceAfter=8)
        footer_style = ParagraphStyle('ClearanceFooter', parent=styles['Normal'], fontSize=9, textColor=colors.grey, alignment=1)
        
        story.append(Paragraph("Finance Department", title_style))
        story.append(Paragraph("<b>FINANCIAL CLEARANCE CERTIFICATE</b>", ParagraphStyle('Sub', parent=title_style, fontSize=16, spaceAfter=30)))
        story.append(Spacer(1, 15))
        
        serial_no = f"CL-{student_id}-{datetime.date.today().strftime('%Y%m%d')}"
        story.append(Paragraph(f"<b>Certificate No:</b> {serial_no}", meta_style))
        story.append(Paragraph(f"<b>Date of Issue:</b> {datetime.date.today().strftime('%d %B %Y')}", meta_style))
        story.append(Spacer(1, 20))
        
        student_level = merged.get("level")
        body_text = (
            f"This is to officially certify that the student listed below has fully settled all financial accounts, tuition fees, and administrative charges with the Finance Department."
            f"<br/><br/><b>Student Name:</b> {escape_pdf_text(merged['name'])}"
            f"<br/><b>Student ID:</b> {student_id}"
            f"<br/><b>College / Department:</b> {escape_pdf_text(merged['college'] or '---')}{f' ({escape_pdf_text(student_level)})' if student_level else ''} - {escape_pdf_text(merged['program'] or '---')}"
            f"<br/><b>Current Status:</b> Account Fully Settled and Cleared (no outstanding balance in any currency)."
            f"<br/><br/>Accordingly, the student is hereby granted full financial clearance, and is cleared of any outstanding liabilities towards the University Accounts Receivable as of this date."
        )
        
        story.append(Paragraph(body_text, body_style))
        story.append(Spacer(1, 40))
        
        sig_data = [
            ["Prepared By:", "Approved By:"],
            ["________________________", "________________________"],
            ["Accounts Receivable Team", "Director of Finance"],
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
        story.append(Paragraph("<i>This is an official document issued by the Finance Office. Any alteration voids this certificate.</i>", footer_style))
        
        doc.build(story)
        pdf_bytes = buffer.getvalue()
        
        write_audit(db, current_user.username, "ISSUE_CLEARANCE", f"student_id={student_id}", "Generated Financial Clearance PDF")
        db.commit()
        
        fname = safe_filename(f"Clearance_{student_id}.pdf", "Clearance.pdf")
        return Response(content=pdf_bytes, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{fname}"'})
    except Exception:
        logger.exception("Failed to generate clearance PDF for student %s", student_id)
        raise HTTPException(status_code=500, detail="Failed to generate clearance certificate.")

@router.get("/export")
def export_all_students(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    local_by_id = {s.id: s for s in db.query(Student).all()}
    fawry_dir = fawry_bridge.get_student_directory()
    strict = is_strict_workspace_mode()
    expected_lvl = workspace_expected_level() if strict else None
    all_ids = sorted(set(local_by_id.keys()) | set(fawry_dir.keys()))
    if strict and expected_lvl:
        filtered_ids = []
        for sid in all_ids:
            if sid in local_by_id:
                filtered_ids.append(sid)
                continue
            fs = fawry_dir.get(sid)
            inferred = infer_student_level(fs.level, program=fs.program) if fs else None
            if inferred is None or inferred == expected_lvl:
                filtered_ids.append(sid)
        all_ids = filtered_ids
    if not all_ids:
        raise HTTPException(status_code=404, detail="No students found")
    rows = []
    for sid in all_ids:
        local_s = local_by_id.get(sid)
        m = fawry_bridge.merge_student_view(sid, local_s, fawry_dir)
        rows.append({
            "Student ID": m["id"],
            "Name": m["name"],
            "Level": m.get("level"),
            "Arabic Name": m["arabic_name"],
            "College": m["college"],
            "Program": m["program"],
            "Email": m["email"],
            "Personal Email": m["personal_email"],
            "Mobile": m["mobile"],
            "National ID": m["national_id"],
            "Guardian Name": m["guardian_name"],
            "Guardian Mobile": m["guardian_mobile"],
            "Nationality": m["nationality"],
            "Admit Year": m["admit_year"],
            "Price / Hr (EGP)": m["price_per_hr"],
            "Is Sponsored": m["is_sponsored"],
            "Sponsor Name": m["sponsor_name"],
            "Sibling ID": m["sibling_id"],
            "General Notes": m["general_notes"],
        })

    df = pd.DataFrame(rows)
    
    df = sanitize_dataframe_for_excel(df)
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Students")

    write_audit(db, current_user.username, "EXPORT_ALL_STUDENTS", "master_data", "Exported Master Data to Excel")
    db.commit()

    return Response(content=xlsx_bytes, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": "attachment; filename=All_Students_Master_Data.xlsx"})


@router.post("/financial_status/{student_id}")
def update_financial_status(student_id: int, req: FinancialStatusUpdate, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    assert_students_in_workspace(db, [student_id])
    student = fawry_bridge.ensure_ar_student_stub(db, student_id)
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
