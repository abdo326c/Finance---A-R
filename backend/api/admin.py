import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session
from sqlalchemy import func
from pydantic import BaseModel
from typing import List, Optional
from fastapi import Query
import pandas as pd
import io

from models import get_db, Student, StudentScholarship, AuditLog, write_audit, get_static_lookups
from api.auth import get_current_user, require_admin, hash_pw
from auth_store import PRIMARY_ADMIN_EMAIL, VALID_ROLES, get_auth_store, normalize_role
import fawry_bridge
from security import read_upload_bounded

logger = logging.getLogger(__name__)

VALID_USER_ROLES = set(VALID_ROLES)

router = APIRouter()

class UserCreate(BaseModel):
    username: str
    password: str
    role: str

class UserUpdate(BaseModel):
    role: str
    is_active: bool
    password: Optional[str] = None

@router.get("/users")
def get_users(current_user = Depends(require_admin)):
    return get_auth_store().list_users()

@router.post("/users")
def create_user(data: UserCreate, current_user = Depends(require_admin), db: Session = Depends(get_db)):
    norm_email = data.username.strip().lower()
    if not norm_email or "@" not in norm_email:
        raise HTTPException(status_code=400, detail="Valid email is required")

    norm_role = normalize_role(data.role)
    if norm_role not in VALID_USER_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(sorted(VALID_USER_ROLES))}")
    if len(data.password or "") < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    if norm_email == PRIMARY_ADMIN_EMAIL and current_user.email.lower().strip() != PRIMARY_ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Only the primary admin can modify the primary admin account.")

    auth_store = get_auth_store()
    if auth_store.get_login_by_email(norm_email):
        raise HTTPException(status_code=400, detail="Email already exists")

    auth_store.create_user(norm_email, hash_pw(data.password), norm_role, current_user.email)
    write_audit(db, current_user.username, "CREATE_USER", f"username={norm_email}", f"Created new user with role={norm_role}")
    db.commit()
    return {"message": "User created successfully"}

@router.put("/users/{user_id}")
def update_user(user_id: str, data: UserUpdate, current_user = Depends(require_admin), db: Session = Depends(get_db)):
    norm_role = normalize_role(data.role)
    if norm_role not in VALID_USER_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(sorted(VALID_USER_ROLES))}")

    auth_store = get_auth_store()
    record = auth_store.get_user_by_id_or_email(user_id)
    if not record:
        raise HTTPException(status_code=404, detail="User not found")

    target_email = record.email.lower().strip()
    is_primary = target_email == PRIMARY_ADMIN_EMAIL
    if is_primary:
        if data.password is not None and data.password != "" and current_user.email.lower().strip() != PRIMARY_ADMIN_EMAIL:
            raise HTTPException(status_code=403, detail="Only the primary admin can change the primary admin account password.")
        if not data.is_active or norm_role != "admin":
            raise HTTPException(status_code=400, detail="Primary Admin account cannot be deactivated or demoted.")

    if target_email == current_user.email.lower().strip() and (not data.is_active or norm_role != "admin"):
        raise HTTPException(status_code=400, detail="You cannot deactivate or demote your own admin account.")

    resolved_current = auth_store.resolve_auth_user(record)
    if resolved_current.role == "admin" and resolved_current.is_active and (norm_role != "admin" or not data.is_active):
        if auth_store.count_other_active_admins(target_email) == 0:
            raise HTTPException(status_code=400, detail="Cannot remove or deactivate the last active admin.")

    if data.password is not None and data.password != "":
        if len(data.password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    should_revoke = (
        norm_role != resolved_current.role
        or bool(data.is_active) != bool(resolved_current.is_active)
        or bool(data.password)
    )

    auth_store.update_user(
        user_id=record.id,
        email=target_email,
        role=norm_role,
        is_active=bool(data.is_active),
        actor_email=current_user.email,
        new_password_hash=hash_pw(data.password) if data.password else None,
        revoke_sessions=should_revoke,
    )

    write_audit(db, current_user.username, "UPDATE_USER", f"user_id={record.id}", f"Updated {target_email} (role={norm_role}, active={bool(data.is_active)})")
    db.commit()
    return {"message": "User updated successfully"}

@router.post("/fixes/college-names")
def fix_college_names(current_user = Depends(require_admin), db: Session = Depends(get_db)):
    fixed = 0
    students = db.query(Student).all()
    for s in students:
        if s.college:
            clean = s.college.strip().upper()
            if clean != s.college:
                s.college = clean
                fixed += 1
                
    if fixed > 0:
        write_audit(db, current_user.username, "DB_FIX", "college_names", f"Fixed {fixed} records")
        db.commit()
        
    return {"message": f"Fixed {fixed} college names."}

@router.post("/fixes/scholarships")
def fix_scholarships(current_user = Depends(require_admin), db: Session = Depends(get_db)):
    fixed = 0
    scholarships = db.query(StudentScholarship).all()
    for ss in scholarships:
        if ss.percentage <= 1.0 and ss.percentage > 0:
            ss.percentage = round(ss.percentage * 100.0, 4)
            fixed += 1
            
    if fixed > 0:
        write_audit(db, current_user.username, "DB_FIX", "scholarship_percentages", f"Converted {fixed} records")
        db.commit()
        
    return {"message": f"Converted {fixed} scholarship percentages."}


@router.post("/fixes/deduplicate-students")
def deduplicate_students(current_user = Depends(require_admin), db: Session = Depends(get_db)):
    if not fawry_bridge.has_student_master_table():
        raise HTTPException(
            status_code=400,
            detail="Fawry Query student_master database is not connected. Configure AUTH_TURSO_DATABASE_URL first.",
        )

    students = db.query(Student).all()
    to_push = []
    cleared = 0
    for s in students:
        has_identity = any([s.name, s.college, s.program, s.email, s.mobile, s.national_id])
        if not has_identity:
            continue
        to_push.append({
            "student_id": s.id,
            "full_name": s.name or f"Student {s.id}",
            "college": s.college,
            "program": s.program,
            "email": s.email,
            "mobile": s.mobile,
            "national_id": s.national_id,
            "source": "Finance A/R Migration",
        })

    synced = fawry_bridge.bulk_upsert_student_master_missing(to_push) if to_push else 0
    for s in students:
        if any([s.name, s.college, s.program, s.email, s.mobile, s.national_id]):
            s.name = None
            s.college = None
            s.program = None
            s.email = None
            s.mobile = None
            s.national_id = None
            cleared += 1

    if cleared > 0 or synced > 0:
        write_audit(
            db,
            current_user.username,
            "DEDUPLICATE_STUDENTS",
            "students",
            f"Synced {synced} missing profiles to Fawry student_master and cleared {cleared} duplicated local rows",
        )
        db.commit()
        get_static_lookups.cache_clear()
        fawry_bridge.invalidate_student_cache()

    return {
        "synced_to_fawry": synced,
        "deduplicated_rows": cleared,
        "message": f"Synced {synced} missing student(s) to Fawry Query and removed duplicated identity data from {cleared} local row(s).",
    }

@router.get("/fixes/template")
def download_template(current_user = Depends(require_admin)):
    sample_data = {
        "ID": [211000224, 211001595],
        "Dimension": [
            "Academic||||||||EAS (AC02)|Civil and Infrastructure|211000224|Spring|",
            "Academic||||||||BA (AC02)|General Business|211001595|Fall|"
        ]
    }
    df_sample = pd.DataFrame(sample_data)
    
    template_buffer = io.BytesIO()
    with pd.ExcelWriter(template_buffer, engine='openpyxl') as writer:
        df_sample.to_excel(writer, index=False, sheet_name='D365_Template')
        
    from fastapi.responses import Response
    return Response(
        content=template_buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=D365_Students_Dimensions_Template.xlsx"}
    )

@router.post("/fixes/bulk-dimensions")
def bulk_update_dimensions(file: UploadFile = File(...), current_user = Depends(require_admin), db: Session = Depends(get_db)):
    content = read_upload_bounded(file, max_bytes=15 * 1024 * 1024, allowed_exts=(".xlsx",))

    try:
        df = pd.read_excel(io.BytesIO(content), engine='openpyxl')

        if 'ID' not in df.columns or 'Dimension' not in df.columns:
            raise HTTPException(status_code=400, detail="File must contain exactly two columns named 'ID' and 'Dimension'")

        update_list = []
        for _, row in df.iterrows():
            if pd.isna(row['ID']) or pd.isna(row['Dimension']):
                continue

            student_id = int(row['ID'])
            dimension_val = str(row['Dimension']).strip()

            if student_id > 0 and dimension_val and dimension_val.lower() != 'nan':
                update_list.append({
                    "id": student_id,
                    "financial_dimension": dimension_val
                })

        if update_list:
            chunk_size = 2000
            for i in range(0, len(update_list), chunk_size):
                chunk = update_list[i:i+chunk_size]
                db.bulk_update_mappings(Student, chunk)
                db.commit()

            write_audit(db, current_user.username, "BULK_UPDATE_DIMENSIONS", "students", f"Updated {len(update_list)} dimensions")
            db.commit()
            return {"message": f"Successfully updated financial dimensions for {len(update_list)} students!"}
        else:
            return {"message": "No valid data found in the uploaded file.", "warning": True}

    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Bulk update dimensions failed")
        raise HTTPException(status_code=500, detail="Failed to process bulk dimensions upload.")

@router.get("/audit-logs")
def get_audit_logs(
    username: Optional[str] = None,
    action: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    current_user = Depends(require_admin), 
    db: Session = Depends(get_db)
):
    q = db.query(AuditLog)
    
    if username:
        q = q.filter(AuditLog.username == username)
    if action:
        q = q.filter(AuditLog.action == action)
    if start_date:
        try:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid start_date format (expected YYYY-MM-DD)")
        q = q.filter(AuditLog.created_at >= start_dt)
    if end_date:
        try:
            end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid end_date format (expected YYYY-MM-DD)")
        q = q.filter(AuditLog.created_at <= end_dt)
        
    total = q.count()
    logs = q.order_by(AuditLog.created_at.desc()).offset(skip).limit(limit).all()
    
    return {
        "total": total,
        "items": [{
            "id": l.id,
            "time": l.created_at.isoformat() if hasattr(l.created_at, 'isoformat') else str(l.created_at),
            "user": l.username,
            "action": l.action,
            "target": l.target,
            "detail": l.detail
        } for l in logs]
    }
