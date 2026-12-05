from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from datetime import date
import pandas as pd
import io

from models import get_db, Student, write_audit, get_static_lookups
from api.auth import get_current_user, require_editor
from api.lookups import get_db_config_list
from config import VALID_COLLEGES, VALID_LEVELS, DEFAULT_YEAR
from helpers import clean_excel_str, map_college_code, normalize_student_level
from security import read_upload_bounded

router = APIRouter()

class RegisterStudentRequest(BaseModel):
    id: int
    name: str
    level: Optional[str] = "UG"
    arabic_name: Optional[str] = None
    college: str
    program: Optional[str] = None
    price_per_hr: Optional[float] = 0.0
    use_custom_rate: Optional[bool] = False
    email: Optional[str] = None
    personal_email: Optional[str] = None
    mobile: Optional[str] = None
    national_id: Optional[str] = None
    nationality: str = "Egyptian"
    birth_date: Optional[date] = None
    admit_year: int = DEFAULT_YEAR
    guardian_name: Optional[str] = None
    guardian_mobile: Optional[str] = None

@router.post("/")
def register_student(req: RegisterStudentRequest, current_user = Depends(require_editor), db: Session = Depends(get_db)):
        
    valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
    if req.college not in valid_colleges:
        raise HTTPException(status_code=400, detail=f"Invalid college code. Must be one of: {', '.join(valid_colleges)}")

    valid_levels = get_db_config_list(db, "VALID_LEVELS", VALID_LEVELS)
    norm_level = None
    if req.level is not None and str(req.level).strip() != "":
        norm_level = normalize_student_level(req.level)
        if not norm_level or norm_level not in valid_levels:
            raise HTTPException(status_code=400, detail=f"Invalid student level. Must be one of: {', '.join(valid_levels)}")
        
    existing = db.get(Student, req.id)
    if existing:
        raise HTTPException(status_code=400, detail=f"Student ID {req.id} already exists")
        
    new_student = Student(
        id=req.id,
        name=req.name,
        level=norm_level,
        arabic_name=clean_excel_str(req.arabic_name),
        college=req.college,
        program=req.program,
        price_per_hr=req.price_per_hr or 0.0,
        use_custom_rate=bool(req.use_custom_rate),
        email=clean_excel_str(req.email),
        personal_email=clean_excel_str(req.personal_email),
        mobile=clean_excel_str(req.mobile),
        national_id=clean_excel_str(req.national_id),
        nationality=req.nationality,
        admit_year=req.admit_year,
        birth_date=req.birth_date,
        guardian_name=clean_excel_str(req.guardian_name),
        guardian_mobile=clean_excel_str(req.guardian_mobile),
    )
    
    db.add(new_student)
    write_audit(db, current_user.username, "REGISTER_STUDENT", f"student_id={req.id}", req.name)
    db.commit()
    get_static_lookups.cache_clear()
    
    return {"message": f"Student '{req.name}' registered successfully"}

@router.post("/bulk")
def bulk_register(file: UploadFile = File(...), current_user = Depends(require_editor), db: Session = Depends(get_db)):
    contents = read_upload_bounded(file, max_bytes=25 * 1024 * 1024, allowed_exts=(".xlsx", ".xls"))
    try:
        df = pd.read_excel(io.BytesIO(contents), dtype=str)
        df.columns = [str(c).strip() for c in df.columns]
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Failed to read bulk registration Excel file: {e}")
        raise HTTPException(status_code=400, detail="Invalid Excel file format")
        
    valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
    valid_levels = get_db_config_list(db, "VALID_LEVELS", VALID_LEVELS)
    existing_students = {s.id: s for s in db.query(Student).all()}
    
    new_students = []
    updated_count = 0
    failed = []
    
    for i, row in df.iterrows():
        raw_id = clean_excel_str(row.get("Student ID", row.get("ID")))
        try:
            sid = int(raw_id) if raw_id else 0
        except ValueError:
            sid = 0
        orig = {k: (None if pd.isna(v) else v) for k, v in row.to_dict().items()}
        raw_college = row.get("College")
        college = map_college_code(raw_college, valid_colleges)
        
        if sid <= 0:
            orig["Error Reason"] = "Invalid ID"
            failed.append(orig)
            continue
            
        if college not in valid_colleges:
            orig["Error Reason"] = f"Invalid college '{college}'"
            failed.append(orig)
            continue

        raw_level = clean_excel_str(row.get("Level"))
        level = None
        if raw_level is not None:
            level = normalize_student_level(raw_level)
            if not level or level not in valid_levels:
                orig["Error Reason"] = f"Invalid level '{raw_level}' (expected PG or UG)"
                failed.append(orig)
                continue
            
        bd = pd.to_datetime(row.get("Birth Date"), errors="coerce")
        raw_price = clean_excel_str(row.get("Price / Hr (EGP)", row.get("Price Per Hr")))
        try:
            price = float(raw_price) if raw_price else 0.0
        except ValueError:
            price = 0.0
        has_price_col = "Price / Hr (EGP)" in df.columns or "Price Per Hr" in df.columns

        is_sponsored_raw = row.get("Is Sponsored")
        has_sponsored_col = "Is Sponsored" in df.columns
        is_sponsored = str(is_sponsored_raw).strip().lower() in ["true", "yes", "1", "y"] if pd.notna(is_sponsored_raw) else False
        sponsor = clean_excel_str(row.get("Sponsor Name"))
        notes = clean_excel_str(row.get("General Notes"))
        
        sib_raw = clean_excel_str(row.get("Sibling ID"))
        sib_id = int(sib_raw) if sib_raw and sib_raw.isdigit() else None

        name_val = clean_excel_str(row.get("Full Name", row.get("Name")))
        arabic_name = clean_excel_str(row.get("Arabic Name"))
        program_val = clean_excel_str(row.get("Program"))
        email_val = clean_excel_str(row.get("Email"))
        personal_email_val = clean_excel_str(row.get("Personal Email"))
        mobile_val = clean_excel_str(row.get("Mobile"))
        national_id_val = clean_excel_str(row.get("National ID"))
        nationality_val = clean_excel_str(row.get("Nationality"))
        admit_raw = clean_excel_str(row.get("Admit Year"))
        admit_year_val = int(admit_raw) if admit_raw and admit_raw.isdigit() else None
        guardian_name_val = clean_excel_str(row.get("Guardian Name"))
        guardian_mobile_val = clean_excel_str(row.get("Guardian Mobile"))
        
        if sid in existing_students:
            st = existing_students[sid]
            changed = False
            
            def set_if_changed(obj, attr, new_val):
                if getattr(obj, attr) != new_val:
                    setattr(obj, attr, new_val)
                    return True
                return False

            if name_val: changed |= set_if_changed(st, "name", name_val)
            if level is not None: changed |= set_if_changed(st, "level", level)
            if arabic_name is not None: changed |= set_if_changed(st, "arabic_name", arabic_name)
            changed |= set_if_changed(st, "college", college)
            if program_val is not None: changed |= set_if_changed(st, "program", program_val)
            if has_price_col and raw_price is not None: changed |= set_if_changed(st, "price_per_hr", price)
            
            if email_val is not None: changed |= set_if_changed(st, "email", email_val)
            if personal_email_val is not None: changed |= set_if_changed(st, "personal_email", personal_email_val)
            if mobile_val is not None: changed |= set_if_changed(st, "mobile", mobile_val)
            if national_id_val is not None: changed |= set_if_changed(st, "national_id", national_id_val)
            if nationality_val is not None: changed |= set_if_changed(st, "nationality", nationality_val)
            if admit_year_val is not None: changed |= set_if_changed(st, "admit_year", admit_year_val)
            if pd.notna(bd): changed |= set_if_changed(st, "birth_date", bd.date())
            if guardian_name_val is not None: changed |= set_if_changed(st, "guardian_name", guardian_name_val)
            if guardian_mobile_val is not None: changed |= set_if_changed(st, "guardian_mobile", guardian_mobile_val)
            
            if has_sponsored_col: changed |= set_if_changed(st, "is_sponsored", is_sponsored)
            if sponsor is not None: changed |= set_if_changed(st, "sponsor_name", sponsor)
            if notes is not None: changed |= set_if_changed(st, "general_notes", notes)
            if sib_id is not None: changed |= set_if_changed(st, "sibling_id", sib_id)
            
            if changed:
                updated_count += 1
        else:
            # Create new student
            new_student = Student(
                id=sid,
                name=name_val or "Unknown",
                level=level,
                arabic_name=arabic_name,
                college=college,
                program=program_val or "",
                price_per_hr=price,
                email=email_val,
                personal_email=personal_email_val,
                mobile=mobile_val,
                national_id=national_id_val,
                nationality=nationality_val or "Egyptian",
                admit_year=admit_year_val if admit_year_val is not None else (DEFAULT_YEAR if "Admit Year" in df.columns else None),
                birth_date=bd.date() if pd.notna(bd) else None,
                guardian_name=guardian_name_val,
                guardian_mobile=guardian_mobile_val,
                is_sponsored=is_sponsored,
                sponsor_name=sponsor,
                general_notes=notes,
                sibling_id=sib_id
            )
            new_students.append(new_student)
            existing_students[sid] = new_student # Prevent duplicates within the same file from causing errors
        
    if new_students or updated_count > 0:
        if new_students:
            db.add_all(new_students)
        write_audit(db, current_user.username, "BULK_UPSERT_STUDENTS", "bulk", f"{len(new_students)} new, {updated_count} updated")
        db.commit()
        get_static_lookups.cache_clear()
        
    return {
        "message": f"Processed successfully: {len(new_students)} new, {updated_count} updated.",
        "success_count": len(new_students) + updated_count,
        "failed_count": len(failed),
        "failed_rows": failed
    }
