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
from api.lookups import get_db_config_list
from config import VALID_COLLEGES
from helpers import map_college_code
from auth_store import (
    PRIMARY_ADMIN_EMAIL,
    VALID_APP_ROLES,
    VALID_ROLES,
    compute_legacy_role,
    get_auth_store,
    normalize_role,
    role_level,
)
import fawry_bridge
from export_utils import dataframe_to_compressed_excel
from security import read_upload_bounded

logger = logging.getLogger(__name__)

VALID_USER_ROLES = set(VALID_ROLES)
VALID_APP_ROLE_SET = set(VALID_APP_ROLES)

router = APIRouter()

class UserCreate(BaseModel):
    username: str
    password: str
    role: Optional[str] = None
    ar_role: Optional[str] = None
    pg_role: Optional[str] = None
    ug_role: Optional[str] = None
    payments_role: Optional[str] = None

class UserUpdate(BaseModel):
    role: Optional[str] = None
    ar_role: Optional[str] = None
    pg_role: Optional[str] = None
    ug_role: Optional[str] = None
    payments_role: Optional[str] = None
    is_active: bool
    password: Optional[str] = None

_APP_LABELS = {"pg": "PG A/R", "ug": "UG A/R", "payments": "Student Payments"}


def _caller_admin_apps(current_user) -> set[str]:
    """The apps where the caller is an admin, from their real per-app roles (not the
    role of the module they happen to be working in). The primary admin has all."""
    if getattr(current_user, "is_primary_admin", False) or str(current_user.email).lower().strip() == PRIMARY_ADMIN_EMAIL:
        return set(_APP_LABELS)
    roles = {"pg": current_user.pg_role, "ug": current_user.ug_role, "payments": current_user.payments_role}
    return {app for app, r in roles.items() if normalize_role(r) == "admin"}


def _require_admin_for(apps: set[str], admin_apps: set[str], what: str) -> None:
    missing = sorted(a for a in apps if a not in admin_apps)
    if missing:
        names = ", ".join(_APP_LABELS[a] for a in missing)
        raise HTTPException(status_code=403, detail=f"You need admin access in {names} to {what}.")


@router.get("/users")
def get_users(current_user = Depends(require_admin)):
    return get_auth_store().list_users()

@router.post("/users")
def create_user(data: UserCreate, current_user = Depends(require_admin), db: Session = Depends(get_db)):
    norm_email = data.username.strip().lower()
    if not norm_email or "@" not in norm_email:
        raise HTTPException(status_code=400, detail="Valid email is required")

    fallback_role = data.role if data.role is not None else "viewer"
    base_ar = normalize_role(data.ar_role if data.ar_role is not None else fallback_role)
    eff_pg = normalize_role(data.pg_role if data.pg_role is not None else base_ar)
    eff_ug = normalize_role(data.ug_role if data.ug_role is not None else base_ar)
    eff_ar = eff_pg if role_level(eff_pg) >= role_level(eff_ug) else eff_ug
    eff_pay = normalize_role(data.payments_role if data.payments_role is not None else fallback_role)
    if (
        eff_pg not in VALID_APP_ROLE_SET
        or eff_ug not in VALID_APP_ROLE_SET
        or eff_pay not in VALID_APP_ROLE_SET
    ):
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(VALID_APP_ROLES)}")
    if eff_pg == "none" and eff_ug == "none" and eff_pay == "none":
        raise HTTPException(status_code=400, detail="Assign at least one app role (PG A/R, UG A/R, or Payments).")
    if len(data.password or "") < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    if norm_email == PRIMARY_ADMIN_EMAIL and current_user.email.lower().strip() != PRIMARY_ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Only the primary admin can modify the primary admin account.")

    # Roles can only be given in apps where the caller is an admin.
    granted = {app for app, r in (("pg", eff_pg), ("ug", eff_ug), ("payments", eff_pay)) if r != "none"}
    _require_admin_for(granted, _caller_admin_apps(current_user), "give a role there")

    auth_store = get_auth_store()
    if auth_store.get_login_by_email(norm_email):
        raise HTTPException(status_code=400, detail="Email already exists")

    legacy_role = compute_legacy_role(eff_pay, eff_ar)
    auth_store.create_user(
        norm_email,
        hash_pw(data.password),
        legacy_role,
        current_user.email,
        ar_role=eff_ar,
        payments_role=eff_pay,
        pg_role=eff_pg,
        ug_role=eff_ug,
    )
    write_audit(
        db,
        current_user.username,
        "CREATE_USER",
        f"username={norm_email}",
        f"Created user (pg_role={eff_pg}, ug_role={eff_ug}, payments_role={eff_pay})",
    )
    db.commit()
    return {"message": "User created successfully"}

@router.put("/users/{user_id}")
def update_user(user_id: str, data: UserUpdate, current_user = Depends(require_admin), db: Session = Depends(get_db)):
    auth_store = get_auth_store()
    record = auth_store.get_user_by_id_or_email(user_id)
    if not record:
        raise HTTPException(status_code=404, detail="User not found")

    stored_ar = normalize_role(record.ar_role if record.ar_role is not None else record.role)
    stored_pg = normalize_role(record.pg_role if record.pg_role is not None else stored_ar)
    stored_ug = normalize_role(record.ug_role if record.ug_role is not None else stored_ar)
    stored_pay = normalize_role(record.payments_role if record.payments_role is not None else record.role)
    if stored_pg not in VALID_APP_ROLE_SET:
        stored_pg = "viewer"
    if stored_ug not in VALID_APP_ROLE_SET:
        stored_ug = "viewer"
    if stored_pay not in VALID_APP_ROLE_SET:
        stored_pay = "viewer"

    fallback_ar = data.ar_role if data.ar_role is not None else data.role
    eff_pg = normalize_role(data.pg_role if data.pg_role is not None else (fallback_ar if fallback_ar is not None else stored_pg))
    eff_ug = normalize_role(data.ug_role if data.ug_role is not None else (fallback_ar if fallback_ar is not None else stored_ug))
    eff_ar = eff_pg if role_level(eff_pg) >= role_level(eff_ug) else eff_ug
    eff_pay = normalize_role(
        data.payments_role if data.payments_role is not None else (data.role if data.role is not None else stored_pay)
    )
    if (
        eff_pg not in VALID_APP_ROLE_SET
        or eff_ug not in VALID_APP_ROLE_SET
        or eff_pay not in VALID_APP_ROLE_SET
    ):
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(VALID_APP_ROLES)}")
    if data.is_active and eff_pg == "none" and eff_ug == "none" and eff_pay == "none":
        raise HTTPException(
            status_code=400,
            detail="Assign at least one app role (PG A/R, UG A/R, or Payments) or deactivate the account.",
        )

    target_email = record.email.lower().strip()
    is_primary = target_email == PRIMARY_ADMIN_EMAIL
    if is_primary:
        if data.password is not None and data.password != "" and current_user.email.lower().strip() != PRIMARY_ADMIN_EMAIL:
            raise HTTPException(status_code=403, detail="Only the primary admin can change the primary admin account password.")
        if not data.is_active or eff_pg != "admin" or eff_ug != "admin" or eff_pay != "admin":
            raise HTTPException(status_code=400, detail="Primary Admin account cannot be deactivated or demoted.")

    # A role can only be changed in an app where the caller is an admin, and the password
    # or active state only of someone whose every role is in such an app.
    admin_apps = _caller_admin_apps(current_user)
    resolved_before = auth_store.resolve_auth_user(record)
    stored = {"pg": stored_pg, "ug": stored_ug, "payments": stored_pay}
    wanted = {"pg": eff_pg, "ug": eff_ug, "payments": eff_pay}
    _require_admin_for({a for a in wanted if wanted[a] != stored[a]}, admin_apps, "change that role")
    if bool(data.password) or bool(data.is_active) != bool(resolved_before.is_active):
        held = {a for a, r in stored.items() if role_level(r) > 0}
        _require_admin_for(held, admin_apps, "change this user's password or active state")

    if target_email == current_user.email.lower().strip() and (not data.is_active or eff_ar != "admin"):
        raise HTTPException(status_code=400, detail="You cannot deactivate or demote your own admin account.")

    resolved_current = auth_store.resolve_auth_user(record)
    if resolved_current.ar_role == "admin" and resolved_current.is_active and (eff_ar != "admin" or not data.is_active):
        if auth_store.count_other_active_admins(target_email, app="ar") == 0:
            raise HTTPException(status_code=400, detail="Cannot remove or deactivate the last active Finance A/R admin.")
    if resolved_current.payments_role == "admin" and resolved_current.is_active and (eff_pay != "admin" or not data.is_active):
        if auth_store.count_other_active_admins(target_email, app="payments") == 0:
            raise HTTPException(status_code=400, detail="Cannot remove or deactivate the last active Payments admin.")

    if data.password is not None and data.password != "":
        if len(data.password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    should_revoke = (
        eff_ar != resolved_current.ar_role
        or eff_pg != resolved_current.pg_role
        or eff_ug != resolved_current.ug_role
        or eff_pay != resolved_current.payments_role
        or bool(data.is_active) != bool(resolved_current.is_active)
        or bool(data.password)
    )

    legacy_role = compute_legacy_role(eff_pay, eff_ar)
    auth_store.update_user(
        user_id=record.id,
        email=target_email,
        role=legacy_role,
        is_active=bool(data.is_active),
        actor_email=current_user.email,
        new_password_hash=hash_pw(data.password) if data.password else None,
        revoke_sessions=should_revoke,
        ar_role=eff_ar,
        payments_role=eff_pay,
        pg_role=eff_pg,
        ug_role=eff_ug,
    )

    write_audit(
        db,
        current_user.username,
        "UPDATE_USER",
        f"user_id={record.id}",
        f"Updated {target_email} (pg_role={eff_pg}, ug_role={eff_ug}, payments_role={eff_pay}, active={bool(data.is_active)})",
    )
    db.commit()
    return {"message": "User updated successfully"}

@router.post("/fixes/college-names")
def fix_college_names(current_user = Depends(require_admin), db: Session = Depends(get_db)):
    fixed = 0
    valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
    students = db.query(Student).all()
    for s in students:
        if s.college:
            clean = map_college_code(s.college, valid_colleges)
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
        has_identity = any([
            s.name, s.college, s.program, s.email, s.mobile, s.national_id,
            s.arabic_name, s.personal_email, s.guardian_name, s.guardian_mobile,
        ])
        if not has_identity:
            continue
        to_push.append({
            "student_id": s.id,
            "full_name": s.name or f"Student {s.id}",
            "arabic_name": s.arabic_name,
            "college": s.college,
            "program": s.program,
            "email": s.email,
            "personal_email": s.personal_email,
            "mobile": s.mobile,
            "guardian_name": s.guardian_name,
            "guardian_mobile": s.guardian_mobile,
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
    xlsx_bytes = dataframe_to_compressed_excel(
        df_sample, sheet_name="D365_Template", include_cell_refs=True
    )

    from fastapi.responses import Response
    return Response(
        content=xlsx_bytes,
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

@router.get("/audit-logs/facets")
def get_audit_log_facets(
    current_user = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """Distinct users and actions, for the Audit Logs filter dropdowns."""
    users = [r[0] for r in db.query(AuditLog.username).distinct().order_by(AuditLog.username).all() if r[0]]
    actions = [r[0] for r in db.query(AuditLog.action).distinct().order_by(AuditLog.action).all() if r[0]]
    return {"users": users, "actions": actions}


@router.get("/audit-logs")
def get_audit_logs(
    username: Optional[str] = None,
    action: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    search: Optional[str] = Query(None, max_length=200),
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
    if search and search.strip():
        # Free text over target and detail (e.g. a student ID or a batch number).
        needle = "%" + search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        q = q.filter(
            AuditLog.target.ilike(needle, escape="\\") | AuditLog.detail.ilike(needle, escape="\\")
        )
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
