from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import os
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

from limiter_instance import limiter
from models import LoginAttempt, SystemUser, get_db, write_audit
from security import get_client_ip, with_db_retry

logger = logging.getLogger(__name__)

# Precomputed dummy bcrypt hash so unknown usernames take the exact same time to verify.
DUMMY_BCRYPT_HASH = bcrypt.hashpw(b"dummy-timing-guard", bcrypt.gensalt()).decode()

# DB-backed sliding-window lockout (matches Fawry Query api/auth.js)
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES_PER_USER = 5
LOGIN_MAX_FAILURES_PER_IP = 20


def hash_pw(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_pw(plain: str, hashed: str) -> bool:
    try:
        if not hashed or not isinstance(hashed, str):
            bcrypt.checkpw(plain.encode(), DUMMY_BCRYPT_HASH.encode())
            return False
        if hashed.startswith(("$2b$", "$2a$", "$2y$")):
            normalized = f"$2a${hashed[4:]}" if hashed.startswith("$2y$") else hashed
            return bcrypt.checkpw(plain.encode(), normalized.encode())
        # Legacy SHA-256 hex digest with constant-time compare
        bcrypt.checkpw(plain.encode(), DUMMY_BCRYPT_HASH.encode())
        digest = hashlib.sha256(plain.encode()).hexdigest()
        return hmac.compare_digest(digest, hashed)
    except Exception as e:
        logger.error("Password verification failed: %s", e)
        return False


# Configuration for JWT
SECRET_KEY = os.environ.get("JWT_SECRET")
if not SECRET_KEY:
    raise RuntimeError(
        "JWT_SECRET environment variable is not set. "
        "Add it to your deployment environment variables before starting."
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 8  # 8 hours for production

router = APIRouter()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/token")


class Token(BaseModel):
    access_token: str
    token_type: str
    user_role: str
    username: str


class TokenData(BaseModel):
    username: Optional[str] = None
    role: Optional[str] = None
    uid: Optional[int] = None
    tv: int = 0


def _parse_iso_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_missing_lockout_table(exc: Exception) -> bool:
    return "no such table" in str(exc).lower()


def _lock_seconds_left(row: Optional[LoginAttempt], max_failures: int, now_dt: datetime) -> int:
    if not row:
        return 0
    locked_until = _parse_iso_dt(row.locked_until)
    if locked_until and locked_until > now_dt:
        return max(1, int((locked_until - now_dt).total_seconds()))
    win_start = _parse_iso_dt(row.window_start)
    if win_start:
        elapsed = (now_dt - win_start).total_seconds()
        if elapsed < LOGIN_WINDOW_SECONDS and int(row.count or 0) >= max_failures:
            return max(1, int(LOGIN_WINDOW_SECONDS - elapsed))
    return 0


def _check_lockout(db: Session, user_key: str, ip_key: str, now_dt: datetime) -> int:
    try:
        rows = with_db_retry(
            lambda: db.query(LoginAttempt).filter(LoginAttempt.key.in_([user_key, ip_key])).all()
        )
    except Exception as exc:
        if _is_missing_lockout_table(exc):
            logger.warning("login_attempts table missing; run init_turso_schema.py.")
            return 0
        raise
    by_key = {r.key: r for r in rows}
    return max(
        _lock_seconds_left(by_key.get(user_key), LOGIN_MAX_FAILURES_PER_USER, now_dt),
        _lock_seconds_left(by_key.get(ip_key), LOGIN_MAX_FAILURES_PER_IP, now_dt),
    )


def _record_failure(db: Session, user_key: str, ip_key: str, now_dt: datetime) -> None:
    try:
        rows = db.query(LoginAttempt).filter(LoginAttempt.key.in_([user_key, ip_key])).all()
        by_key = {r.key: r for r in rows}
        now_iso = now_dt.isoformat()
        for key, max_failures in ((user_key, LOGIN_MAX_FAILURES_PER_USER), (ip_key, LOGIN_MAX_FAILURES_PER_IP)):
            row = by_key.get(key)
            win_start = _parse_iso_dt(row.window_start) if row else None
            in_window = bool(win_start and (now_dt - win_start).total_seconds() < LOGIN_WINDOW_SECONDS)
            start_dt = win_start if in_window else now_dt
            count = (int(row.count or 0) + 1) if (row and in_window) else 1
            locked_until = (
                (start_dt + timedelta(seconds=LOGIN_WINDOW_SECONDS)).isoformat()
                if count >= max_failures
                else None
            )
            if row:
                row.count = count
                row.window_start = start_dt.isoformat() if in_window else now_iso
                row.locked_until = locked_until
            else:
                db.add(
                    LoginAttempt(
                        key=key,
                        count=count,
                        window_start=now_iso,
                        locked_until=locked_until,
                    )
                )
        db.commit()
    except Exception as exc:
        db.rollback()
        if not _is_missing_lockout_table(exc):
            logger.warning("Failed to record login failure: %s", exc)


def _clear_user_lockout(db: Session, user_key: str) -> None:
    try:
        deleted = db.query(LoginAttempt).filter(LoginAttempt.key == user_key).delete()
        if deleted:
            db.commit()
    except Exception as exc:
        db.rollback()
        if not _is_missing_lockout_table(exc):
            logger.warning("Failed to clear user lockout: %s", exc)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=15)
    to_encode.update({"exp": expire, "iat": now.timestamp()})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: Optional[str] = payload.get("sub")
        role: Optional[str] = payload.get("role")
        uid_raw = payload.get("uid")
        tv_raw = payload.get("tv", 0)
        if not username:
            raise credentials_exception
        token_data = TokenData(
            username=username,
            role=role,
            uid=int(uid_raw) if uid_raw is not None else None,
            tv=int(tv_raw or 0),
        )
    except (JWTError, ValueError, TypeError):
        raise credentials_exception

    user = with_db_retry(
        lambda: db.query(SystemUser)
        .filter(func.lower(SystemUser.username) == token_data.username.lower().strip())
        .first()
    )
    if user is None or not user.is_active:
        raise credentials_exception

    if token_data.uid is not None and int(user.id) != token_data.uid:
        raise credentials_exception

    current_tv = int(getattr(user, "token_version", 0) or 0)
    if token_data.tv != current_tv:
        raise credentials_exception

    iat_ts = payload.get("iat")
    if iat_ts and getattr(user, "password_changed_at", None):
        iat_dt = datetime.fromtimestamp(float(iat_ts), tz=timezone.utc)
        pwd_changed = user.password_changed_at
        if pwd_changed.tzinfo is None:
            pwd_changed = pwd_changed.replace(tzinfo=timezone.utc)
        if iat_dt < pwd_changed:
            raise credentials_exception

    return user


def require_editor(current_user: SystemUser = Depends(get_current_user)) -> SystemUser:
    if current_user.role not in ("Admin", "Editor"):
        raise HTTPException(status_code=403, detail="Editor or Admin role required")
    return current_user


def require_admin(current_user: SystemUser = Depends(get_current_user)) -> SystemUser:
    if current_user.role != "Admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


@router.post("/token", response_model=Token)
@limiter.limit("15/minute")
def login_for_access_token(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    norm_username = form_data.username.lower().strip()
    if not norm_username or not form_data.password:
        raise HTTPException(status_code=400, detail="Username and password are required.")

    now_dt = datetime.now(timezone.utc)
    user_key = f"user:{norm_username}"
    ip_key = f"ip:{get_client_ip(request)}"

    wait_seconds = _check_lockout(db, user_key, ip_key, now_dt)
    if wait_seconds > 0:
        mins = max(1, (wait_seconds + 59) // 60)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed sign-in attempts. Try again in {mins} minute(s).",
            headers={"Retry-After": str(wait_seconds)},
        )

    user = with_db_retry(
        lambda: db.query(SystemUser)
        .filter(
            func.lower(SystemUser.username) == norm_username,
            SystemUser.is_active == True,
        )
        .first()
    )

    password_ok = verify_pw(form_data.password, user.password_hash if user else "")
    if not user or not password_ok:
        _record_failure(db, user_key, ip_key, now_dt)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    _clear_user_lockout(db, user_key)

    # Upgrade legacy non-bcrypt password hash transparently
    if not user.password_hash.startswith(("$2b$", "$2a$", "$2y$")):
        user.password_hash = hash_pw(form_data.password)
        db.commit()

    tv = int(getattr(user, "token_version", 0) or 0)
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role, "uid": user.id, "tv": tv},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user_role": user.role,
        "username": user.username,
    }


@router.get("/me")
def read_users_me(current_user: SystemUser = Depends(get_current_user)):
    return {"username": current_user.username, "role": current_user.role}


@router.post("/logout")
def logout_current_user(current_user: SystemUser = Depends(get_current_user), db: Session = Depends(get_db)):
    current_user.token_version = int(getattr(current_user, "token_version", 0) or 0) + 1
    write_audit(db, current_user.username, "LOGOUT", f"username={current_user.username}", "Revoked active sessions")
    db.commit()
    return {"ok": True}


class ChangePasswordRequest(BaseModel):
    username: str
    current_password: str
    new_password: str


@router.post("/change-password")
@limiter.limit("5/minute")
def change_password(request: Request, req: ChangePasswordRequest, db: Session = Depends(get_db)):
    norm_username = req.username.lower().strip()
    if len(req.new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")
    if req.new_password == req.current_password:
        raise HTTPException(status_code=400, detail="New password must differ from current password")

    now_dt = datetime.now(timezone.utc)
    user_key = f"user:{norm_username}"
    ip_key = f"ip:{get_client_ip(request)}"

    wait_seconds = _check_lockout(db, user_key, ip_key, now_dt)
    if wait_seconds > 0:
        mins = max(1, (wait_seconds + 59) // 60)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed attempts. Try again in {mins} minute(s).",
            headers={"Retry-After": str(wait_seconds)},
        )

    user = with_db_retry(
        lambda: db.query(SystemUser)
        .filter(
            func.lower(SystemUser.username) == norm_username,
            SystemUser.is_active == True,
        )
        .first()
    )
    password_ok = verify_pw(req.current_password, user.password_hash if user else "")
    if not user or not password_ok:
        _record_failure(db, user_key, ip_key, now_dt)
        raise HTTPException(status_code=401, detail="Invalid username or current password")

    _clear_user_lockout(db, user_key)

    user.password_hash = hash_pw(req.new_password)
    user.password_changed_at = datetime.now(timezone.utc)
    user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
    write_audit(db, user.username, "CHANGE_PASSWORD", f"username={user.username}", "User changed password")
    db.commit()

    fresh_token = create_access_token(
        data={"sub": user.username, "role": user.role, "uid": user.id, "tv": int(user.token_version or 0)},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "message": "Password changed successfully",
        "access_token": fresh_token,
        "token_type": "bearer",
        "user_role": user.role,
        "username": user.username,
    }
