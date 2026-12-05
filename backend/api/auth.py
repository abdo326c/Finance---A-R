from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import os
import re
import secrets
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth_store import (
    AttemptRecord,
    AuthStore,
    AuthUser,
    get_auth_store,
    has_min_role,
    is_admin_role,
    role_level,
)
from limiter_instance import limiter
from models import get_db, write_audit
from security import get_client_ip

logger = logging.getLogger(__name__)

# DB-backed sliding-window lockout (matches Fawry Query api/auth.js)
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES_PER_USER = 5
LOGIN_MAX_FAILURES_PER_IP = 20

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_BCRYPT_RE = re.compile(r"^\$2[aby]\$\d{2}\$")


def _scrypt_derive(plain: str, salt: str) -> bytes:
    return hashlib.scrypt(
        str(plain).encode("utf-8"),
        salt=str(salt).encode("utf-8"),
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )


def hash_pw(plain: str) -> str:
    """Hash password using Fawry Query's canonical scrypt:<hex-salt>:<hex-derived> format."""
    salt = secrets.token_hex(16)
    derived = _scrypt_derive(plain, salt).hex()
    return f"scrypt:{salt}:{derived}"


def is_legacy_bcrypt_hash(hashed: Optional[str]) -> bool:
    return isinstance(hashed, str) and bool(_BCRYPT_RE.match(hashed))


# Precomputed dummy scrypt hash so unknown emails take the exact same time to verify.
_DUMMY_SCRYPT_SALT = secrets.token_hex(16)
_DUMMY_SCRYPT_DERIVED = bytes.fromhex(secrets.token_hex(64))


def verify_pw(plain: str, hashed: str) -> bool:
    try:
        if not hashed or not isinstance(hashed, str):
            _scrypt_derive(plain, _DUMMY_SCRYPT_SALT)
            return False

        if hashed.startswith("scrypt:"):
            parts = hashed.split(":")
            if len(parts) != 3 or not parts[1]:
                _scrypt_derive(plain, _DUMMY_SCRYPT_SALT)
                return False
            _, salt, expected_hex = parts
            expected_bytes = bytes.fromhex(expected_hex)
            actual_bytes = _scrypt_derive(plain, salt)
            if len(actual_bytes) != len(expected_bytes):
                return False
            return hmac.compare_digest(actual_bytes, expected_bytes)

        if is_legacy_bcrypt_hash(hashed):
            normalized = f"$2a${hashed[4:]}" if hashed.startswith("$2y$") else hashed
            return bcrypt.checkpw(str(plain).encode("utf-8"), normalized.encode("utf-8"))

        # Legacy SHA-256 hex digest with constant-time compare
        _scrypt_derive(plain, _DUMMY_SCRYPT_SALT)
        digest = hashlib.sha256(str(plain).encode("utf-8")).hexdigest()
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
SSO_PURPOSE = "nu-finance-sso-handoff"
SSO_TTL_SECONDS = 45


def get_sso_secret() -> str:
    return os.environ.get("SSO_HANDOFF_SECRET", "").strip() or SECRET_KEY

router = APIRouter()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/token")


class Token(BaseModel):
    access_token: str
    token_type: str
    user_role: str
    payments_role: Optional[str] = None
    username: str


class TokenData(BaseModel):
    username: Optional[str] = None
    role: Optional[str] = None
    uid: Optional[str] = None
    tv: int = 0


def _parse_iso_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _lock_seconds_left(row: Optional[AttemptRecord], max_failures: int, now_dt: datetime) -> int:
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


def _check_lockout(auth_store: AuthStore, user_key: str, ip_key: str, now_dt: datetime) -> int:
    by_key = auth_store.get_login_attempts([user_key, ip_key])
    return max(
        _lock_seconds_left(by_key.get(user_key), LOGIN_MAX_FAILURES_PER_USER, now_dt),
        _lock_seconds_left(by_key.get(ip_key), LOGIN_MAX_FAILURES_PER_IP, now_dt),
    )


def _record_failure(auth_store: AuthStore, user_key: str, ip_key: str, now_dt: datetime) -> None:
    by_key = auth_store.get_login_attempts([user_key, ip_key])
    now_iso = now_dt.isoformat()
    entries: list[tuple[str, int, str, Optional[str]]] = []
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
        entries.append((key, count, start_dt.isoformat() if in_window else now_iso, locked_until))
    auth_store.upsert_login_attempts(entries)


def _clear_user_lockout(auth_store: AuthStore, user_key: str) -> None:
    auth_store.clear_login_attempt(user_key)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=15)
    to_encode.update({"exp": expire, "iat": now.timestamp()})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(token: str = Depends(oauth2_scheme)) -> AuthUser:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("purpose") == SSO_PURPOSE:
            raise credentials_exception
        username: Optional[str] = payload.get("sub")
        role: Optional[str] = payload.get("role")
        uid_raw = payload.get("uid")
        tv_raw = payload.get("tv", 0)
        if not username:
            raise credentials_exception
        token_data = TokenData(
            username=username,
            role=role,
            uid=str(uid_raw) if uid_raw is not None else None,
            tv=int(tv_raw or 0),
        )
    except (JWTError, ValueError, TypeError):
        raise credentials_exception

    auth_store = get_auth_store()
    login = auth_store.get_login_by_email(token_data.username.lower().strip())
    if login is None:
        raise credentials_exception

    if token_data.uid is not None and str(login.id) != token_data.uid:
        raise credentials_exception

    if token_data.tv != int(login.token_version or 0):
        raise credentials_exception

    user = auth_store.resolve_auth_user(login)
    if not user.is_active or role_level(user.role) == 0:
        raise credentials_exception

    return user


def require_min_role(min_role: str):
    def _dependency(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
        if not has_min_role(current_user.role, min_role):
            raise HTTPException(status_code=403, detail=f"{min_role.capitalize()} or higher role required")
        return current_user

    return _dependency


def require_editor(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
    if not has_min_role(current_user.role, "operator"):
        raise HTTPException(status_code=403, detail="Operator, Accountant, or Admin role required")
    return current_user


def require_accountant(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
    if not has_min_role(current_user.role, "accountant"):
        raise HTTPException(status_code=403, detail="Accountant or Admin role required")
    return current_user


def require_admin(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
    if not is_admin_role(current_user.role):
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


@router.post("/token", response_model=Token)
@limiter.limit("15/minute")
def login_for_access_token(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
):
    norm_email = form_data.username.lower().strip()
    if not norm_email or not form_data.password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    auth_store = get_auth_store()
    now_dt = datetime.now(timezone.utc)
    user_key = f"email:{norm_email}"
    ip_key = f"ip:{get_client_ip(request)}"

    wait_seconds = _check_lockout(auth_store, user_key, ip_key, now_dt)
    if wait_seconds > 0:
        mins = max(1, (wait_seconds + 59) // 60)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed sign-in attempts. Try again in {mins} minute(s).",
            headers={"Retry-After": str(wait_seconds)},
        )

    login = auth_store.get_login_by_email(norm_email)
    password_ok = verify_pw(form_data.password, login.password_hash if login else "")
    if not login or not password_ok:
        _record_failure(auth_store, user_key, ip_key, now_dt)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    _clear_user_lockout(auth_store, user_key)

    user = auth_store.resolve_auth_user(login)
    if not user.is_active:
        if user.role == "deactivated":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your account has been deactivated. Contact an administrator.",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account does not have an assigned role yet. Contact an administrator.",
        )
    if role_level(user.ar_role) == 0:
        detail = (
            "Your account has access to Student Payments Database only and does not have access to Finance A/R. Contact an administrator."
            if role_level(user.payments_role) > 0
            else "Your account does not have an assigned role yet. Contact an administrator."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    # Transparently upgrade legacy bcrypt/SHA-256 hashes to Fawry Query's canonical scrypt format
    if not login.password_hash.startswith("scrypt:"):
        auth_store.update_login_success(login.id, new_password_hash=hash_pw(form_data.password))
    else:
        auth_store.update_login_success(login.id)

    access_token = create_access_token(
        data={"sub": user.email, "role": user.ar_role, "uid": str(user.id), "tv": user.token_version},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user_role": user.ar_role,
        "payments_role": user.payments_role,
        "username": user.email,
    }


@router.get("/me")
def read_users_me(current_user: AuthUser = Depends(get_current_user)):
    return {
        "username": current_user.email,
        "role": current_user.ar_role,
        "ar_role": current_user.ar_role,
        "payments_role": current_user.payments_role,
    }


@router.post("/logout")
def logout_current_user(current_user: AuthUser = Depends(get_current_user), db: Session = Depends(get_db)):
    get_auth_store().bump_token_version(current_user.email)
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
    norm_email = req.username.lower().strip()
    if len(req.new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")
    if req.new_password == req.current_password:
        raise HTTPException(status_code=400, detail="New password must differ from current password")

    auth_store = get_auth_store()
    now_dt = datetime.now(timezone.utc)
    user_key = f"email:{norm_email}"
    ip_key = f"ip:{get_client_ip(request)}"

    wait_seconds = _check_lockout(auth_store, user_key, ip_key, now_dt)
    if wait_seconds > 0:
        mins = max(1, (wait_seconds + 59) // 60)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed attempts. Try again in {mins} minute(s).",
            headers={"Retry-After": str(wait_seconds)},
        )

    login = auth_store.get_login_by_email(norm_email)
    password_ok = verify_pw(req.current_password, login.password_hash if login else "")
    if not login or not password_ok:
        _record_failure(auth_store, user_key, ip_key, now_dt)
        raise HTTPException(status_code=401, detail="Invalid email or current password")

    user = auth_store.resolve_auth_user(login)
    if not user.is_active or (role_level(user.ar_role) == 0 and role_level(user.payments_role) == 0):
        raise HTTPException(status_code=403, detail="Account is inactive or has no assigned role.")

    _clear_user_lockout(auth_store, user_key)

    new_tv = auth_store.update_password_and_bump(login.id, user.email, hash_pw(req.new_password))
    write_audit(db, user.email, "CHANGE_PASSWORD", f"username={user.email}", "User changed password")
    db.commit()

    fresh_token = create_access_token(
        data={"sub": user.email, "role": user.ar_role, "uid": str(user.id), "tv": int(new_tv or 0)},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "message": "Password changed successfully",
        "access_token": fresh_token,
        "token_type": "bearer",
        "user_role": user.ar_role,
        "payments_role": user.payments_role,
        "username": user.email,
    }


class SsoExchangeRequest(BaseModel):
    ticket: str


@router.post("/sso/issue")
def issue_sso_ticket(current_user: AuthUser = Depends(get_current_user)):
    if role_level(current_user.payments_role) == 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account does not have access to Student Payments Database. Contact an administrator.",
        )
    ticket = get_auth_store().create_sso_ticket(
        user_id=str(current_user.id),
        email=current_user.email,
        tv=int(current_user.token_version or 0),
        target="fawry",
        ttl_seconds=120,
    )
    return {
        "ticket": ticket,
        "target_url": os.environ.get("FAWRY_APP_URL", "").strip().rstrip("/"),
    }


@router.post("/sso/exchange", response_model=Token)
@limiter.limit("20/minute")
def exchange_sso_ticket(request: Request, req: SsoExchangeRequest):
    invalid_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired SSO handoff ticket.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    raw_ticket = req.ticket.strip()
    if not raw_ticket:
        raise invalid_exc

    auth_store = get_auth_store()
    payload = auth_store.consume_sso_ticket(raw_ticket, "ar")
    if payload is None and raw_ticket.count(".") == 2:
        # Backward-compatible HS256 JWT fallback during rolling deploys
        try:
            jwt_payload = jwt.decode(raw_ticket, get_sso_secret(), algorithms=[ALGORITHM])
            if jwt_payload.get("purpose") == SSO_PURPOSE and jwt_payload.get("to") == "ar":
                payload = jwt_payload
        except (JWTError, ValueError, TypeError):
            payload = None

    if not payload:
        raise invalid_exc

    email = str(payload.get("email") or "").strip().lower()
    sub = str(payload.get("sub") or "")
    try:
        tv = int(payload.get("tv") or 0)
    except (TypeError, ValueError):
        raise invalid_exc
    if not email or not sub:
        raise invalid_exc

    login = auth_store.get_login_by_email(email)
    if not login or str(login.id) != sub or int(login.token_version or 0) != tv:
        raise invalid_exc

    user = auth_store.resolve_auth_user(login)
    if not user.is_active:
        if user.role == "deactivated":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your account has been deactivated. Contact an administrator.",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account does not have an assigned role yet. Contact an administrator.",
        )
    if role_level(user.ar_role) == 0:
        detail = (
            "Your account has access to Student Payments Database only and does not have access to Finance A/R. Contact an administrator."
            if role_level(user.payments_role) > 0
            else "Your account does not have an assigned role yet. Contact an administrator."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    auth_store.update_login_success(login.id)
    access_token = create_access_token(
        data={"sub": user.email, "role": user.ar_role, "uid": str(user.id), "tv": user.token_version},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user_role": user.ar_role,
        "payments_role": user.payments_role,
        "username": user.email,
    }
