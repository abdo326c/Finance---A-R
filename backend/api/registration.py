from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel
from typing import Any, Optional
from datetime import date
import pandas as pd
import io

from models import get_db, Student, write_audit, get_static_lookups
from api.auth import get_current_user, require_editor
from api.lookups import get_db_config_list
import fawry_bridge
from config import VALID_COLLEGES, VALID_LEVELS, get_config_value
from helpers import clean_excel_str, infer_admit_year_from_student_id, infer_student_level, map_college_code, normalize_student_level
from program_catalog import recognize_program
from security import read_upload_bounded
from workspace_guard import (
    build_rejection_payload,
    find_students_in_other_workspace,
    infer_explicit_program_level,
    is_strict_workspace_mode,
    validate_registration_for_workspace,
    workspace_expected_level,
)

router = APIRouter()

class RegisterStudentRequest(BaseModel):
    id: int
    name: Optional[str] = None
    level: Optional[str] = None
    arabic_name: Optional[str] = None
    college: Optional[str] = None
    program: Optional[str] = None
    price_per_hr: Optional[float] = 0.0
    use_custom_rate: Optional[bool] = False
    email: Optional[str] = None
    personal_email: Optional[str] = None
    mobile: Optional[str] = None
    national_id: Optional[str] = None
    nationality: str = "Egyptian"
    birth_date: Optional[date] = None
    admit_year: Optional[int] = None
    guardian_name: Optional[str] = None
    guardian_mobile: Optional[str] = None


def _clean_str(val: Any) -> Optional[str]:
    if val is None or pd.isna(val):
        return None
    s = str(val).strip()
    return s if s else None


def _sanitize_row(row_dict: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for k, v in row_dict.items():
        key = str(k)
        if v is None or pd.isna(v):
            clean[key] = None
        elif isinstance(v, (pd.Timestamp, date)):
            clean[key] = v.isoformat()
        elif hasattr(v, "item"):
            clean[key] = v.item()
        else:
            clean[key] = v
    return clean


def _parse_int_id(raw_id: Any) -> Optional[int]:
    if raw_id is None or pd.isna(raw_id):
        return None
    s = str(raw_id).strip()
    if not s:
        return None
    try:
        val = float(s)
        if not val.is_integer():
            return None
        sid = int(val)
        return sid if sid > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


@router.get("/lookup/{student_id}")
def lookup_student_for_registration(
    student_id: int,
    current_user=Depends(require_editor),
    db: Session = Depends(get_db),
):
    if student_id <= 0:
        raise HTTPException(status_code=400, detail="Student ID must be a positive number")

    local_student = db.get(Student, student_id)
    has_master = fawry_bridge.has_student_master_table()
    master_student = (
        fawry_bridge.get_student(student_id, force_refresh=True) if has_master else None
    )

    student_payload = None
    if master_student or local_student:
        student_payload = {
            "name": (master_student.full_name if master_student else local_student.name) or "",
            "college": (master_student.college if master_student else local_student.college) or "",
            "program": (master_student.program if master_student else local_student.program) or "",
            "email": (master_student.email if master_student else local_student.email) or "",
            "mobile": (master_student.mobile if master_student else local_student.mobile) or "",
            "national_id": (master_student.national_id if master_student else local_student.national_id) or "",
        }
        found = recognize_program(student_payload["program"])
        student_payload["program"] = found.program or ""

    return {
        "student_id": student_id,
        "exists_in_ar": local_student is not None,
        "exists_in_master": master_student is not None,
        "student": student_payload,
    }


@router.post("")  # also without the slash: a redirect would lose the session cookie behind the proxy
@router.post("/", include_in_schema=False)
def register_student(req: RegisterStudentRequest, current_user = Depends(require_editor), db: Session = Depends(get_db)):
    if req.id <= 0:
        raise HTTPException(status_code=400, detail="Student ID must be a positive number")
    if (req.price_per_hr or 0.0) < 0:
        raise HTTPException(status_code=400, detail="Price per credit hour cannot be negative")

    valid_levels = get_db_config_list(db, "VALID_LEVELS", VALID_LEVELS)
    strict = is_strict_workspace_mode()
    raw_level = req.level if (req.level is not None and str(req.level).strip() != "") else None
    if raw_level is not None:
        norm_level = normalize_student_level(raw_level)
        if not norm_level or norm_level not in valid_levels:
            raise HTTPException(status_code=400, detail=f"Invalid student level. Must be one of: {', '.join(valid_levels)}")
    elif strict:
        norm_level = workspace_expected_level()
    else:
        norm_level = infer_student_level(None, program=req.program) or "UG"

    if strict:
        mismatch = validate_registration_for_workspace(norm_level, req.program)
        if mismatch:
            raise HTTPException(status_code=400, detail=mismatch)

    existing = db.get(Student, req.id)
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Student ID {req.id} already exists in Finance A/R. Duplicate student IDs are not allowed.",
        )

    resolved_admit_year = (
        int(req.admit_year)
        if req.admit_year is not None and int(req.admit_year) > 0
        else (infer_admit_year_from_student_id(req.id) or int(get_config_value("DEFAULT_YEAR")))
    )
    valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
    has_master = fawry_bridge.has_student_master_table()

    if has_master:
        master_student = fawry_bridge.get_student(req.id, force_refresh=True)
        if master_student:
            if strict:
                mismatch = validate_registration_for_workspace(
                    norm_level,
                    req.program or master_student.program,
                )
                if mismatch:
                    raise HTTPException(status_code=400, detail=mismatch)
            # Already in Student Payments Database: link Finance A/R billing only without overwriting master
            effective_level = norm_level or infer_student_level(master_student.level, program=master_student.program)
            new_student = Student(
                id=req.id,
                level=effective_level,
                arabic_name=clean_excel_str(req.arabic_name),
                price_per_hr=req.price_per_hr or 0.0,
                use_custom_rate=bool(req.use_custom_rate),
                personal_email=clean_excel_str(req.personal_email),
                guardian_name=clean_excel_str(req.guardian_name),
                guardian_mobile=clean_excel_str(req.guardian_mobile),
                nationality=req.nationality,
                admit_year=resolved_admit_year,
                birth_date=req.birth_date,
            )
            db.add(new_student)
            write_audit(db, current_user.username, "LINK_AR_STUDENT", f"student_id={req.id}", master_student.full_name)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"Student ID {req.id} already exists in Finance A/R. Duplicate student IDs are not allowed.",
                )
            get_static_lookups.cache_clear()
            return {
                "message": f"Billing profile linked for existing student '{master_student.full_name}' (ID {req.id}).",
                "linked_existing_master": True,
            }

        clean_name = (req.name or "").strip()
        raw_college = (req.college or "").strip()
        clean_college = map_college_code(raw_college, valid_colleges) if raw_college else ""
        if not clean_name:
            raise HTTPException(status_code=400, detail="Full Name is required for new students")
        if clean_college not in valid_colleges:
            raise HTTPException(status_code=400, detail=f"Invalid college code. Must be one of: {', '.join(valid_colleges)}")

        inserted = fawry_bridge.insert_student_master_strict(
            student_id=req.id,
            full_name=clean_name,
            college=clean_college,
            program=req.program,
            level=norm_level,
            email=req.email,
            mobile=req.mobile,
            national_id=req.national_id,
            source="Finance A/R",
            arabic_name=clean_excel_str(req.arabic_name),
            personal_email=clean_excel_str(req.personal_email),
            guardian_name=clean_excel_str(req.guardian_name),
            guardian_mobile=clean_excel_str(req.guardian_mobile),
        )
        if not inserted:
            raise HTTPException(
                status_code=409,
                detail=f"Student ID {req.id} already exists in Student Payments Database. Duplicate student IDs are not allowed.",
            )

        new_student = Student(
            id=req.id,
            level=norm_level,
            arabic_name=clean_excel_str(req.arabic_name),
            price_per_hr=req.price_per_hr or 0.0,
            use_custom_rate=bool(req.use_custom_rate),
            personal_email=clean_excel_str(req.personal_email),
            guardian_name=clean_excel_str(req.guardian_name),
            guardian_mobile=clean_excel_str(req.guardian_mobile),
            nationality=req.nationality,
            admit_year=resolved_admit_year,
            birth_date=req.birth_date,
        )
        db.add(new_student)
        write_audit(db, current_user.username, "REGISTER_STUDENT", f"student_id={req.id}", clean_name)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail=f"Student ID {req.id} already exists in Finance A/R. Duplicate student IDs are not allowed.",
            )
        get_static_lookups.cache_clear()
        return {"message": f"Student '{clean_name}' registered successfully", "linked_existing_master": False}

    clean_name = (req.name or "").strip()
    raw_college = (req.college or "").strip()
    clean_college = map_college_code(raw_college, valid_colleges) if raw_college else ""
    if not clean_name:
        raise HTTPException(status_code=400, detail="Full Name is required for new students")
    if clean_college not in valid_colleges:
        raise HTTPException(status_code=400, detail=f"Invalid college code. Must be one of: {', '.join(valid_colleges)}")

    new_student = Student(
        id=req.id,
        name=clean_name,
        level=norm_level,
        arabic_name=clean_excel_str(req.arabic_name),
        college=clean_college,
        program=recognize_program(req.program).program,
        price_per_hr=req.price_per_hr or 0.0,
        use_custom_rate=bool(req.use_custom_rate),
        email=clean_excel_str(req.email),
        personal_email=clean_excel_str(req.personal_email),
        mobile=clean_excel_str(req.mobile),
        national_id=clean_excel_str(req.national_id),
        nationality=req.nationality,
        admit_year=resolved_admit_year,
        birth_date=req.birth_date,
        guardian_name=clean_excel_str(req.guardian_name),
        guardian_mobile=clean_excel_str(req.guardian_mobile),
    )
    db.add(new_student)
    write_audit(db, current_user.username, "REGISTER_STUDENT", f"student_id={req.id}", clean_name)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"Student ID {req.id} already exists in Finance A/R. Duplicate student IDs are not allowed.",
        )
    get_static_lookups.cache_clear()

    return {"message": f"Student '{clean_name}' registered successfully", "linked_existing_master": False}

@router.post("/bulk")
def bulk_register(file: UploadFile = File(...), current_user = Depends(require_editor), db: Session = Depends(get_db)):
    contents = read_upload_bounded(file, max_bytes=25 * 1024 * 1024, allowed_exts=(".xlsx", ".xls"))
    try:
        df = pd.read_excel(io.BytesIO(contents))
        df.dropna(how="all", inplace=True)
        df.columns = [str(c).strip() for c in df.columns]
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Failed to read bulk registration Excel file: {e}")
        raise HTTPException(status_code=400, detail="Invalid Excel file format")

    valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
    valid_levels = get_db_config_list(db, "VALID_LEVELS", VALID_LEVELS)
    # Read only the students in this file: their A/R rows, and their Fawry master
    # rows fresh from Fawry (not the whole tables).
    id_col = "Student ID" if "Student ID" in df.columns else "ID"
    file_ids = sorted({sid for sid in (_parse_int_id(v) for v in df.get(id_col, pd.Series(dtype=object)).tolist()) if sid is not None})
    existing_ar_ids: set[int] = set()
    for i in range(0, len(file_ids), 500):
        existing_ar_ids.update(r[0] for r in db.query(Student.id).filter(Student.id.in_(file_ids[i:i + 500])).all())
    use_fawry_master = fawry_bridge.has_student_master_table()
    fawry_dir = fawry_bridge.get_students_by_ids(file_ids, fresh=True) if use_fawry_master else {}
    strict = is_strict_workspace_mode()

    if strict and len(df) > 0:
        expected_lvl = workspace_expected_level()
        in_other_map = find_students_in_other_workspace(file_ids)
        module_rejected: list[dict] = []
        for _, row in df.iterrows():
            raw_id = row.get("Student ID") if "Student ID" in df.columns else row.get("ID")
            sid_pre = _parse_int_id(raw_id)
            if sid_pre is None:
                continue
            raw_lvl_pre = clean_excel_str(row.get("Level"))
            prog_pre = clean_excel_str(row.get("Program"))
            master_prog_pre = fawry_dir[sid_pre].program if (use_fawry_master and sid_pre in fawry_dir) else None
            name_pre = clean_excel_str(row.get("Full Name", row.get("Name"))) or (
                fawry_dir[sid_pre].full_name if (use_fawry_master and sid_pre in fawry_dir) else ""
            )
            reason_pre = validate_registration_for_workspace(raw_lvl_pre, prog_pre or master_prog_pre)
            if not reason_pre and sid_pre in in_other_map and raw_lvl_pre is None:
                sib_info = in_other_map[sid_pre]
                sib_code = str(sib_info["workspace"]).upper()
                reason_pre = (
                    f"Student {sid_pre} is already registered in {sib_code} and row has blank Level. "
                    f"Set Level='{expected_lvl}' explicitly if enrolling a graduate into {expected_lvl}."
                )
            elif not reason_pre and raw_lvl_pre is None:
                prog_lvl = infer_explicit_program_level(prog_pre or master_prog_pre)
                if prog_lvl and prog_lvl != expected_lvl:
                    reason_pre = f"Program '{prog_pre or master_prog_pre}' belongs to {prog_lvl}, not {expected_lvl}."
            if reason_pre:
                module_rejected.append({
                    "student_id": sid_pre,
                    "name": name_pre,
                    "reason": reason_pre,
                    "other_workspace": ("pg" if expected_lvl == "UG" else "ug") if (sid_pre in in_other_map or raw_lvl_pre) else None,
                })
        if module_rejected:
            raise HTTPException(
                status_code=400,
                detail=build_rejection_payload(
                    f"Upload rejected: {len(module_rejected)} row(s) do not belong to the {expected_lvl} module. Nothing was registered.",
                    module_rejected,
                ),
            )
    # New students go into Fawry's student master in one batch after the loop.
    pending_master: list[tuple[dict, Student, dict]] = []

    seen_in_file: set[int] = set()
    new_students = []
    new_count = 0
    linked_count = 0
    failed = []

    for _, row in df.iterrows():
        orig = _sanitize_row(row.to_dict())
        raw_id = row.get("Student ID") if "Student ID" in df.columns else row.get("ID")
        sid = _parse_int_id(raw_id)

        if sid is None:
            orig["Error Reason"] = "Invalid Student ID"
            failed.append(orig)
            continue

        if sid in seen_in_file:
            orig["Error Reason"] = "Duplicate Student ID inside uploaded file"
            failed.append(orig)
            continue

        if sid in existing_ar_ids:
            orig["Error Reason"] = "Student ID already exists in Finance A/R (duplicates are not allowed)"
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

        raw_price = row.get("Price / Hr (EGP)") if "Price / Hr (EGP)" in df.columns else row.get("Price Per Hr")
        try:
            if raw_price is None or pd.isna(raw_price) or str(raw_price).strip() == "":
                price = 0.0
            else:
                price = float(str(raw_price).replace(",", "").strip())
            if price < 0:
                raise ValueError("negative")
        except (ValueError, TypeError):
            orig["Error Reason"] = "Invalid Price Per Hr"
            failed.append(orig)
            continue

        raw_admit = row.get("Admit Year")
        try:
            if raw_admit is not None and not pd.isna(raw_admit) and str(raw_admit).strip() != "":
                admit_year = int(float(str(raw_admit).strip()))
            else:
                admit_year = infer_admit_year_from_student_id(sid) or int(get_config_value("DEFAULT_YEAR"))
        except (ValueError, TypeError):
            orig["Error Reason"] = f"Invalid Admit Year '{raw_admit}'"
            failed.append(orig)
            continue

        bd = pd.to_datetime(row.get("Birth Date"), errors="coerce")
        is_sponsored_raw = row.get("Is Sponsored", False)
        is_sponsored = str(is_sponsored_raw).strip().lower() in ["true", "yes", "1", "y"] if pd.notna(is_sponsored_raw) else False
        sponsor = _clean_str(row.get("Sponsor Name"))
        notes = _clean_str(row.get("General Notes"))
        nationality_val = _clean_str(row.get("Nationality")) or "Egyptian"

        sib_raw = row.get("Sibling ID")
        sib_id = _parse_int_id(sib_raw)

        name_val = clean_excel_str(row.get("Full Name", row.get("Name"))) or ""
        arabic_name_val = clean_excel_str(row.get("Arabic Name"))
        raw_college_str = clean_excel_str(row.get("College", row.get("Department")))
        college = map_college_code(raw_college_str, valid_colleges) if raw_college_str else ""
        prog_val = clean_excel_str(row.get("Program"))
        email_val = clean_excel_str(row.get("Email"))
        personal_email_val = clean_excel_str(row.get("Personal Email"))
        mobile_val = clean_excel_str(row.get("Mobile"))
        nid_val = clean_excel_str(row.get("National ID"))
        guardian_name_val = clean_excel_str(row.get("Guardian Name"))
        guardian_mobile_val = clean_excel_str(row.get("Guardian Mobile"))

        in_master = use_fawry_master and (sid in fawry_dir)
        if level is None:
            if strict:
                level = workspace_expected_level()
            else:
                master_prog = fawry_dir[sid].program if in_master else None
                level = infer_student_level(fawry_dir[sid].level if in_master else None, program=prog_val or master_prog)

        if in_master:
            # Already in Student Payments Database: Name & College are optional and master row is never overwritten
            new_student = Student(
                id=sid,
                name=None,
                level=level,
                arabic_name=arabic_name_val,
                college=None,
                program=None,
                price_per_hr=price,
                email=None,
                personal_email=personal_email_val,
                mobile=None,
                national_id=None,
                nationality=nationality_val,
                admit_year=admit_year,
                birth_date=bd.date() if pd.notna(bd) else None,
                guardian_name=guardian_name_val,
                guardian_mobile=guardian_mobile_val,
                is_sponsored=is_sponsored,
                sponsor_name=sponsor,
                general_notes=notes,
                sibling_id=sib_id,
            )
            seen_in_file.add(sid)
            new_students.append(new_student)
            linked_count += 1
        else:
            if college not in valid_colleges:
                orig["Error Reason"] = f"Invalid college '{college}'"
                failed.append(orig)
                continue
            if not name_val:
                orig["Error Reason"] = "Missing student Name"
                failed.append(orig)
                continue

            new_student = Student(
                id=sid,
                name=None if use_fawry_master else name_val,
                level=level,
                arabic_name=arabic_name_val,
                college=None if use_fawry_master else college,
                program=None if use_fawry_master else (recognize_program(prog_val).program or ""),
                price_per_hr=price,
                email=None if use_fawry_master else email_val,
                personal_email=personal_email_val,
                mobile=None if use_fawry_master else mobile_val,
                national_id=None if use_fawry_master else nid_val,
                nationality=nationality_val,
                admit_year=admit_year,
                birth_date=bd.date() if pd.notna(bd) else None,
                guardian_name=guardian_name_val,
                guardian_mobile=guardian_mobile_val,
                is_sponsored=is_sponsored,
                sponsor_name=sponsor,
                general_notes=notes,
                sibling_id=sib_id,
            )
            seen_in_file.add(sid)
            if use_fawry_master:
                pending_master.append(({
                    "student_id": sid, "full_name": name_val, "college": college, "program": prog_val, "level": level,
                    "email": email_val, "mobile": mobile_val, "national_id": nid_val,
                    "arabic_name": arabic_name_val, "personal_email": personal_email_val,
                    "guardian_name": guardian_name_val, "guardian_mobile": guardian_mobile_val,
                }, new_student, orig))
            else:
                new_students.append(new_student)
                new_count += 1

    if pending_master:
        inserted = fawry_bridge.insert_student_master_strict_many([m for m, _, _ in pending_master], source="Finance A/R")
        for master_row, new_student, orig in pending_master:
            if master_row["student_id"] in inserted:
                new_students.append(new_student)
                new_count += 1
            else:
                orig["Error Reason"] = "Student ID already exists in Student Payments Database (duplicates are not allowed)"
                failed.append(orig)

    if new_students:
        db.add_all(new_students)
        write_audit(
            db,
            current_user.username,
            "BULK_REGISTER_STUDENTS",
            "bulk",
            f"{new_count} new, {linked_count} linked from Student Payments Database, {len(failed)} rejected",
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="Duplicate Student ID encountered while saving batch.")
        get_static_lookups.cache_clear()

    return {
        "message": f"Processed: {new_count} new registered, {linked_count} linked from Student Payments Database, {len(failed)} rejected.",
        "success_count": new_count + linked_count,
        "new_count": new_count,
        "linked_count": linked_count,
        "failed_count": len(failed),
        "failed_rows": failed,
    }
