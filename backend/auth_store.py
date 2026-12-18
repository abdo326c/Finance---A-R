"""
Unified authentication & RBAC store targeting Fawry Query's Turso schema
(app_users, user_roles, login_attempts), with local SQLAlchemy fallback.
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Optional

import requests
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from security import with_db_retry, with_db_write_retry
from request_timing import instrument_engine, record as record_request_timing

logger = logging.getLogger(__name__)

# How long an authenticated request may reuse the user's login/role row instead of
# re-reading it from the Fawry Query DB. Changes made through this app clear it at
# once; changes made elsewhere (the Fawry Query app) apply within this window.
SESSION_CACHE_SECONDS = float(os.environ.get("AUTH_SESSION_CACHE_SECONDS", "20") or 0)


def _invalidates_login_cache(fn):
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        finally:
            self.invalidate_login_cache()
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper

PRIMARY_ADMIN_EMAIL = os.environ.get("PRIMARY_ADMIN_EMAIL", "ammahmoud@nu.edu.eg").strip().lower()

VALID_ROLES = ("viewer", "operator", "accountant", "admin")
VALID_APP_ROLES = ("none", "viewer", "operator", "accountant", "admin")


def compute_legacy_role(payments_role: str, ar_role: str) -> str:
    p_norm = normalize_role(payments_role)
    a_norm = normalize_role(ar_role)
    best = p_norm if ROLE_LEVELS.get(p_norm, 0) >= ROLE_LEVELS.get(a_norm, 0) else a_norm
    return best if best in VALID_ROLES else "viewer"

ROLE_LEVELS: dict[str, int] = {
    "none": 0,
    "deactivated": 0,
    "viewer": 1,
    "operator": 2,
    "accountant": 3,
    "admin": 4,
}


def normalize_role(role: Optional[str]) -> str:
    """Normalize any legacy or mixed-case role name to canonical lowercase."""
    raw = str(role or "").strip().lower()
    if raw == "editor":
        return "operator"
    if raw in ROLE_LEVELS:
        return raw
    return "none"


def role_level(role: Optional[str]) -> int:
    return ROLE_LEVELS.get(normalize_role(role), 0)


def has_min_role(user_role: Optional[str], required_role: str) -> bool:
    req = normalize_role(required_role)
    if req not in ROLE_LEVELS or ROLE_LEVELS[req] == 0:
        return False
    return role_level(user_role) >= ROLE_LEVELS[req]


def is_admin_role(user_role: Optional[str]) -> bool:
    return normalize_role(user_role) == "admin"


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _is_missing_table_error(exc: BaseException) -> bool:
    return "no such table" in str(exc).lower()


def _is_missing_column_error(exc: BaseException) -> bool:
    return "no such column" in str(exc).lower()


@dataclass
class AuthUser:
    id: str
    username: str
    email: str
    role: str
    is_active: bool
    token_version: int = 0
    is_primary_admin: bool = False
    ar_role: str = "none"
    pg_role: str = "none"
    ug_role: str = "none"
    payments_role: str = "none"


@dataclass
class LoginRecord:
    id: str
    email: str
    password_hash: str
    token_version: int
    has_role_row: bool
    role: Optional[str]
    is_active: Optional[bool]
    last_sign_in_at: Optional[str] = None
    ar_role: Optional[str] = None
    pg_role: Optional[str] = None
    ug_role: Optional[str] = None
    payments_role: Optional[str] = None


@dataclass
class AttemptRecord:
    key: str
    count: int
    window_start: str
    locked_until: Optional[str]


class TursoQueryError(RuntimeError):
    """Raised when Turso HTTP /v2/pipeline returns an execution error."""


def _turso_pipeline_url(raw_url: str) -> str:
    host = raw_url.strip()
    for prefix in ("libsql://", "https://", "http://", "sqlite+libsql://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    host = host.split("?")[0].rstrip("/")
    return f"https://{host}/v2/pipeline"


def _encode_turso_arg(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": float(value)}
    return {"type": "text", "value": str(value)}


def _decode_turso_cell(cell: dict[str, Any]) -> Any:
    ctype = cell.get("type")
    if ctype == "null" or "value" not in cell:
        return None
    val = cell["value"]
    if ctype == "integer":
        return int(val)
    if ctype == "float":
        return float(val)
    return str(val)


def _parse_turso_result(item: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    result = (item.get("response") or {}).get("result") or {}
    cols = [c.get("name", f"col_{idx}") for idx, c in enumerate(result.get("cols") or [])]
    rows: list[dict[str, Any]] = []
    for raw_row in result.get("rows") or []:
        rows.append({cols[i]: _decode_turso_cell(cell) for i, cell in enumerate(raw_row) if i < len(cols)})
    affected = int(result.get("affected_row_count") or 0)
    return rows, affected


class _TursoHttpAuthStore:
    """Auth backend talking directly to Fawry Query's Turso DB over HTTPS /v2/pipeline."""

    is_remote_turso = True

    def __init__(self, turso_url: str, auth_token: str):
        if not auth_token:
            raise RuntimeError("AUTH_TURSO_AUTH_TOKEN is required when AUTH_TURSO_DATABASE_URL is set.")
        self.pipeline_url = _turso_pipeline_url(turso_url)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {auth_token}",
            "Content-Type": "application/json",
        })

    def init_schema(self) -> None:
        # Remote Fawry Query Turso schema is managed by Fawry Query; never run DDL against it.
        return

    def _post_pipeline(self, stmts: list[dict[str, Any]]) -> list[tuple[list[dict[str, Any]], int]]:
        reqs: list[dict[str, Any]] = [{"type": "execute", "stmt": s} for s in stmts]
        reqs.append({"type": "close"})
        started = time.perf_counter()
        try:
            resp = self.session.post(self.pipeline_url, json={"requests": reqs}, timeout=30)
        finally:
            record_request_timing("fawry", (time.perf_counter() - started) * 1000.0)
        resp.raise_for_status()
        payload = resp.json()
        results = payload.get("results") or []
        parsed: list[tuple[list[dict[str, Any]], int]] = []
        for idx, item in enumerate(results):
            if item.get("type") == "close":
                continue
            if item.get("type") == "error":
                err = item.get("error") or {}
                raise TursoQueryError(err.get("message") or str(err))
            if item.get("type") == "ok":
                parsed.append(_parse_turso_result(item))
        return parsed

    def query(self, sql: str, args: Optional[list[Any]] = None) -> list[dict[str, Any]]:
        stmt = {"sql": sql, "args": [_encode_turso_arg(a) for a in (args or [])]}
        res = with_db_retry(lambda: self._post_pipeline([stmt]))
        return res[0][0] if res else []

    def query_many(self, statements: list[tuple[str, Optional[list[Any]]]]) -> list[list[dict[str, Any]]]:
        if not statements:
            return []
        pipeline_stmts = [
            {"sql": sql, "args": [_encode_turso_arg(a) for a in (args or [])]}
            for sql, args in statements
        ]
        res = with_db_retry(lambda: self._post_pipeline(pipeline_stmts))
        return [item[0] for item in res]

    def execute_write(self, sql: str, args: Optional[list[Any]] = None) -> tuple[list[dict[str, Any]], int]:
        stmt = {"sql": sql, "args": [_encode_turso_arg(a) for a in (args or [])]}
        res = with_db_write_retry(lambda: self._post_pipeline([stmt]))
        return res[0] if res else ([], 0)

    def execute_batch_tx(self, stmts: list[tuple[str, list[Any]]]) -> list[tuple[list[dict[str, Any]], int]]:
        if not stmts:
            return []
        pipeline_stmts: list[dict[str, Any]] = [{"sql": "BEGIN IMMEDIATE", "args": []}]
        for sql, args in stmts:
            pipeline_stmts.append({"sql": sql, "args": [_encode_turso_arg(a) for a in args]})
        pipeline_stmts.append({"sql": "COMMIT", "args": []})
        try:
            res = with_db_write_retry(lambda: self._post_pipeline(pipeline_stmts))
            return res[1:-1]
        except Exception:
            try:
                self._post_pipeline([{"sql": "ROLLBACK", "args": []}])
            except Exception:
                pass
            raise


class _SqlAlchemyAuthStore:
    """Auth backend for local SQLite / test DBs using Fawry Query's exact table schema."""

    is_remote_turso = False

    def __init__(self, engine: Engine):
        self._engine = engine
        instrument_engine(engine, "fawry")

    def init_schema(self) -> None:
        ddl_stmts = [
            """
            CREATE TABLE IF NOT EXISTS app_users (
              id              TEXT PRIMARY KEY,
              email           TEXT UNIQUE NOT NULL,
              password_hash   TEXT NOT NULL,
              last_sign_in_at TEXT,
              created_at      TEXT NOT NULL DEFAULT (datetime('now')),
              token_version   INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_app_users_email_lower ON app_users (LOWER(TRIM(email)))",
            """
            CREATE TABLE IF NOT EXISTS login_attempts (
              key          TEXT PRIMARY KEY,
              count        INTEGER NOT NULL DEFAULT 0,
              window_start TEXT NOT NULL,
              locked_until TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_roles (
              email         TEXT PRIMARY KEY,
              role          TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('viewer', 'operator', 'accountant', 'admin')),
              ar_role       TEXT,
              pg_role       TEXT,
              ug_role       TEXT,
              payments_role TEXT,
              is_active     INTEGER NOT NULL DEFAULT 1,
              updated_by    TEXT,
              updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_user_roles_email_lower ON user_roles (LOWER(TRIM(email)))",
            """
            CREATE TABLE IF NOT EXISTS sso_tickets (
              token_hash TEXT PRIMARY KEY,
              user_id    TEXT NOT NULL,
              email      TEXT NOT NULL,
              tv         INTEGER NOT NULL DEFAULT 0,
              target     TEXT NOT NULL,
              expires_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
              token_hash TEXT PRIMARY KEY,
              user_id    TEXT NOT NULL,
              email      TEXT NOT NULL,
              expires_at TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """,
        ]
        with self._engine.begin() as conn:
            for ddl in ddl_stmts:
                conn.execute(text(ddl))

    @staticmethod
    def _bind(sql: str, args: list[Any]) -> tuple[str, dict[str, Any]]:
        params: dict[str, Any] = {}
        parts = sql.split("?")
        if len(parts) - 1 != len(args):
            raise ValueError(f"SQL placeholder count ({len(parts) - 1}) does not match args ({len(args)})")
        rebuilt: list[str] = []
        for idx, part in enumerate(parts[:-1]):
            key = f"p{idx}"
            rebuilt.append(part)
            rebuilt.append(f":{key}")
            params[key] = args[idx]
        rebuilt.append(parts[-1])
        return "".join(rebuilt), params

    def query(self, sql: str, args: Optional[list[Any]] = None) -> list[dict[str, Any]]:
        bound_sql, params = self._bind(sql, args or [])

        def _run():
            with self._engine.connect() as conn:
                res = conn.execute(text(bound_sql), params)
                return [dict(r) for r in res.mappings().all()]

        return with_db_retry(_run)

    def query_many(self, statements: list[tuple[str, Optional[list[Any]]]]) -> list[list[dict[str, Any]]]:
        if not statements:
            return []
        bound = [self._bind(sql, args or []) for sql, args in statements]

        def _run():
            out: list[list[dict[str, Any]]] = []
            with self._engine.connect() as conn:
                for bound_sql, params in bound:
                    res = conn.execute(text(bound_sql), params)
                    out.append([dict(r) for r in res.mappings().all()])
            return out

        return with_db_retry(_run)

    def execute_write(self, sql: str, args: Optional[list[Any]] = None) -> tuple[list[dict[str, Any]], int]:
        bound_sql, params = self._bind(sql, args or [])

        def _run():
            with self._engine.begin() as conn:
                res = conn.execute(text(bound_sql), params)
                rows = [dict(r) for r in res.mappings().all()] if res.returns_rows else []
                return rows, int(res.rowcount or 0)

        return with_db_write_retry(_run)

    def execute_batch_tx(self, stmts: list[tuple[str, list[Any]]]) -> list[tuple[list[dict[str, Any]], int]]:
        if not stmts:
            return []

        def _run():
            out: list[tuple[list[dict[str, Any]], int]] = []
            with self._engine.begin() as conn:
                for sql, args in stmts:
                    bound_sql, params = self._bind(sql, args)
                    res = conn.execute(text(bound_sql), params)
                    rows = [dict(r) for r in res.mappings().all()] if res.returns_rows else []
                    out.append((rows, int(res.rowcount or 0)))
            return out

        return with_db_write_retry(_run)


class AuthStore:
    """High-level auth & RBAC operations shared across Turso HTTP and SQLAlchemy backends."""

    def __init__(self, backend: _TursoHttpAuthStore | _SqlAlchemyAuthStore):
        self._backend = backend
        self._sso_table_ensured = False
        self._reset_table_ensured = False
        self._app_roles_ensured = False
        self._login_cache: dict[str, tuple[float, LoginRecord]] = {}
        self._login_cache_lock = threading.Lock()

    def invalidate_login_cache(self) -> None:
        with self._login_cache_lock:
            self._login_cache.clear()

    def query_many(self, statements: list[tuple[str, Optional[list[Any]]]]) -> list[list[dict[str, Any]]]:
        return self._backend.query_many(statements)

    def get_login_for_session(self, email: str) -> Optional[LoginRecord]:
        """get_login_by_email for per-request auth checks, cached for SESSION_CACHE_SECONDS."""
        norm = str(email or "").strip().lower()
        if SESSION_CACHE_SECONDS <= 0 or not norm:
            return self.get_login_by_email(norm)
        now = time.monotonic()
        with self._login_cache_lock:
            hit = self._login_cache.get(norm)
            if hit and hit[0] > now:
                return hit[1]
        login = self.get_login_by_email(norm)
        if login is not None:
            with self._login_cache_lock:
                if len(self._login_cache) > 2000:
                    self._login_cache.clear()
                self._login_cache[norm] = (time.monotonic() + SESSION_CACHE_SECONDS, login)
        return login

    @property
    def is_remote_turso(self) -> bool:
        return self._backend.is_remote_turso

    def init_schema(self) -> None:
        self._backend.init_schema()

    def _ensure_app_role_columns(self) -> None:
        if self._app_roles_ensured:
            return
        for col in ("ar_role", "pg_role", "ug_role", "payments_role"):
            try:
                self._backend.execute_write(f"ALTER TABLE user_roles ADD COLUMN {col} TEXT")
            except Exception as exc:
                msg = str(exc).lower()
                if "duplicate column" in msg or "already exists" in msg:
                    continue
                if _is_missing_table_error(exc):
                    return
                raise
        self._app_roles_ensured = True

    def get_login_by_email(self, email: str) -> Optional[LoginRecord]:
        norm = str(email or "").strip().lower()
        if not norm:
            return None
        try:
            rows = self._backend.query(
                """
                SELECT u.id, u.email, u.password_hash,
                       COALESCE(u.token_version, 0) AS tv,
                       u.last_sign_in_at,
                       r.role AS role, r.ar_role AS ar_role,
                       r.pg_role AS pg_role, r.ug_role AS ug_role,
                       r.payments_role AS payments_role,
                       r.is_active AS is_active
                FROM app_users u
                LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                WHERE LOWER(TRIM(u.email)) = ?
                LIMIT 1
                """,
                [norm],
            )
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            try:
                rows = self._backend.query(
                    """
                    SELECT u.id, u.email, u.password_hash,
                           COALESCE(u.token_version, 0) AS tv,
                           u.last_sign_in_at,
                           r.role AS role, r.ar_role AS ar_role, r.payments_role AS payments_role,
                           r.is_active AS is_active
                    FROM app_users u
                    LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                    WHERE LOWER(TRIM(u.email)) = ?
                    LIMIT 1
                    """,
                    [norm],
                )
            except Exception as exc1b:
                if not _is_missing_column_error(exc1b):
                    raise
                try:
                    rows = self._backend.query(
                        """
                        SELECT u.id, u.email, u.password_hash,
                               COALESCE(u.token_version, 0) AS tv,
                               u.last_sign_in_at,
                               r.role AS role, r.is_active AS is_active
                        FROM app_users u
                        LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                        WHERE LOWER(TRIM(u.email)) = ?
                        LIMIT 1
                        """,
                        [norm],
                    )
                except Exception as exc2:
                    if not _is_missing_column_error(exc2):
                        raise
                    rows = self._backend.query(
                        """
                        SELECT u.id, u.email, u.password_hash,
                               0 AS tv,
                               u.last_sign_in_at,
                               r.role AS role, r.is_active AS is_active
                        FROM app_users u
                        LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                        WHERE LOWER(TRIM(u.email)) = ?
                        LIMIT 1
                        """,
                        [norm],
                    )
        if not rows:
            return None
        row = rows[0]
        return self._row_to_login_record(row)

    def get_user_by_id_or_email(self, identifier: str) -> Optional[LoginRecord]:
        ident = str(identifier or "").strip()
        if not ident:
            return None
        try:
            rows = self._backend.query(
                """
                SELECT u.id, u.email, u.password_hash,
                       COALESCE(u.token_version, 0) AS tv,
                       u.last_sign_in_at,
                       r.role AS role, r.ar_role AS ar_role,
                       r.pg_role AS pg_role, r.ug_role AS ug_role,
                       r.payments_role AS payments_role,
                       r.is_active AS is_active
                FROM app_users u
                LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                WHERE u.id = ? OR LOWER(TRIM(u.email)) = ?
                LIMIT 1
                """,
                [ident, ident.lower()],
            )
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            try:
                rows = self._backend.query(
                    """
                    SELECT u.id, u.email, u.password_hash,
                           COALESCE(u.token_version, 0) AS tv,
                           u.last_sign_in_at,
                           r.role AS role, r.ar_role AS ar_role, r.payments_role AS payments_role,
                           r.is_active AS is_active
                    FROM app_users u
                    LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                    WHERE u.id = ? OR LOWER(TRIM(u.email)) = ?
                    LIMIT 1
                    """,
                    [ident, ident.lower()],
                )
            except Exception as exc1b:
                if not _is_missing_column_error(exc1b):
                    raise
                try:
                    rows = self._backend.query(
                        """
                        SELECT u.id, u.email, u.password_hash,
                               COALESCE(u.token_version, 0) AS tv,
                               u.last_sign_in_at,
                               r.role AS role, r.is_active AS is_active
                        FROM app_users u
                        LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                        WHERE u.id = ? OR LOWER(TRIM(u.email)) = ?
                        LIMIT 1
                        """,
                        [ident, ident.lower()],
                    )
                except Exception as exc2:
                    if not _is_missing_column_error(exc2):
                        raise
                    rows = self._backend.query(
                        """
                        SELECT u.id, u.email, u.password_hash,
                               0 AS tv,
                               u.last_sign_in_at,
                               r.role AS role, r.is_active AS is_active
                        FROM app_users u
                        LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                        WHERE u.id = ? OR LOWER(TRIM(u.email)) = ?
                        LIMIT 1
                        """,
                        [ident, ident.lower()],
                    )
        if not rows:
            return None
        return self._row_to_login_record(rows[0])

    @staticmethod
    def _row_to_login_record(row: dict[str, Any]) -> LoginRecord:
        has_role_row = row.get("role") is not None
        raw_active = row.get("is_active")
        is_active: Optional[bool]
        if raw_active is None:
            is_active = None
        else:
            is_active = raw_active not in (0, False, "0")
        raw_ar = row.get("ar_role")
        raw_pg = row.get("pg_role")
        raw_ug = row.get("ug_role")
        raw_pay = row.get("payments_role")
        return LoginRecord(
            id=str(row["id"]),
            email=str(row["email"]).strip().lower(),
            password_hash=str(row.get("password_hash") or ""),
            token_version=int(row.get("tv") or 0),
            has_role_row=has_role_row,
            role=str(row["role"]) if row.get("role") is not None else None,
            is_active=is_active,
            last_sign_in_at=row.get("last_sign_in_at"),
            ar_role=str(raw_ar).strip().lower() if raw_ar is not None and str(raw_ar).strip() != "" else None,
            pg_role=str(raw_pg).strip().lower() if raw_pg is not None and str(raw_pg).strip() != "" else None,
            ug_role=str(raw_ug).strip().lower() if raw_ug is not None and str(raw_ug).strip() != "" else None,
            payments_role=str(raw_pay).strip().lower() if raw_pay is not None and str(raw_pay).strip() != "" else None,
        )

    def resolve_auth_user(self, record: LoginRecord) -> AuthUser:
        email = record.email.strip().lower()
        is_primary = email == PRIMARY_ADMIN_EMAIL
        if is_primary:
            return AuthUser(
                id=record.id,
                username=email,
                email=email,
                role="admin",
                is_active=True,
                token_version=record.token_version,
                is_primary_admin=True,
                ar_role="admin",
                pg_role="admin",
                ug_role="admin",
                payments_role="admin",
            )
        if not record.has_role_row:
            return AuthUser(
                id=record.id,
                username=email,
                email=email,
                role="none",
                is_active=False,
                token_version=record.token_version,
                is_primary_admin=False,
                ar_role="none",
                pg_role="none",
                ug_role="none",
                payments_role="none",
            )
        active = bool(record.is_active)
        if not active:
            return AuthUser(
                id=record.id,
                username=email,
                email=email,
                role="deactivated",
                is_active=False,
                token_version=record.token_version,
                is_primary_admin=False,
                ar_role="deactivated",
                pg_role="deactivated",
                ug_role="deactivated",
                payments_role="deactivated",
            )
        base_ar = normalize_role(record.ar_role) if record.ar_role is not None else normalize_role(record.role)
        eff_pg = normalize_role(record.pg_role) if record.pg_role is not None else base_ar
        eff_ug = normalize_role(record.ug_role) if record.ug_role is not None else base_ar
        eff_ar = eff_pg if role_level(eff_pg) >= role_level(eff_ug) else eff_ug
        eff_pay = normalize_role(record.payments_role) if record.payments_role is not None else normalize_role(record.role)
        return AuthUser(
            id=record.id,
            username=email,
            email=email,
            role=eff_ar,
            is_active=True,
            token_version=record.token_version,
            is_primary_admin=False,
            ar_role=eff_ar,
            pg_role=eff_pg,
            ug_role=eff_ug,
            payments_role=eff_pay,
        )

    def update_login_success(self, user_id: str, new_password_hash: Optional[str] = None) -> None:
        now_str = _utc_now_str()
        if new_password_hash:
            self._backend.execute_write(
                "UPDATE app_users SET password_hash = ?, last_sign_in_at = ? WHERE id = ?",
                [new_password_hash, now_str, user_id],
            )
        else:
            self._backend.execute_write(
                "UPDATE app_users SET last_sign_in_at = ? WHERE id = ?",
                [now_str, user_id],
            )

    @_invalidates_login_cache
    def bump_token_version(self, email: str) -> int:
        norm = str(email or "").strip().lower()
        try:
            self._backend.execute_write(
                "UPDATE app_users SET token_version = COALESCE(token_version, 0) + 1 WHERE LOWER(TRIM(email)) = ?",
                [norm],
            )
            rows = self._backend.query(
                "SELECT COALESCE(token_version, 0) AS tv FROM app_users WHERE LOWER(TRIM(email)) = ? LIMIT 1",
                [norm],
            )
            return int(rows[0]["tv"] or 0) if rows else 0
        except Exception as exc:
            if _is_missing_column_error(exc):
                logger.warning("app_users.token_version column missing; session revocation skipped.")
                return 0
            raise

    @_invalidates_login_cache
    def update_password_and_bump(self, user_id: str, email: str, new_password_hash: str) -> int:
        norm = str(email or "").strip().lower()
        try:
            self._backend.execute_batch_tx([
                ("UPDATE app_users SET password_hash = ? WHERE id = ?", [new_password_hash, user_id]),
                (
                    "UPDATE app_users SET token_version = COALESCE(token_version, 0) + 1 WHERE LOWER(TRIM(email)) = ?",
                    [norm],
                ),
            ])
            rows = self._backend.query(
                "SELECT COALESCE(token_version, 0) AS tv FROM app_users WHERE id = ? LIMIT 1",
                [user_id],
            )
            return int(rows[0]["tv"] or 0) if rows else 0
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            self._backend.execute_write(
                "UPDATE app_users SET password_hash = ? WHERE id = ?",
                [new_password_hash, user_id],
            )
            return 0

    def list_users(self) -> list[dict[str, Any]]:
        try:
            rows = self._backend.query(
                """
                SELECT u.id, u.email, u.last_sign_in_at,
                       r.role AS role, r.ar_role AS ar_role,
                       r.pg_role AS pg_role, r.ug_role AS ug_role,
                       r.payments_role AS payments_role,
                       r.is_active AS is_active
                FROM app_users u
                LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                ORDER BY LOWER(TRIM(u.email)) ASC
                """
            )
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            try:
                rows = self._backend.query(
                    """
                    SELECT u.id, u.email, u.last_sign_in_at,
                           r.role AS role, r.ar_role AS ar_role, r.payments_role AS payments_role,
                           r.is_active AS is_active
                    FROM app_users u
                    LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                    ORDER BY LOWER(TRIM(u.email)) ASC
                    """
                )
            except Exception as exc2:
                if not _is_missing_column_error(exc2):
                    raise
                rows = self._backend.query(
                    """
                    SELECT u.id, u.email, u.last_sign_in_at,
                           r.role AS role, r.is_active AS is_active
                    FROM app_users u
                    LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                    ORDER BY LOWER(TRIM(u.email)) ASC
                    """
                )
        users: list[dict[str, Any]] = []
        for row in rows:
            email = str(row["email"]).strip().lower()
            is_primary = email == PRIMARY_ADMIN_EMAIL
            has_role = (row.get("role") is not None) or is_primary
            if is_primary:
                role = "admin"
                ar_role = "admin"
                pg_role = "admin"
                ug_role = "admin"
                payments_role = "admin"
                is_active = True
            elif row.get("role") is None:
                role = "none"
                ar_role = "none"
                pg_role = "none"
                ug_role = "none"
                payments_role = "none"
                is_active = False
            else:
                legacy = normalize_role(row.get("role"))
                raw_ar = row.get("ar_role")
                raw_pg = row.get("pg_role")
                raw_ug = row.get("ug_role")
                raw_pay = row.get("payments_role")
                base_ar = normalize_role(raw_ar) if raw_ar is not None and str(raw_ar).strip() != "" else legacy
                pg_role = normalize_role(raw_pg) if raw_pg is not None and str(raw_pg).strip() != "" else base_ar
                ug_role = normalize_role(raw_ug) if raw_ug is not None and str(raw_ug).strip() != "" else base_ar
                ar_role = pg_role if role_level(pg_role) >= role_level(ug_role) else ug_role
                payments_role = normalize_role(raw_pay) if raw_pay is not None and str(raw_pay).strip() != "" else legacy
                role = ar_role
                is_active = row.get("is_active") not in (0, False, "0", None)
            users.append({
                "id": str(row["id"]),
                "username": email,
                "email": email,
                "role": role,
                "ar_role": ar_role,
                "pg_role": pg_role,
                "ug_role": ug_role,
                "payments_role": payments_role,
                "is_active": is_active,
                "has_role": has_role,
                "last_sign_in_at": row.get("last_sign_in_at"),
                "is_primary_admin": is_primary,
            })
        return users

    def count_other_active_admins(self, exclude_email: str, app: str = "ar") -> int:
        excl = str(exclude_email or "").strip().lower()
        if app == "payments":
            col_expr = "COALESCE(NULLIF(TRIM(r.payments_role), ''), r.role, '')"
        elif app == "pg":
            col_expr = "COALESCE(NULLIF(TRIM(r.pg_role), ''), NULLIF(TRIM(r.ar_role), ''), r.role, '')"
        elif app == "ug":
            col_expr = "COALESCE(NULLIF(TRIM(r.ug_role), ''), NULLIF(TRIM(r.ar_role), ''), r.role, '')"
        else:
            col_expr = "COALESCE(NULLIF(TRIM(r.ar_role), ''), r.role, '')"
        try:
            rows = self._backend.query(
                f"""
                SELECT COUNT(*) AS cnt
                FROM app_users u
                LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                WHERE LOWER(TRIM(u.email)) != ?
                  AND (
                    LOWER(TRIM(u.email)) = ?
                    OR (LOWER(TRIM({col_expr})) = 'admin' AND COALESCE(r.is_active, 0) != 0)
                  )
                """,
                [excl, PRIMARY_ADMIN_EMAIL],
            )
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            rows = self._backend.query(
                """
                SELECT COUNT(*) AS cnt
                FROM app_users u
                LEFT JOIN user_roles r ON LOWER(TRIM(r.email)) = LOWER(TRIM(u.email))
                WHERE LOWER(TRIM(u.email)) != ?
                  AND (
                    LOWER(TRIM(u.email)) = ?
                    OR (LOWER(TRIM(COALESCE(r.role, ''))) = 'admin' AND COALESCE(r.is_active, 0) != 0)
                  )
                """,
                [excl, PRIMARY_ADMIN_EMAIL],
            )
        return int(rows[0]["cnt"] or 0) if rows else 0

    def has_any_users(self) -> bool:
        rows = self._backend.query("SELECT COUNT(*) AS cnt FROM app_users")
        return bool(rows and int(rows[0]["cnt"] or 0) > 0)

    @_invalidates_login_cache
    def create_user(
        self,
        email: str,
        password_hash: str,
        role: str,
        actor_email: str,
        ar_role: Optional[str] = None,
        payments_role: Optional[str] = None,
        pg_role: Optional[str] = None,
        ug_role: Optional[str] = None,
    ) -> str:
        self._ensure_app_role_columns()
        norm_email = str(email or "").strip().lower()
        base_ar = normalize_role(ar_role if ar_role is not None else role)
        eff_pg = normalize_role(pg_role if pg_role is not None else base_ar)
        eff_ug = normalize_role(ug_role if ug_role is not None else base_ar)
        eff_ar = eff_pg if role_level(eff_pg) >= role_level(eff_ug) else eff_ug
        eff_pay = normalize_role(payments_role if payments_role is not None else role)
        if (
            eff_ar not in VALID_APP_ROLES
            or eff_pg not in VALID_APP_ROLES
            or eff_ug not in VALID_APP_ROLES
            or eff_pay not in VALID_APP_ROLES
        ):
            raise ValueError(f"Invalid app roles: pg_role={eff_pg}, ug_role={eff_ug}, payments_role={eff_pay}")
        if eff_pg == "none" and eff_ug == "none" and eff_pay == "none":
            raise ValueError("User must have at least one active app role")
        legacy_role = compute_legacy_role(eff_pay, eff_ar)
        user_id = str(uuid.uuid4())
        now_str = _utc_now_str()
        self._backend.execute_batch_tx([
            (
                """
                INSERT INTO app_users (id, email, password_hash, created_at, token_version)
                VALUES (?, ?, ?, ?, 0)
                """,
                [user_id, norm_email, password_hash, now_str],
            ),
            (
                """
                INSERT INTO user_roles (email, role, ar_role, pg_role, ug_role, payments_role, is_active, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    role = excluded.role,
                    ar_role = excluded.ar_role,
                    pg_role = excluded.pg_role,
                    ug_role = excluded.ug_role,
                    payments_role = excluded.payments_role,
                    is_active = 1,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                [norm_email, legacy_role, eff_ar, eff_pg, eff_ug, eff_pay, actor_email, now_str],
            ),
        ])
        return user_id

    @_invalidates_login_cache
    def update_user(
        self,
        user_id: str,
        email: str,
        role: str,
        is_active: bool,
        actor_email: str,
        new_password_hash: Optional[str],
        revoke_sessions: bool,
        ar_role: Optional[str] = None,
        payments_role: Optional[str] = None,
        pg_role: Optional[str] = None,
        ug_role: Optional[str] = None,
    ) -> None:
        self._ensure_app_role_columns()
        norm_email = str(email or "").strip().lower()
        base_ar = normalize_role(ar_role if ar_role is not None else role)
        eff_pg = normalize_role(pg_role if pg_role is not None else base_ar)
        eff_ug = normalize_role(ug_role if ug_role is not None else base_ar)
        eff_ar = eff_pg if role_level(eff_pg) >= role_level(eff_ug) else eff_ug
        eff_pay = normalize_role(payments_role if payments_role is not None else role)
        if (
            eff_ar not in VALID_APP_ROLES
            or eff_pg not in VALID_APP_ROLES
            or eff_ug not in VALID_APP_ROLES
            or eff_pay not in VALID_APP_ROLES
        ):
            raise ValueError(f"Invalid app roles: pg_role={eff_pg}, ug_role={eff_ug}, payments_role={eff_pay}")
        legacy_role = compute_legacy_role(eff_pay, eff_ar)
        now_str = _utc_now_str()
        stmts: list[tuple[str, list[Any]]] = [
            (
                """
                INSERT INTO user_roles (email, role, ar_role, pg_role, ug_role, payments_role, is_active, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    role = excluded.role,
                    ar_role = excluded.ar_role,
                    pg_role = excluded.pg_role,
                    ug_role = excluded.ug_role,
                    payments_role = excluded.payments_role,
                    is_active = excluded.is_active,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                [norm_email, legacy_role, eff_ar, eff_pg, eff_ug, eff_pay, 1 if is_active else 0, actor_email, now_str],
            )
        ]
        if new_password_hash:
            stmts.append(
                ("UPDATE app_users SET password_hash = ? WHERE id = ?", [new_password_hash, user_id])
            )
        if revoke_sessions:
            stmts.append(
                (
                    "UPDATE app_users SET token_version = COALESCE(token_version, 0) + 1 WHERE LOWER(TRIM(email)) = ?",
                    [norm_email],
                )
            )
        try:
            self._backend.execute_batch_tx(stmts)
        except Exception as exc:
            if not (revoke_sessions and _is_missing_column_error(exc)):
                raise
            self._backend.execute_batch_tx(stmts[:-1])

    def get_login_attempts(self, keys: list[str]) -> dict[str, AttemptRecord]:
        if not keys:
            return {}
        placeholders = ", ".join("?" for _ in keys)
        try:
            rows = self._backend.query(
                f"SELECT key, count, window_start, locked_until FROM login_attempts WHERE key IN ({placeholders})",
                keys,
            )
        except Exception as exc:
            if _is_missing_table_error(exc):
                logger.warning("login_attempts table missing; throttling skipped.")
                return {}
            raise
        return {
            str(r["key"]): AttemptRecord(
                key=str(r["key"]),
                count=int(r.get("count") or 0),
                window_start=str(r.get("window_start") or ""),
                locked_until=str(r["locked_until"]) if r.get("locked_until") else None,
            )
            for r in rows
        }

    def upsert_login_attempts(self, entries: list[tuple[str, int, str, Optional[str]]]) -> None:
        if not entries:
            return
        stmts = [
            (
                """
                INSERT INTO login_attempts (key, count, window_start, locked_until)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    count = excluded.count,
                    window_start = excluded.window_start,
                    locked_until = excluded.locked_until
                """,
                [key, count, window_start, locked_until],
            )
            for key, count, window_start, locked_until in entries
        ]
        try:
            self._backend.execute_batch_tx(stmts)
        except Exception as exc:
            if not _is_missing_table_error(exc):
                logger.warning("Failed to record login attempts: %s", exc)

    def clear_login_attempt(self, key: str) -> None:
        try:
            self._backend.execute_write("DELETE FROM login_attempts WHERE key = ?", [key])
        except Exception as exc:
            if not _is_missing_table_error(exc):
                logger.warning("Failed to clear login attempt: %s", exc)

    def _ensure_sso_tickets_table(self) -> None:
        if self._sso_table_ensured:
            return
        self._backend.execute_write(
            """
            CREATE TABLE IF NOT EXISTS sso_tickets (
              token_hash TEXT PRIMARY KEY,
              user_id    TEXT NOT NULL,
              email      TEXT NOT NULL,
              tv         INTEGER NOT NULL DEFAULT 0,
              target     TEXT NOT NULL,
              expires_at TEXT NOT NULL
            )
            """
        )
        self._sso_table_ensured = True

    def create_sso_ticket(self, user_id: str, email: str, tv: int, target: str, ttl_seconds: int = 120) -> str:
        self._ensure_sso_tickets_table()
        raw_ticket = secrets.token_hex(32)
        token_hash = hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()
        norm_email = str(email or "").strip().lower()
        norm_target = str(target or "").strip().lower()
        ttl_mod = f"+{max(1, int(ttl_seconds))} seconds"
        self._backend.execute_batch_tx([
            ("DELETE FROM sso_tickets WHERE expires_at < datetime('now')", []),
            (
                """
                INSERT INTO sso_tickets (token_hash, user_id, email, tv, target, expires_at)
                VALUES (?, ?, ?, ?, ?, datetime('now', ?))
                """,
                [token_hash, str(user_id), norm_email, int(tv or 0), norm_target, ttl_mod],
            ),
        ])
        return raw_ticket

    def consume_sso_ticket(self, raw_ticket: str, expected_target: str) -> Optional[dict[str, Any]]:
        clean = str(raw_ticket or "").strip()
        if not clean:
            return None
        self._ensure_sso_tickets_table()
        token_hash = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        norm_target = str(expected_target or "").strip().lower()
        rows, _ = self._backend.execute_write(
            """
            DELETE FROM sso_tickets
            WHERE token_hash = ? AND target = ? AND expires_at >= datetime('now')
            RETURNING user_id, email, tv, target
            """,
            [token_hash, norm_target],
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "sub": str(row["user_id"]),
            "email": str(row["email"]).strip().lower(),
            "tv": int(row.get("tv") or 0),
            "target": str(row["target"]),
        }

    def peek_sso_ticket(self, raw_ticket: str, expected_target: str) -> Optional[str]:
        """The email behind a valid, unused, unexpired ticket for `expected_target`,
        without using it up (so the app can ask before switching accounts)."""
        clean = str(raw_ticket or "").strip()
        if not clean:
            return None
        self._ensure_sso_tickets_table()
        token_hash = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        rows = self._backend.query(
            """
            SELECT email FROM sso_tickets
            WHERE token_hash = ? AND target = ? AND expires_at >= datetime('now')
            """,
            [token_hash, str(expected_target or "").strip().lower()],
        )
        return str(rows[0]["email"]).strip().lower() if rows else None

    def _ensure_password_reset_table(self) -> None:
        if self._reset_table_ensured:
            return
        self._backend.execute_write(
            """
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
              token_hash TEXT PRIMARY KEY,
              user_id    TEXT NOT NULL,
              email      TEXT NOT NULL,
              expires_at TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        self._reset_table_ensured = True

    def create_password_reset_token(self, user_id: str, email: str, ttl_minutes: int = 15) -> str:
        self._ensure_password_reset_table()
        raw_token = secrets.token_hex(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        norm_email = str(email or "").strip().lower()
        ttl_mod = f"+{max(1, int(ttl_minutes))} minutes"
        self._backend.execute_batch_tx([
            ("DELETE FROM password_reset_tokens WHERE expires_at < datetime('now')", []),
            ("DELETE FROM password_reset_tokens WHERE LOWER(TRIM(email)) = ?", [norm_email]),
            (
                """
                INSERT INTO password_reset_tokens (token_hash, user_id, email, expires_at)
                VALUES (?, ?, ?, datetime('now', ?))
                """,
                [token_hash, str(user_id), norm_email, ttl_mod],
            ),
        ])
        return raw_token

    def consume_password_reset_token(self, raw_token: str) -> Optional[dict[str, Any]]:
        clean = str(raw_token or "").strip()
        if not clean:
            return None
        self._ensure_password_reset_table()
        token_hash = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        rows, _ = self._backend.execute_write(
            """
            DELETE FROM password_reset_tokens
            WHERE token_hash = ? AND expires_at >= datetime('now')
            RETURNING user_id, email
            """,
            [token_hash],
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "user_id": str(row["user_id"]),
            "email": str(row["email"]).strip().lower(),
        }


def _build_local_engine(db_url: str) -> Engine:
    if db_url.startswith("sqlite"):
        eng = create_engine(db_url, connect_args={"check_same_thread": False})

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        return eng
    return create_engine(db_url, pool_pre_ping=True)


@lru_cache(maxsize=1)
def get_auth_store() -> AuthStore:
    auth_turso_url = os.environ.get("AUTH_TURSO_DATABASE_URL", "").strip()
    auth_turso_token = os.environ.get("AUTH_TURSO_AUTH_TOKEN", "").strip()
    if auth_turso_url:
        return AuthStore(_TursoHttpAuthStore(auth_turso_url, auth_turso_token))

    auth_db_url = os.environ.get("AUTH_DB_URL", "").strip()
    if auth_db_url:
        return AuthStore(_SqlAlchemyAuthStore(_build_local_engine(auth_db_url)))

    from models import engine as finance_engine

    return AuthStore(_SqlAlchemyAuthStore(finance_engine))


def reset_auth_store() -> None:
    get_auth_store.cache_clear()
