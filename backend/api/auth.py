from datetime import datetime, timedelta, timezone
import dataclasses
from email.message import EmailMessage
import hashlib
import hmac
import logging
import os
import re
import secrets
import smtplib
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
import jwt
from jwt import PyJWTError as JWTError
from pydantic import BaseModel
import requests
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
from config import default_allowed_origins
from limiter_instance import limiter
from models import get_current_workspace, get_db, is_workspace_configured, write_audit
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
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", str(60 * 12)))  # 12h unified with Payments app
SSO_PURPOSE = "nu-finance-sso-handoff"


SSO_KEY_DERIVATION_LABEL = b"nu-finance-sso-handoff-v1"


def get_sso_secret() -> str:
    """Key for handoff tickets and bridge tokens shared with Student Payments.

    SSO_HANDOFF_SECRET when set. Otherwise a key derived from the session secret
    (HMAC-SHA256 with a fixed label), so a bridge token can never also pass as a
    session token here or in Student Payments, which derives the same key."""
    configured = os.environ.get("SSO_HANDOFF_SECRET", "").strip()
    if configured:
        return configured
    return derive_sso_secret(SECRET_KEY)


def derive_sso_secret(base_secret: str) -> str:
    return hmac.new(str(base_secret).encode("utf-8"), SSO_KEY_DERIVATION_LABEL, hashlib.sha256).hexdigest()

router = APIRouter()
# Bearer tokens are optional: the browser normally sends the session cookie.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/token", auto_error=False)

# The web app keeps its session in an httpOnly cookie, so page scripts never
# see the token. The app reaches the API through Vercel's /api proxy, which
# makes the cookie first-party. Calls that can run longer than the proxy allows
# (bulk uploads) go straight to Cloud Run with a short-lived "direct" ticket.
SESSION_COOKIE = "ar_session"
SESSION_COOKIE_PATH = "/api"
DIRECT_PURPOSE = "direct_api"
DIRECT_TICKET_MINUTES = 10


class Token(BaseModel):
    access_token: str
    token_type: str
    user_role: str
    ar_role: Optional[str] = None
    pg_role: Optional[str] = None
    ug_role: Optional[str] = None
    payments_role: Optional[str] = None
    available_workspaces: Optional[list[str]] = None
    ug_configured: Optional[bool] = None
    username: str
    # Unix seconds; set when the session is in a cookie (access_token is then empty)
    expires_at: Optional[int] = None


_WORKSPACE_AGNOSTIC_PATHS = {
    "/api/auth/me",
    "/api/auth/logout",
    "/api/auth/sso/issue",
    "/api/auth/direct-ticket",
}


def _workspace_session_fields(user: AuthUser) -> dict:
    pg_r = user.pg_role or user.ar_role
    ug_r = user.ug_role or user.ar_role
    available = [ws for ws, r in (("pg", pg_r), ("ug", ug_r)) if role_level(r) > 0]
    return {
        "user_role": user.ar_role,
        "ar_role": user.ar_role,
        "pg_role": pg_r,
        "ug_role": ug_r,
        "payments_role": user.payments_role,
        "available_workspaces": available,
        "ug_configured": is_workspace_configured("ug"),
    }


def _wants_cookie_session(request: Request) -> bool:
    return request.headers.get("x-ar-session", "").strip().lower() == "cookie"


def _cookie_secure(request: Request) -> bool:
    mode = os.environ.get("SESSION_COOKIE_SECURE", "auto").strip().lower()
    if mode in ("1", "true", "yes"):
        return True
    if mode in ("0", "false", "no"):
        return False
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def _session_body(request: Request, response: Response, token: str, body: dict) -> dict:
    """Login-style response: put the session in the cookie when the app asks for it."""
    if not _wants_cookie_session(request):
        return {**body, "access_token": token, "token_type": "bearer"}
    max_age = ACCESS_TOKEN_EXPIRE_MINUTES * 60
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=max_age,
        path=SESSION_COOKIE_PATH,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
    )
    expires_at = int(datetime.now(timezone.utc).timestamp()) + max_age
    return {**body, "access_token": "", "token_type": "cookie", "expires_at": expires_at}


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path=SESSION_COOKIE_PATH, httponly=True, samesite="strict")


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


def get_current_user(request: Request, token: Optional[str] = Depends(oauth2_scheme)) -> AuthUser:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    via_cookie = False
    if not token:
        token = request.cookies.get(SESSION_COOKIE) or None
        via_cookie = token is not None
    if not token:
        raise credentials_exception
    # A cookie rides along on any request to this site, so cookie sessions also
    # need the app's own header. Another site's page can't add it: cross-site
    # requests with custom headers need a CORS preflight, which is refused.
    if via_cookie and not request.headers.get("x-ar-client"):
        raise credentials_exception
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        purpose = payload.get("purpose")
        if purpose == SSO_PURPOSE:
            raise credentials_exception
        # Direct tickets are only ever sent as a Bearer header, never as the cookie.
        if purpose == DIRECT_PURPOSE and via_cookie:
            raise credentials_exception
        if purpose not in (None, DIRECT_PURPOSE):
            raise credentials_exception
        request.state.token_purpose = purpose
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
    login = auth_store.get_login_for_session(token_data.username.lower().strip())
    if login is None:
        raise credentials_exception

    if token_data.uid is not None and str(login.id) != token_data.uid:
        raise credentials_exception

    if token_data.tv != int(login.token_version or 0):
        raise credentials_exception

    user = auth_store.resolve_auth_user(login)
    if not user.is_active or role_level(user.ar_role) == 0:
        raise credentials_exception

    ws = get_current_workspace()
    ws_role = user.pg_role if ws == "pg" else user.ug_role
    if request.url.path not in _WORKSPACE_AGNOSTIC_PATHS:
        if role_level(ws_role) == 0:
            mod_label = "Undergraduate (UG)" if ws == "ug" else "Postgraduate (PG)"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Your account does not have access to the {mod_label} module. Contact an administrator.",
            )
        return dataclasses.replace(user, role=ws_role)

    return dataclasses.replace(user, role=ws_role if role_level(ws_role) > 0 else user.ar_role)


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
    response: Response,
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
    auth_store.update_login_success(login.id)
    access_token = create_access_token(
        data={"sub": user.email, "role": user.ar_role, "uid": str(user.id), "tv": user.token_version},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return _session_body(request, response, access_token, {
        **_workspace_session_fields(user),
        "username": user.email,
    })


@router.get("/me")
def read_users_me(current_user: AuthUser = Depends(get_current_user)):
    return {
        "username": current_user.email,
        "role": current_user.ar_role,
        **_workspace_session_fields(current_user),
    }


@router.post("/logout")
def logout_current_user(
    response: Response,
    current_user: AuthUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    clear_session_cookie(response)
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
def change_password(request: Request, response: Response, req: ChangePasswordRequest, db: Session = Depends(get_db)):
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
    return _session_body(request, response, fresh_token, {
        "message": "Password changed successfully",
        **_workspace_session_fields(user),
        "username": user.email,
    })


class SsoExchangeRequest(BaseModel):
    ticket: str


@router.post("/direct-ticket")
def issue_direct_ticket(request: Request, current_user: AuthUser = Depends(get_current_user)):
    """A short-lived token for calls the app sends straight to Cloud Run.

    Vercel's proxy stops waiting after 120 seconds, so bulk uploads and other
    long calls skip it. The ticket lives only in page memory."""
    if getattr(request.state, "token_purpose", None) == DIRECT_PURPOSE:
        raise HTTPException(status_code=403, detail="Sign in again to continue.")
    ticket = create_access_token(
        data={
            "sub": current_user.email,
            "role": current_user.ar_role,
            "uid": str(current_user.id),
            "tv": int(current_user.token_version or 0),
            "purpose": DIRECT_PURPOSE,
        },
        expires_delta=timedelta(minutes=DIRECT_TICKET_MINUTES),
    )
    return {"ticket": ticket, "expires_in": DIRECT_TICKET_MINUTES * 60}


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


class SsoPeekResponse(BaseModel):
    email: str


@router.post("/sso/peek", response_model=SsoPeekResponse)
@limiter.limit("20/minute")
def peek_sso_ticket(request: Request, req: SsoExchangeRequest):
    """Whose account a handoff ticket would sign in, without using the ticket. The app
    asks this when someone else is already signed in here, so a link from another
    person cannot silently swap the session."""
    email = get_auth_store().peek_sso_ticket(req.ticket.strip(), "ar")
    if not email:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired SSO handoff ticket.")
    return {"email": email}


@router.post("/sso/exchange", response_model=Token)
@limiter.limit("20/minute")
def exchange_sso_ticket(request: Request, response: Response, req: SsoExchangeRequest):
    invalid_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired SSO handoff ticket.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    raw_ticket = req.ticket.strip()
    if not raw_ticket:
        raise invalid_exc

    auth_store = get_auth_store()
    # Single-use tickets stored by the issuing app; nothing else is accepted.
    payload = auth_store.consume_sso_ticket(raw_ticket, "ar")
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
    return _session_body(request, response, access_token, {
        **_workspace_session_fields(user),
        "username": user.email,
    })


RESET_EMAIL_MAX_PER_WINDOW = 3


def _is_reset_email_configured() -> bool:
    return bool(os.environ.get("RESEND_API_KEY", "").strip() or os.environ.get("SMTP_HOST", "").strip())


def _resolve_ar_app_base_url(request: Request) -> str:
    configured = os.environ.get("AR_APP_URL", "").strip().rstrip("/")
    if configured:
        return configured

    origin = str(request.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        cors_env = os.environ.get("CORS_ORIGINS", "")
        allowed = {o.strip().rstrip("/") for o in cors_env.split(",") if o.strip()} | set(default_allowed_origins())
        if origin in allowed:
            return origin

    return "https://finance-a-r.vercel.app"


def _send_reset_email(to_email: str, reset_url: str) -> None:
    subject = "Reset your NU Finance password"
    text_body = (
        "Hello,\n\n"
        "We received a request to reset your NU Finance password (Finance A/R & Student Payments).\n\n"
        f"Open this link within 15 minutes to set a new password:\n{reset_url}\n\n"
        "If you did not request a password reset, you can safely ignore this email."
    )
    html_body = (
        "<div style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 520px; margin: 0 auto; padding: 24px; color: #1e293b;\">"
        "<h2 style=\"margin: 0 0 12px; color: #0f172a;\">Reset your NU Finance password</h2>"
        "<p style=\"margin: 0 0 16px; line-height: 1.5;\">We received a request to reset your password for your NU Finance account (Finance A/R &amp; Student Payments Database).</p>"
        f"<p style=\"margin: 24px 0;\"><a href=\"{reset_url}\" style=\"display: inline-block; background: #ea580c; color: #ffffff; text-decoration: none; font-weight: 600; padding: 12px 22px; border-radius: 8px;\">Reset Password</a></p>"
        "<p style=\"margin: 0 0 10px; font-size: 13px; color: #475569;\">This link expires in <strong>15 minutes</strong> and can only be used once. All active sessions will be signed out after resetting.</p>"
        "<p style=\"margin: 0; font-size: 12px; color: #64748b;\">If the button does not work, copy and paste this link into your browser:<br/>"
        f"<span style=\"word-break: break-all;\">{reset_url}</span></p>"
        "</div>"
    )

    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    if resend_key:
        from_addr = os.environ.get("RESET_EMAIL_FROM", "").strip() or "NU Finance <onboarding@resend.dev>"
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": from_addr,
                "to": [to_email],
                "subject": subject,
                "html": html_body,
                "text": text_body,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return

    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    if smtp_host:
        smtp_port = int(os.environ.get("SMTP_PORT", "587") or 587)
        smtp_user = os.environ.get("SMTP_USER", "").strip()
        smtp_pass = os.environ.get("SMTP_PASS", "").strip()
        from_addr = os.environ.get("RESET_EMAIL_FROM", "").strip() or smtp_user or "noreply@nu.edu.eg"

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = to_email
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")

        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as server:
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        return

    raise RuntimeError("Email provider not configured")


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


@router.post("/forgot-password")
@limiter.limit("5/minute")
def forgot_password(request: Request, req: ForgotPasswordRequest, db: Session = Depends(get_db)):
    norm_email = str(req.email or "").strip().lower()
    if not norm_email or "@" not in norm_email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    if not _is_reset_email_configured():
        raise HTTPException(
            status_code=503,
            detail="Password reset email is not configured yet. Please contact your administrator to reset your password.",
        )

    generic_msg = {
        "message": "If an active account exists for that email, a password reset link has been sent. Please check your inbox."
    }

    auth_store = get_auth_store()
    now_dt = datetime.now(timezone.utc)
    reset_key = f"reset_email:{norm_email}"
    row = auth_store.get_login_attempts([reset_key]).get(reset_key)
    win_start = _parse_iso_dt(row.window_start) if row else None
    in_window = bool(win_start and (now_dt - win_start).total_seconds() < LOGIN_WINDOW_SECONDS)
    if in_window and int(row.count or 0) >= RESET_EMAIL_MAX_PER_WINDOW:
        return generic_msg

    login = auth_store.get_login_by_email(norm_email)
    if not login:
        return generic_msg

    user = auth_store.resolve_auth_user(login)
    if not user.is_active or (role_level(user.ar_role) == 0 and role_level(user.payments_role) == 0):
        return generic_msg

    raw_token = auth_store.create_password_reset_token(str(login.id), user.email, ttl_minutes=15)
    reset_url = f"{_resolve_ar_app_base_url(request)}/login#reset={raw_token}"

    try:
        _send_reset_email(user.email, reset_url)
    except Exception as exc:
        logger.exception("Failed sending password reset email to %s: %s", user.email, exc)
        raise HTTPException(
            status_code=502,
            detail="Failed to send password reset email. Please try again later or contact an administrator.",
        )

    start_iso = win_start.isoformat() if in_window and win_start else now_dt.isoformat()
    next_count = (int(row.count or 0) + 1) if (row and in_window) else 1
    auth_store.upsert_login_attempts([(reset_key, next_count, start_iso, None)])
    write_audit(db, user.email, "REQUEST_PASSWORD_RESET", f"username={user.email}", "Sent self-service reset link")
    db.commit()

    return generic_msg


@router.post("/reset-password")
@limiter.limit("10/minute")
def reset_password(request: Request, req: ResetPasswordRequest, db: Session = Depends(get_db)):
    if len(req.new_password or "") < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters.")

    auth_store = get_auth_store()
    consumed = auth_store.consume_password_reset_token(req.token)
    if not consumed:
        raise HTTPException(
            status_code=400,
            detail="This password reset link is invalid or has expired. Please request a new one.",
        )

    login = auth_store.get_login_by_email(consumed["email"])
    if not login or str(login.id) != str(consumed["user_id"]):
        raise HTTPException(
            status_code=400,
            detail="This password reset link is invalid or has expired. Please request a new one.",
        )

    user = auth_store.resolve_auth_user(login)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been deactivated. Contact an administrator.",
        )

    auth_store.update_password_and_bump(login.id, consumed["email"], hash_pw(req.new_password))
    write_audit(db, consumed["email"], "RESET_PASSWORD", f"username={consumed['email']}", "Password reset via email token")
    db.commit()

    return {"message": "Your password has been reset. You can now sign in with your new password."}


BRIDGE_MAX_LIFETIME_SECONDS = 300
BRIDGE_CLOCK_SKEW_SECONDS = 30
BRIDGE_AUDIENCE = "ar-api"


def check_bridge_claims(payload: dict, now: Optional[float] = None) -> None:
    """A bridge token must come from Student Payments, live at most five minutes and
    not be dated in the future; when it names an audience, that must be this API."""
    bad = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid bridge token.")
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    try:
        iat = float(payload["iat"])
        exp = float(payload["exp"])
    except (KeyError, TypeError, ValueError):
        raise bad
    if payload.get("from") != "fawry":
        raise bad
    if iat > now + BRIDGE_CLOCK_SKEW_SECONDS or exp - iat > BRIDGE_MAX_LIFETIME_SECONDS or exp <= iat:
        raise bad
    aud = payload.get("aud")
    if aud is not None:
        auds = aud if isinstance(aud, list) else [aud]
        if BRIDGE_AUDIENCE not in auds:
            raise bad


def authorize_bridge_or_session(request: Request, purpose: str) -> AuthUser:
    """The signed-in A/R user, or the Student Payments user behind a short-lived
    bridge token (X-Fawry-Bridge-Token) signed with the shared SSO secret for
    `purpose`. A bridge token is checked against the live login (same id and
    token version), so signing out or a password change ends it at once."""
    bridge_token = request.headers.get("x-fawry-bridge-token", "").strip()
    if bridge_token:
        try:
            # The audience is checked below: Student Payments is adding it, older tokens have none.
            payload = jwt.decode(
                bridge_token,
                get_sso_secret(),
                algorithms=[ALGORITHM],
                options={"verify_aud": False, "require": ["exp", "iat", "sub"]},
            )
            if payload.get("purpose") != purpose:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid bridge token purpose.")
            check_bridge_claims(payload)
            email = str(payload.get("email") or "").strip().lower()
            uid = str(payload.get("sub") or "").strip()
            tv = int(payload.get("tv", -1))
            if not email or not uid:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid bridge token identity.")
        except (JWTError, ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired bridge token.")

        store = get_auth_store()
        login = store.get_login_for_session(email)
        if not login or str(login.id) != uid or tv != int(login.token_version or 0):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Bridge session is no longer valid.")

        user = store.resolve_auth_user(login)
        if not user.is_active or role_level(user.ar_role) == 0:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Your account does not have Finance A/R access.")
        return user

    auth_hdr = request.headers.get("authorization", "").strip()
    parts = auth_hdr.split(None, 1)
    bearer = parts[1].strip() if auth_hdr.lower().startswith("bearer ") and len(parts) > 1 else None
    return get_current_user(request, token=bearer)
