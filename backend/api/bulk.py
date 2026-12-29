"""Bulk uploads: templates and the upload endpoint (PowerCampus import is in bulk_powercampus).

Each upload type has its own handler in bulk_students, bulk_scholarships or
bulk_ledger. This module reads the sheet, prepares the students in it and
hands over to the handler.
"""
import io
import datetime
import logging
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import Response
from sqlalchemy.orm import Session

from models import get_db, Student
from api.auth import get_current_user, require_editor
import fawry_bridge
from config import MAX_BULK_ROWS
from helpers import (
    new_batch_id,
    bulk_insert_student_stubs,
    get_active_academic_period,
    infer_admit_year_from_student_id,
    infer_student_level,
)
from export_utils import dataframe_to_compressed_excel
from security import read_upload_bounded, safe_filename

from api import bulk_ledger, bulk_scholarships, bulk_students
from api.bulk_common import BulkContext, TEMPLATES
from api.bulk_powercampus import router as _powercampus_router
from workspace_guard import (
    build_rejection_payload,
    check_students_for_workspace,
    is_strict_workspace_mode,
    validate_registration_for_workspace,
    workspace_expected_level,
)

logger = logging.getLogger(__name__)

router = APIRouter()
router.include_router(_powercampus_router)

_HANDLERS = {
    "Update Student Rates": bulk_students.handle_update_student_rates,
    "Update Student Master Data": bulk_students.handle_update_student_master_data,
    "Update Student Level": bulk_students.handle_update_student_master_data,
    "Bulk Academic Status": bulk_students.handle_academic_status,
    "Bulk Financial Status": bulk_students.handle_financial_status,
    "Bulk Siblings": bulk_students.handle_siblings,
    "Bulk Sponsors": bulk_students.handle_sponsors,
    "Bulk Scholarships": bulk_scholarships.handle_scholarships,
    "Bulk Invoices (Tuition)": bulk_ledger.handle_tuition_invoices,
}
# Bulk Payments, Bulk Other Fees, Credit Hours Adjustments, General Adjustments
_DEFAULT_HANDLER = bulk_ledger.handle_ledger_rows


@router.get("/template/{b_type}")
def get_template(b_type: str, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if b_type not in TEMPLATES:
        raise HTTPException(status_code=400, detail="Invalid template type.")
    active_period = get_active_academic_period(db)
    row = dict(TEMPLATES[b_type])
    if "Date" in row:
        row["Date"] = datetime.date.today().isoformat()
    if "Term" in row:
        row["Term"] = active_period["term"]
    if "Year" in row:
        row["Year"] = active_period["tx_year"]

    df = pd.DataFrame([row])
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Template")
    tpl_fname = safe_filename(f"Tpl_{b_type}.xlsx", "Template.xlsx")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{tpl_fname}"'}
    )

@router.post("/upload")
def process_bulk_upload(
    b_type: str = Form(...),
    file: UploadFile = File(...),
    use_active_period: bool = Form(True),
    current_user = Depends(require_editor),
    db: Session = Depends(get_db)
):
    if b_type not in TEMPLATES:
        raise HTTPException(status_code=400, detail="Invalid bulk type.")

    contents = read_upload_bounded(file, max_bytes=25 * 1024 * 1024, allowed_exts=(".xlsx", ".xls"))
    try:
        # Cap reading at MAX_BULK_ROWS + 1 to prevent 7-minute hangs on 1M-row formatted Excel files
        df_raw = pd.read_excel(
            io.BytesIO(contents),
            nrows=MAX_BULK_ROWS + 1,
            dtype={
                "Mobile": str,
                "mobile": str,
                "Phone": str,
                "phone": str,
                "Guardian Mobile": str,
                "Guardian_Mobile": str,
                "guardian_mobile": str,
                "National ID": str,
                "National_ID": str,
                "national_id": str,
            },
        )
        # Drop completely empty rows caused by Excel formatting
        df_raw.dropna(how='all', inplace=True)
    except Exception:
        logger.warning("Failed to read Excel upload for bulk type %s", b_type)
        raise HTTPException(status_code=400, detail="Failed to read Excel file.")
        
    df_raw.columns = [str(c).strip() for c in df_raw.columns]
    
    for col in ["Amount","Hours","Billing Hours","Credit Hours","CH","Total Hours","Remedial_Hours","Remedial Hours","Remedial CH","Remedial","Hours_Delta","Fee Amount","Debit","Credit","New_Price_Per_Hr"]:
        if col in df_raw.columns:
            df_raw[col] = pd.to_numeric(
                df_raw[col].astype(str).str.replace(",","").str.strip(), errors="coerce"
            ).fillna(0.0)
            
    if len(df_raw) > MAX_BULK_ROWS:
        raise HTTPException(status_code=400, detail=f"File has {len(df_raw)} rows — limit is {MAX_BULK_ROWS}. Split the file.")
        
    batch_id = new_batch_id("BCH")
    total = len(df_raw)
    
    student_ids_in_file = []
    for col in ["ID", "id", "Student ID", "student id"]:
        if col in df_raw.columns:
            student_ids_in_file = df_raw[col].dropna().astype(int).unique().tolist()
            break
            
    fawry_dir = fawry_bridge.get_student_directory()
    strict = is_strict_workspace_mode()

    if strict and student_ids_in_file:
        row_violations: list[dict] = []
        id_col_name = next((c for c in ("ID", "id", "Student ID", "student id") if c in df_raw.columns), None)
        lvl_col_name = next((c for c in ("Level", "level", "Academic Level") if c in df_raw.columns), None)
        prog_col_name = next((c for c in ("Program", "program") if c in df_raw.columns), None)
        if id_col_name and (lvl_col_name or prog_col_name):
            for _, row in df_raw.iterrows():
                raw_sid = row.get(id_col_name)
                if pd.isna(raw_sid):
                    continue
                try:
                    sid_val = int(float(raw_sid))
                except (ValueError, TypeError):
                    continue
                raw_lvl = None if not lvl_col_name or pd.isna(row.get(lvl_col_name)) else str(row.get(lvl_col_name)).strip()
                raw_prog = None if not prog_col_name or pd.isna(row.get(prog_col_name)) else str(row.get(prog_col_name)).strip()
                reason = validate_registration_for_workspace(raw_lvl, raw_prog)
                if reason:
                    fs = fawry_dir.get(sid_val)
                    row_violations.append({
                        "student_id": sid_val,
                        "name": getattr(fs, "full_name", None) or f"Student {sid_val}",
                        "other_workspace": None,
                        "reason": reason,
                    })

        ws_violations = check_students_for_workspace(db, student_ids_in_file, fawry_dir)
        seen_keys: set[tuple] = set()
        all_violations: list[dict] = []
        for v in row_violations + ws_violations:
            key = (v["student_id"], v["reason"])
            if key not in seen_keys:
                seen_keys.add(key)
                all_violations.append(v)

        if all_violations:
            expected_lvl = workspace_expected_level()
            raise HTTPException(
                status_code=400,
                detail=build_rejection_payload(
                    f"Upload rejected: {len(all_violations)} student(s) cannot be processed in the {expected_lvl} module. Nothing was posted.",
                    all_violations,
                ),
            )

    if student_ids_in_file:
        # Chunk the IN clause (500 per batch for SQLite/Turso bind-limit safety)
        all_students = {}
        student_objs = {}
        chunk_size = 500
        for i in range(0, len(student_ids_in_file), chunk_size):
            chunk = student_ids_in_file[i:i+chunk_size]
            for s in db.query(Student).filter(Student.id.in_(chunk)).all():
                all_students[s.id] = s.price_per_hr
                student_objs[s.id] = s
        missing_fawry_stub_rows = (
            []
            if strict
            else [
                {
                    "id": int(sid),
                    "level": infer_student_level(fawry_dir[int(sid)].level, program=fawry_dir[int(sid)].program),
                    "price_per_hr": 0.0,
                    "admit_year": infer_admit_year_from_student_id(int(sid)),
                }
                for sid in student_ids_in_file
                if int(sid) not in all_students and int(sid) in fawry_dir
            ]
        )
        if missing_fawry_stub_rows:
            bulk_insert_student_stubs(db, missing_fawry_stub_rows)
            for row_d in missing_fawry_stub_rows:
                all_students[row_d["id"]] = 0.0
                student_objs[row_d["id"]] = Student(
                    id=row_d["id"],
                    level=row_d["level"],
                    price_per_hr=0.0,
                    admit_year=row_d["admit_year"],
                )
    else:
        all_students = {}
        student_objs = {}
    active_period = get_active_academic_period(db)
    failed = []
    success = 0
    extra_summary = {}
    
    ctx = BulkContext(
        b_type=b_type, use_active_period=use_active_period, current_user=current_user, db=db,
        df_raw=df_raw, batch_id=batch_id, total=total, student_ids_in_file=student_ids_in_file,
        fawry_dir=fawry_dir, all_students=all_students, student_objs=student_objs,
        active_period=active_period, failed=failed, success=success, extra_summary=extra_summary,
    )
    _HANDLERS.get(b_type, _DEFAULT_HANDLER)(ctx)
    success, extra_summary = ctx.success, ctx.extra_summary

    safe_failed = []
    for r in failed:
        safe_row = {}
        for k, v in r.items():
            if pd.isna(v):
                safe_row[k] = None
            elif hasattr(v, "isoformat"):
                safe_row[k] = v.isoformat()
            elif hasattr(v, "item"):
                try:
                    safe_row[k] = v.item()
                except:
                    safe_row[k] = str(v)
            else:
                safe_row[k] = v
        safe_failed.append(safe_row)

    return {
        "success_count": success,
        "failed_count": len(safe_failed),
        "failed_rows": safe_failed,
        "batch_id": batch_id,
        **extra_summary,
    }
