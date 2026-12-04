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

from models import get_db, SystemUser, Student, StudentScholarship, AuditLog, write_audit
from api.auth import get_current_user, require_admin, hash_pw
from security import read_upload_bounded

logger = logging.getLogger(__name__)

VALID_USER_ROLES = {"Admin", "Editor", "Viewer"}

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
def get_users(current_user = Depends(require_admin), db: Session = Depends(get_db)):
    users = db.query(SystemUser).order_by(SystemUser.id).all()
    return [{"id": u.id, "username": u.username, "role": u.role, "is_active": u.is_active} for u in users]

@router.post("/users")
def create_user(data: UserCreate, current_user = Depends(require_admin), db: Session = Depends(get_db)):
    if data.role not in VALID_USER_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(sorted(VALID_USER_ROLES))}")
    if len(data.password or "") < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if not data.username.strip():
        raise HTTPException(status_code=400, detail="Username is required")

    if db.query(SystemUser).filter(func.lower(SystemUser.username) == data.username.lower().strip()).first():
        raise HTTPException(status_code=400, detail="Username already exists")
        
    new_user = SystemUser(
        username=data.username.strip(),
        password_hash=hash_pw(data.password),
        role=data.role,
        is_active=True,
        token_version=0,
    )
    db.add(new_user)
    write_audit(db, current_user.username, "CREATE_USER", f"username={data.username}", "Created new user")
    db.commit()
    return {"message": "User created successfully"}

@router.put("/users/{user_id}")
def update_user(user_id: int, data: UserUpdate, current_user = Depends(require_admin), db: Session = Depends(get_db)):
    if data.role not in VALID_USER_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(sorted(VALID_USER_ROLES))}")
        
    user = db.get(SystemUser, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.id == current_user.id and (not data.is_active or data.role != "Admin"):
        raise HTTPException(status_code=400, detail="You cannot deactivate or demote your own admin account.")

    if user.role == "Admin" and (data.role != "Admin" or not data.is_active):
        other_admins = db.query(SystemUser).filter(
            SystemUser.role == "Admin",
            SystemUser.is_active == True,
            SystemUser.id != user.id,
        ).count()
        if other_admins == 0:
            raise HTTPException(status_code=400, detail="Cannot remove or deactivate the last active admin.")

    if data.password is not None and data.password != "":
        if len(data.password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    should_revoke = (
        data.role != user.role
        or bool(data.is_active) != bool(user.is_active)
        or bool(data.password)
    )

    user.role = data.role
    user.is_active = data.is_active
    if data.password:
        user.password_hash = hash_pw(data.password)
        user.password_changed_at = datetime.now(timezone.utc)
    if should_revoke:
        user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
        
    write_audit(db, current_user.username, "UPDATE_USER", f"user_id={user_id}", "Updated user details")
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
