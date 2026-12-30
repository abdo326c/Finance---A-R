# models.py
# ─────────────────────────────────────────────
# SQLAlchemy ORM models + DB engine + helpers
# All DB indexes are declared here.
# ─────────────────────────────────────────────
import os
from contextlib import contextmanager
from contextvars import ContextVar
from request_timing import instrument_engine
import threading
import time
from typing import Optional
from fastapi import HTTPException
from sqlalchemy import (
    create_engine, Column, Integer, String, Float,
    ForeignKey, DateTime, Date, Boolean, LargeBinary, Index, text, event
)
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from sqlalchemy.pool import NullPool, QueuePool
from sqlalchemy import exc as sa_exc
from sqlalchemy.sql import func
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.types import TypeDecorator
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import math

from security import with_db_write_retry


_CENT = Decimal("0.01")


def round_money(value):
    """Round a monetary amount to exact cents (half-up, like accountants expect).

    Goes through str() so 2.675 rounds to 2.68 rather than float-artifact 2.67.
    None/NaN/inf pass through unchanged.
    """
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return value
    if not math.isfinite(f):
        return value
    rounded = float(Decimal(str(f)).quantize(_CENT, rounding=ROUND_HALF_UP))
    return 0.0 if rounded == 0 else rounded


class Money(TypeDecorator):
    """Float column that is always stored and read back rounded to cents.

    Keeps the underlying REAL storage (no migration; SQLite/libSQL store NUMERIC
    as REAL anyway) and keeps Python values as float so existing arithmetic keeps
    working, but stops sub-cent drift from accumulating in ledger rows and sums.
    """
    impl = Float
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return round_money(value)

    def process_result_value(self, value, dialect):
        return round_money(value)


class SafeLargeBinary(LargeBinary):
    """LargeBinary compatible with libsql_experimental (which lacks dbapi.Binary)."""

    def bind_processor(self, dialect):
        dbapi = getattr(dialect, "dbapi", None)
        if dbapi is not None and hasattr(dbapi, "Binary"):
            return super().bind_processor(dialect)

        def process(value):
            return bytes(value) if value is not None else None

        return process

    def result_processor(self, dialect, coltype):
        def process(value):
            if value is None:
                return None
            if isinstance(value, (bytes, bytearray, memoryview)):
                return bytes(value)
            if isinstance(value, str):
                return value.encode("latin1")
            return bytes(value)

        return process

VALID_WORKSPACES = ("pg", "ug")
DEFAULT_WORKSPACE = "pg"
_CURRENT_WORKSPACE: ContextVar[str] = ContextVar("ar_workspace", default=DEFAULT_WORKSPACE)
_WORKSPACE_EXPLICIT: ContextVar[bool] = ContextVar("ar_workspace_explicit", default=False)


def normalize_workspace(raw: Optional[str]) -> str:
    val = str(raw or "").strip().lower()
    return "ug" if val == "ug" else "pg"


def get_current_workspace() -> str:
    return normalize_workspace(_CURRENT_WORKSPACE.get())


def get_workspace_explicit() -> bool:
    return bool(_WORKSPACE_EXPLICIT.get())


@contextmanager
def workspace_context(workspace: str, explicit: bool = False):
    token = _CURRENT_WORKSPACE.set(normalize_workspace(workspace))
    exp_token = _WORKSPACE_EXPLICIT.set(bool(explicit))
    try:
        yield get_current_workspace()
    finally:
        _WORKSPACE_EXPLICIT.reset(exp_token)
        _CURRENT_WORKSPACE.reset(token)


def _format_db_config(turso_url: str, turso_token: str, raw_db_url: str):
    if turso_url:
        host = turso_url
        for prefix in ("libsql://", "https://", "http://", "sqlite+libsql://"):
            if host.startswith(prefix):
                host = host[len(prefix):]
                break
        host = host.rstrip("/")
        if "?" not in host:
            resolved = f"sqlite+libsql://{host}?secure=true"
        else:
            resolved = f"sqlite+libsql://{host}"
        return resolved, True, False, turso_token

    if raw_db_url.startswith("sqlite+libsql://"):
        return raw_db_url, True, False, turso_token

    is_local_sqlite = raw_db_url.startswith("sqlite")
    return raw_db_url, False, is_local_sqlite, ""


def _default_ug_local_sqlite_url(pg_raw_db_url: str) -> str:
    """Derive an isolated local SQLite path for UG dev/tests when UG_DB_URL is unset."""
    if pg_raw_db_url.startswith("sqlite:///") and not pg_raw_db_url.endswith(":memory:"):
        base_path = pg_raw_db_url[len("sqlite:///"):]
        if base_path and base_path != "finance.db":
            root, ext = os.path.splitext(base_path)
            return f"sqlite:///{root}_ug{ext or '.db'}"
    return "sqlite:///finance_ug.db"


def _resolve_workspace_db_config(workspace: str = "pg"):
    ws = normalize_workspace(workspace)
    pg_turso = (
        os.environ.get("PG_TURSO_DATABASE_URL", "").strip()
        or os.environ.get("TURSO_DATABASE_URL", "").strip()
    )
    if ws == "ug":
        ug_turso = os.environ.get("UG_TURSO_DATABASE_URL", "").strip()
        ug_token = os.environ.get("UG_TURSO_AUTH_TOKEN", "").strip()
        raw_ug_url = os.environ.get("UG_DB_URL", "").strip()
        if not ug_turso and not raw_ug_url:
            if pg_turso:
                # Production PG is on Turso, and UG Turso env vars have not been added yet.
                return None, False, False, ""
            pg_raw = os.environ.get("PG_DB_URL", "").strip() or os.environ.get("DB_URL", "sqlite:///finance.db").strip()
            raw_ug_url = _default_ug_local_sqlite_url(pg_raw)
        return _format_db_config(ug_turso, ug_token, raw_ug_url or "sqlite:///finance_ug.db")

    pg_token = (
        os.environ.get("PG_TURSO_AUTH_TOKEN", "").strip()
        or os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    )
    raw_pg_url = os.environ.get("PG_DB_URL", "").strip() or os.environ.get("DB_URL", "sqlite:///finance.db").strip()
    return _format_db_config(pg_turso, pg_token, raw_pg_url)


def _resolve_db_config():
    return _resolve_workspace_db_config("pg")

DB_URL, IS_TURSO, IS_LOCAL_SQLITE, TURSO_AUTH_TOKEN = _resolve_workspace_db_config("pg")
UG_DB_URL, UG_IS_TURSO, UG_IS_LOCAL_SQLITE, UG_TURSO_AUTH_TOKEN = _resolve_workspace_db_config("ug")

# ── Engine ────────────────────────────────────
# Turso drops an idle HTTP stream after ~10 s, so a pooled connection that sat
# idle longer than this is thrown away and reopened instead of being reused.
_TURSO_MAX_IDLE_SECONDS = float(os.environ.get("TURSO_POOL_MAX_IDLE_SECONDS", "6") or 6)


def _install_idle_guard(eng, max_idle_s: float) -> None:
    @event.listens_for(eng, "checkin")
    def _mark_checkin(_dbapi_connection, connection_record):
        connection_record.info["_checked_in_at"] = time.monotonic()

    @event.listens_for(eng, "checkout")
    def _drop_if_idle(_dbapi_connection, connection_record, _connection_proxy):
        last = connection_record.info.get("_checked_in_at")
        if last is not None and (time.monotonic() - last) > max_idle_s:
            connection_record.info.pop("_checked_in_at", None)
            # The pool discards this connection and opens a fresh one.
            raise sa_exc.DisconnectionError("idle Turso connection recycled")


def _create_engine_for_config(db_url: Optional[str], is_turso: bool, is_local_sqlite: bool, turso_token: str):
    if db_url is None:
        return None
    if os.environ.get("TURSO_HTTP_SCHEMA_ONLY") == "1":
        return create_engine("sqlite:///:memory:")
    if is_turso:
        try:
            connect_args = {"auth_token": turso_token} if turso_token else {}
            if os.environ.get("TURSO_NULLPOOL", "").strip() == "1":
                eng = create_engine(db_url, connect_args=connect_args, poolclass=NullPool)
            else:
                # Reuse connections so each request doesn't pay a fresh TLS handshake to Turso.
                eng = create_engine(
                    db_url,
                    connect_args=connect_args,
                    poolclass=QueuePool,
                    pool_size=8,
                    max_overflow=16,
                    pool_recycle=300,
                )
                _install_idle_guard(eng, _TURSO_MAX_IDLE_SECONDS)

            @event.listens_for(eng, "connect")
            def _set_turso_busy_timeout(dbapi_connection, connection_record):
                try:
                    cursor = dbapi_connection.cursor()
                    cursor.execute("PRAGMA busy_timeout=15000")
                    cursor.close()
                except Exception:
                    pass

            return eng
        except Exception as exc:
            raise RuntimeError(
                "Turso connection requires 'sqlalchemy-libsql' (and 'libsql-experimental'). "
                "On Render use Python 3.12 (backend/.python-version), or unset TURSO_DATABASE_URL "
                "locally to use sqlite:///finance.db. Note: init_turso_schema.py works on any Python "
                f"version over HTTPS. Original error: {exc}"
            ) from exc

    if is_local_sqlite:
        eng = create_engine(db_url, connect_args={"check_same_thread": False})

        # Optimize local SQLite performance, speed and concurrency (never for remote libSQL)
        @event.listens_for(eng, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA cache_size=-64000")  # 64MB cache
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA busy_timeout=30000")  # 30s busy timeout
            cursor.close()

        return eng

    return create_engine(db_url, pool_size=10, max_overflow=20, pool_pre_ping=True)


@lru_cache(maxsize=1)
def get_db_engine():
    db_url, is_turso, is_local_sqlite, turso_token = _resolve_workspace_db_config("pg")
    return _create_engine_for_config(db_url, is_turso, is_local_sqlite, turso_token)


_WORKSPACE_WRITE_LOCKS: dict[str, threading.RLock] = {
    "pg": threading.RLock(),
    "ug": threading.RLock(),
}
_DB_WRITE_LOCK = _WORKSPACE_WRITE_LOCKS["pg"]
_LOCK_BY_ENGINE_ID: dict[int, threading.RLock] = {}
_WRITE_SQL_PREFIXES = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "ALTER",
    "CREATE",
    "DROP",
    "BEGIN IMMEDIATE",
)


def _is_write_statement(statement) -> bool:
    if isinstance(statement, (Insert, Update, Delete)):
        return True
    if isinstance(statement, TextClause):
        upper = statement.text.lstrip().upper()
        return any(upper.startswith(prefix) for prefix in _WRITE_SQL_PREFIXES)
    return False


class RetryingSession(Session):
    """Session subclass that serializes in-process write transactions per database."""

    def __init__(self, *args, **kwargs):
        self._holds_write_lock = False
        super().__init__(*args, **kwargs)
        try:
            bind = self.get_bind()
        except Exception:
            bind = kwargs.get("bind")
        self._write_lock = _LOCK_BY_ENGINE_ID.get(id(bind), _DB_WRITE_LOCK) if bind is not None else _DB_WRITE_LOCK

    def _acquire_write_lock(self) -> None:
        if not self._holds_write_lock:
            self._write_lock.acquire()
            self._holds_write_lock = True

    def _release_write_lock(self) -> None:
        if self._holds_write_lock:
            self._holds_write_lock = False
            self._write_lock.release()

    def execute(self, statement, *args, **kwargs):
        if _is_write_statement(statement):
            self._acquire_write_lock()
        return super().execute(statement, *args, **kwargs)

    def flush(self, objects=None):
        if self.new or self.dirty or self.deleted:
            self._acquire_write_lock()
        return super().flush(objects)

    def commit(self):
        self._acquire_write_lock()
        try:
            result = super().commit()
        finally:
            self._release_write_lock()
        try:
            from read_cache import invalidate_workspace_cache
            invalidate_workspace_cache()
        except Exception:
            pass
        return result

    def rollback(self):
        try:
            return super().rollback()
        finally:
            self._release_write_lock()

    def close(self):
        try:
            return super().close()
        finally:
            self._release_write_lock()


_WORKSPACE_ENGINES: dict[str, Optional[object]] = {}
_WORKSPACE_SESSIONS: dict[str, Optional[sessionmaker]] = {}
Base = declarative_base()


def register_workspace_engine(workspace: str, eng) -> Optional[sessionmaker]:
    """Bind an engine and Session factory to a workspace ('pg' or 'ug')."""
    ws = normalize_workspace(workspace)
    _WORKSPACE_ENGINES[ws] = eng
    if eng is None:
        _WORKSPACE_SESSIONS[ws] = None
        return None
    instrument_engine(eng, "db")
    _LOCK_BY_ENGINE_ID[id(eng)] = _WORKSPACE_WRITE_LOCKS[ws]
    factory = sessionmaker(bind=eng, class_=RetryingSession)
    _WORKSPACE_SESSIONS[ws] = factory
    if ws == "pg":
        globals()["engine"] = eng
        globals()["SessionLocal"] = factory
    return factory


def is_workspace_configured(workspace: str) -> bool:
    ws = normalize_workspace(workspace)
    return _WORKSPACE_ENGINES.get(ws) is not None and _WORKSPACE_SESSIONS.get(ws) is not None


def get_configured_workspaces() -> list[str]:
    return [ws for ws in VALID_WORKSPACES if is_workspace_configured(ws)]


def get_engine(workspace: Optional[str] = None):
    ws = normalize_workspace(workspace) if workspace is not None else get_current_workspace()
    return _WORKSPACE_ENGINES.get(ws)


def get_session_factory(workspace: Optional[str] = None) -> Optional[sessionmaker]:
    ws = normalize_workspace(workspace) if workspace is not None else get_current_workspace()
    return _WORKSPACE_SESSIONS.get(ws)


def get_db_write_lock(workspace: Optional[str] = None) -> threading.RLock:
    ws = normalize_workspace(workspace) if workspace is not None else get_current_workspace()
    return _WORKSPACE_WRITE_LOCKS[ws]


@contextmanager
def open_workspace_session(workspace: str):
    """Open a short-lived Session against a specific workspace ('pg' or 'ug')."""
    ws = normalize_workspace(workspace)
    factory = _WORKSPACE_SESSIONS.get(ws)
    if factory is None:
        raise RuntimeError(f"Workspace '{ws}' database is not configured.")
    db = factory()
    try:
        yield db
    finally:
        db.close()


engine = get_db_engine()
SessionLocal = register_workspace_engine("pg", engine)
_ug_eng = _create_engine_for_config(UG_DB_URL, UG_IS_TURSO, UG_IS_LOCAL_SQLITE, UG_TURSO_AUTH_TOKEN)
register_workspace_engine("ug", _ug_eng)


@event.listens_for(RetryingSession, "before_flush")
def _fill_transaction_currency(session, _flush_context, _instances):
    """Give ORM-added transactions (db.add) the same currency rules as bulk inserts."""
    pending = [obj for obj in session.new if isinstance(obj, Transaction) and not obj.currency]
    if not pending:
        return
    from helpers import assign_transaction_currencies  # lazy: helpers imports models
    with session.no_autoflush:
        assign_transaction_currencies(session, pending)


def get_db():
    ws = get_current_workspace()
    factory = _WORKSPACE_SESSIONS.get(ws)
    if factory is None:
        if ws == "ug":
            raise HTTPException(
                status_code=503,
                detail="Undergraduate (UG) database is not configured yet. Add UG_TURSO_DATABASE_URL and UG_TURSO_AUTH_TOKEN in Cloud Run environment variables.",
            )
        raise HTTPException(status_code=503, detail=f"Database for workspace '{ws}' is not configured.")
    db = factory()
    try:
        yield db
    finally:
        db.close()

# ── Models ────────────────────────────────────
class SystemUser(Base):
    __tablename__ = "system_users"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    username      = Column(String, unique=True, nullable=False)
    password_hash = Column(String, nullable=False)   # bcrypt hash
    password_changed_at = Column(DateTime, server_default=func.now())
    token_version = Column(Integer, nullable=False, default=0, server_default="0")
    role          = Column(String, nullable=False, default="Editor")
    is_active     = Column(Boolean, default=True)


class LoginAttempt(Base):
    """DB-backed sliding-window login attempt tracker (username + client IP)."""
    __tablename__ = "login_attempts"
    key          = Column(String, primary_key=True)
    count        = Column(Integer, nullable=False, default=0)
    window_start = Column(String, nullable=False)
    locked_until = Column(String, nullable=True)


class Student(Base):
    __tablename__ = "students"
    id            = Column(Integer, primary_key=True)
    name          = Column(String)
    level         = Column(String, nullable=True)  # "UG" or "PG"
    arabic_name   = Column(String, nullable=True)
    college       = Column(String)
    program       = Column(String)
    birth_date    = Column(Date)
    email         = Column(String)
    personal_email = Column(String, nullable=True)
    mobile        = Column(String)
    national_id   = Column(String)
    nationality   = Column(String)
    admit_year    = Column(Integer)
    price_per_hr  = Column(Float)
    financial_dimension = Column(String, nullable=True)
    guardian_name = Column(String, nullable=True)
    guardian_mobile = Column(String, nullable=True)
    
    # 🟢 التعديلات الجديدة في الـ Master Data للطالب
    is_sponsored  = Column(Boolean, default=False)
    sponsor_name  = Column(String, nullable=True)
    general_notes = Column(String, nullable=True)
    sibling_id    = Column(Integer, ForeignKey("students.id"), nullable=True)
    use_custom_rate = Column(Boolean, default=False, server_default="0")
class ScholarshipType(Base):
    __tablename__ = "scholarship_types"
    id   = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, unique=True)


class ScholarshipMapping(Base):
    __tablename__ = "scholarship_mappings"
    id = Column(Integer, primary_key=True, autoincrement=True)
    charge_code = Column(String, unique=True, nullable=False, index=True)
    scholarship_type_id = Column(Integer, ForeignKey("scholarship_types.id"), nullable=False)


class StudentScholarship(Base):
    __tablename__ = "student_scholarships"
    id                 = Column(Integer, primary_key=True, autoincrement=True)
    student_id         = Column(Integer, ForeignKey("students.id"), nullable=False)
    scholarship_type_id= Column(Integer, ForeignKey("scholarship_types.id"), nullable=False, index=True)
    # Always stored as 0–100 (percentage points, NOT a decimal fraction)
    percentage         = Column(Float, nullable=False)
    term               = Column(String, nullable=False, default="Spring")
    academic_year      = Column(Integer, nullable=False)
    is_active          = Column(Boolean, default=True)
    internal_note      = Column(String, nullable=True) # 🟢 ملاحظة داخلية للخصم/المنحة


class StudentStatus(Base):
    __tablename__ = "student_statuses"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    student_id   = Column(Integer, ForeignKey("students.id"), nullable=False)
    term         = Column(String, nullable=False)
    academic_year= Column(Integer, nullable=False)
    status       = Column(String, nullable=False)


class FinancialStatusHistory(Base):
    __tablename__ = "financial_status_history"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    student_id    = Column(Integer, ForeignKey("students.id"), nullable=False)
    status        = Column(String, nullable=False) # Good Standing, Financial Hold, Cleared
    comment       = Column(String, nullable=False)
    term          = Column(String, nullable=False)
    academic_year = Column(Integer, nullable=False)
    created_at    = Column(DateTime, default=func.now())
    created_by    = Column(String, nullable=True)


class Transaction(Base):
    __tablename__ = "transactions"
    id               = Column(Integer, primary_key=True, autoincrement=True)
    reference_no     = Column(String, unique=True)
    batch_id         = Column(String, nullable=True)
    student_id       = Column(Integer, ForeignKey("students.id"))
    scholarship_type_id = Column(Integer, ForeignKey("scholarship_types.id"), nullable=True, index=True)
    transaction_type = Column(String, nullable=False)
    description      = Column(String)
    
    # 🟢 حقل الـ Internal Note (للملاحظات المخفية عن الطالب في الـ PDF)
    internal_note    = Column(String, nullable=True)
    
    # PC Integration specific
    pc_charge_credit_number = Column(String, nullable=True)
    pc_receipt_number       = Column(String, nullable=True)
    
    hours_change     = Column(Float, default=0.0)
    remedial_hours_change = Column(Float, default=0.0, server_default="0")
    debit            = Column(Money, default=0)
    credit           = Column(Money, default=0)
    # ISO currency of debit/credit. Tuition (and scholarships derived from it) for
    # non-Egyptian students is USD; everything else defaults to EGP.
    currency         = Column(String(3), nullable=False, default="EGP", server_default="EGP")
    entry_date       = Column(Date, nullable=False)
    term             = Column(String, nullable=False)
    academic_year    = Column(Integer, nullable=False)
    created_at       = Column(DateTime, server_default=func.now())


class RefCounter(Base):
    """Single-row counter that replaces the slow full-table scan."""
    __tablename__ = "ref_counter"
    id  = Column(Integer, primary_key=True, default=1)
    seq = Column(Integer, default=0, nullable=False)


class DeletedBatchLog(Base):
    __tablename__ = "deleted_batch_logs"
    id               = Column(Integer, primary_key=True, autoincrement=True)
    batch_id         = Column(String, nullable=False)
    transaction_type = Column(String)
    record_count     = Column(Integer)
    total_debit      = Column(Money)
    total_credit     = Column(Money)
    deleted_by       = Column(String)
    deleted_at       = Column(DateTime, server_default=func.now())


class PolicyDocument(Base):
    __tablename__ = "policy_documents"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    title        = Column(String, nullable=False)
    academic_year= Column(String, nullable=False)
    file_name    = Column(String, nullable=False)
    file_data    = Column(SafeLargeBinary, nullable=False, default=b"")
    storage_key  = Column(String(512), nullable=True)
    content_type = Column(String(120), nullable=True)
    size_bytes   = Column(Integer, nullable=True)
    uploaded_by  = Column(String)
    uploaded_at  = Column(DateTime, server_default=func.now())


class PaymentLink(Base):
    """A/R accounting metadata for a payment that lives in the Fawry Query database.

    The payment itself (amount, date, bank, student, mapping) is read live from
    Fawry's `transactions` table by `fawry_ref`; nothing is copied. A/R only stores
    what Fawry doesn't have: which term it counts toward and its currency.
    """
    __tablename__ = "payment_links"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    fawry_ref       = Column(String, nullable=False, unique=True, index=True)
    reference_no    = Column(String, nullable=False, index=True)   # A/R PAY-xxxxxx
    student_id      = Column(Integer, nullable=False, index=True)
    term            = Column(String, nullable=False)
    academic_year   = Column(Integer, nullable=False)
    currency        = Column(String(3), nullable=False, default="EGP", server_default="EGP")
    fee_invoice_ref = Column(String, nullable=True)   # FEE-xxxxxx auto-created for Other Fees payments
    allocations_json = Column(String, nullable=True)  # JSON [{term, academic_year, amount}] when split across semesters
    batch_id        = Column(String, nullable=True, index=True)
    created_by      = Column(String, nullable=True)
    created_at      = Column(DateTime, server_default=func.now())


Index("ix_payment_links_term_year", PaymentLink.term, PaymentLink.academic_year)


class Sponsor(Base):
    """A corporate / organization account that pays (part of) students' tuition.

    Students point at a sponsor through Student.sponsor_name (same text as
    Sponsor.name). The sponsor's own receivable lives in sponsor_transactions.
    """
    __tablename__ = "sponsors"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    name         = Column(String, nullable=False, unique=True, index=True)
    sponsor_type = Column(String, nullable=False, default="Corporate", server_default="Corporate")
    contact_name = Column(String, nullable=True)
    email        = Column(String, nullable=True)
    phone        = Column(String, nullable=True)
    tax_id       = Column(String, nullable=True)
    notes        = Column(String, nullable=True)
    is_active    = Column(Boolean, nullable=False, default=True, server_default="1")
    created_by   = Column(String, nullable=True)
    created_at   = Column(DateTime, server_default=func.now())


class SponsorTransaction(Base):
    """Sponsor ledger: charges (debit, e.g. a student's tuition share billed to
    the sponsor), payments and adjustments. Amount sign follows the student
    ledger: debit increases what the sponsor owes."""
    __tablename__ = "sponsor_transactions"
    id               = Column(Integer, primary_key=True, autoincrement=True)
    reference_no     = Column(String, nullable=False, unique=True)
    sponsor_id       = Column(Integer, ForeignKey("sponsors.id"), nullable=False)
    student_id       = Column(Integer, nullable=True, index=True)
    transaction_type = Column(String, nullable=False)   # Sponsor Charge | Sponsor Payment | Sponsor Adjustment
    description      = Column(String, nullable=True)
    debit            = Column(Money, default=0)
    credit           = Column(Money, default=0)
    currency         = Column(String(3), nullable=False, default="EGP", server_default="EGP")
    entry_date       = Column(Date, nullable=False)
    term             = Column(String, nullable=True)
    academic_year    = Column(Integer, nullable=True)
    # Student-ledger reference this charge mirrors (e.g. the SCH- sponsor-share
    # credit). Unique so the same share can never be billed twice.
    source_ref       = Column(String, nullable=True, unique=True)
    external_ref     = Column(String, nullable=True)   # cheque / bank transfer no.
    batch_id         = Column(String, nullable=True, index=True)
    created_by       = Column(String, nullable=True)
    created_at       = Column(DateTime, server_default=func.now())


Index("ix_sponsor_tx_sponsor_term", SponsorTransaction.sponsor_id, SponsorTransaction.term, SponsorTransaction.academic_year)


class DisputeLog(Base):
    """Stores student account disputes and internal follow-up logs."""
    __tablename__ = "dispute_logs"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    is_disputed = Column(Boolean, default=False)
    notes      = Column(String, nullable=True)
    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class AuditLog(Base):
    """Immutable record of every write operation."""
    __tablename__ = "audit_logs"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    username   = Column(String, nullable=False)
    action     = Column(String, nullable=False)   # e.g. "POST_PAYMENT"
    target     = Column(String)                   # e.g. "student_id=26100123"
    detail     = Column(String)                   # free-text summary
    created_at = Column(DateTime, server_default=func.now())


class SystemConfig(Base):
    __tablename__ = "system_configs"
    key           = Column(String, primary_key=True)
    value         = Column(String, nullable=False)


class TuitionPricePolicy(Base):
    __tablename__ = "tuition_price_policies"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    academic_year = Column(String, nullable=False)
    college       = Column(String, nullable=False)
    level         = Column(String, nullable=False)
    cohort        = Column(String, nullable=False, default="ALL", server_default="ALL")
    price_per_hr  = Column(Float, nullable=False, default=0.0)
    price_per_hr_usd = Column(Float, nullable=True)
    remedial_price_per_hr = Column(Float, nullable=True)
    remedial_price_per_hr_usd = Column(Float, nullable=True)
    notes         = Column(String, nullable=True)
    updated_by    = Column(String, nullable=True)
    updated_at    = Column(DateTime, server_default=func.now(), onupdate=func.now())


class PaymentPlan(Base):
    __tablename__ = "payment_plans"
    id                      = Column(Integer, primary_key=True, autoincrement=True)
    name                    = Column(String, nullable=False)
    term                    = Column(String, nullable=False)
    academic_year           = Column(String, nullable=False)
    is_active               = Column(Boolean, default=True, nullable=False)
    tolerance_egp           = Column(Money, default=50.0, nullable=False)
    tolerance_usd           = Column(Money, default=5.0, nullable=False)
    late_fee_enabled        = Column(Boolean, default=False, nullable=False)
    late_fee_type           = Column(String, default="fixed", nullable=False)   # "fixed" | "percent"
    late_fee_amount_egp     = Column(Money, default=0.0, nullable=False)
    late_fee_amount_usd     = Column(Money, default=0.0, nullable=False)
    late_fee_percent        = Column(Float, default=0.0, nullable=False)
    hold_enabled            = Column(Boolean, default=False, nullable=False)
    hold_fee_enabled        = Column(Boolean, default=False, nullable=False)
    hold_fee_amount_egp     = Column(Money, default=0.0, nullable=False)
    hold_fee_amount_usd     = Column(Money, default=0.0, nullable=False)
    exclude_sponsored       = Column(Boolean, default=True, nullable=False)
    include_prior_arrears   = Column(Boolean, default=True, nullable=False)
    notes                   = Column(String, nullable=True)
    created_by              = Column(String, nullable=True)
    created_at              = Column(DateTime, server_default=func.now())
    updated_by              = Column(String, nullable=True)
    updated_at              = Column(DateTime, server_default=func.now(), onupdate=func.now())


class PaymentPlanInstallment(Base):
    __tablename__ = "payment_plan_installments"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    plan_id       = Column(Integer, ForeignKey("payment_plans.id", ondelete="CASCADE"), nullable=False)
    seq           = Column(Integer, nullable=False)
    label         = Column(String, nullable=False)
    percentage    = Column(Float, nullable=False)
    due_date      = Column(Date, nullable=False)
    grace_days    = Column(Integer, default=0, nullable=False)


class StudentPaymentOverride(Base):
    __tablename__ = "student_payment_overrides"
    id                   = Column(Integer, primary_key=True, autoincrement=True)
    plan_id              = Column(Integer, ForeignKey("payment_plans.id", ondelete="CASCADE"), nullable=False)
    student_id           = Column(Integer, nullable=False)
    installment_seq      = Column(Integer, nullable=True)   # NULL => applies to all installments / whole semester
    custom_due_date      = Column(Date, nullable=True)
    exempt_late_fee      = Column(Boolean, default=False, nullable=False)
    exempt_hold          = Column(Boolean, default=False, nullable=False)
    custom_schedule_json = Column(String, nullable=True)    # Optional JSON [{seq, label, percentage, due_date, grace_days}]
    notes                = Column(String, nullable=True)
    created_by           = Column(String, nullable=True)
    created_at           = Column(DateTime, server_default=func.now())
    updated_by           = Column(String, nullable=True)
    updated_at           = Column(DateTime, server_default=func.now(), onupdate=func.now())


class PowerCampusHoldState(Base):
    __tablename__ = "powercampus_hold_states"
    student_id         = Column(Integer, primary_key=True)
    is_held            = Column(Boolean, default=False, nullable=False)
    hold_reason        = Column(String, nullable=True)
    last_plan_id       = Column(Integer, nullable=True)
    confirmed_by       = Column(String, nullable=True)
    confirmed_at       = Column(DateTime, nullable=True)
    released_by        = Column(String, nullable=True)
    released_at        = Column(DateTime, nullable=True)


class PaymentPlanFeeLog(Base):
    __tablename__ = "payment_plan_fee_logs"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    plan_id         = Column(Integer, ForeignKey("payment_plans.id", ondelete="CASCADE"), nullable=False)
    student_id      = Column(Integer, nullable=False)
    installment_seq = Column(Integer, nullable=False)
    fee_kind        = Column(String, nullable=False)   # "late_fee" | "hold_fee"
    amount          = Column(Money, nullable=False)
    currency        = Column(String, default="EGP", nullable=False)
    batch_id        = Column(String, nullable=False)
    transaction_id  = Column(Integer, nullable=True)
    applied_by      = Column(String, nullable=True)
    applied_at      = Column(DateTime, server_default=func.now())


class StudentAttachment(Base):
    __tablename__ = "student_attachments"
    id                = Column(Integer, primary_key=True, autoincrement=True)
    student_id        = Column(Integer, nullable=False)
    category          = Column(String(40), nullable=False, default="Other")
    reference_no      = Column(String(64), nullable=True)
    original_filename = Column(String(255), nullable=False)
    content_type      = Column(String(120), nullable=False)
    size_bytes        = Column(Integer, nullable=False)
    storage_key       = Column(String(512), nullable=False, unique=True)
    notes             = Column(String(500), nullable=True)
    uploaded_by       = Column(String(120), nullable=True)
    created_at        = Column(DateTime, server_default=func.now())


# ── Indexes (performance) ─────────────────────
# Single-column indexes already covered by composite leading columns
# (ix_tx_student, ix_tx_term_yr, ix_ss_student, ix_stat_student) are omitted
# to cut write amplification on Turso (dropped on existing DBs by migration 10).
Index("ix_tx_batch",    Transaction.batch_id)
Index("ix_tx_year",     Transaction.academic_year)  # DISTINCT years skip-scan for lookups

# ⚡ Performance optimizations compound & search indices
Index("ix_student_name",        Student.name)
Index("ix_student_level",       Student.level)
Index("ix_student_college",     Student.college)
Index("ix_student_email",       Student.email)
Index("ix_stat_student_id",     StudentStatus.student_id, StudentStatus.id)
Index("ix_stat_status_term_yr", StudentStatus.status, StudentStatus.term, StudentStatus.academic_year)
Index("ix_tx_student_term_yr",  Transaction.student_id, Transaction.term, Transaction.academic_year)
Index("ix_tx_term_yr_type",     Transaction.term, Transaction.academic_year, Transaction.transaction_type)
Index("ix_tx_entry_date",       Transaction.entry_date)
Index("ix_tx_pc_cc",            Transaction.pc_charge_credit_number)
Index("ix_tx_pc_rcpt",          Transaction.pc_receipt_number)
Index("ix_ss_student_term_yr",  StudentScholarship.student_id, StudentScholarship.term, StudentScholarship.academic_year)
Index("ix_fin_hist_student_created", FinancialStatusHistory.student_id, FinancialStatusHistory.created_at)
Index("ix_dispute_student",     DisputeLog.student_id)
Index("ix_del_batch_at",        DeletedBatchLog.deleted_at)
Index("ix_audit_created_at",    AuditLog.created_at)
Index("ix_audit_user_action",   AuditLog.username, AuditLog.action)
Index("ux_tuition_policy_yr_col_lvl_coh", TuitionPricePolicy.academic_year, TuitionPricePolicy.college, TuitionPricePolicy.level, TuitionPricePolicy.cohort, unique=True)
Index("ix_tuition_policy_yr", TuitionPricePolicy.academic_year)
Index("ux_payment_plan_term_yr", PaymentPlan.term, PaymentPlan.academic_year, unique=True)
Index("ix_pp_inst_plan", PaymentPlanInstallment.plan_id, PaymentPlanInstallment.seq)
Index("ux_student_override_plan_sid", StudentPaymentOverride.plan_id, StudentPaymentOverride.student_id, unique=True)
Index("ux_pp_fee_unique", PaymentPlanFeeLog.plan_id, PaymentPlanFeeLog.student_id, PaymentPlanFeeLog.installment_seq, PaymentPlanFeeLog.fee_kind, unique=True)
Index("ix_pp_fee_batch", PaymentPlanFeeLog.batch_id)
Index("ix_attach_student_created", StudentAttachment.student_id, StudentAttachment.created_at)
Index("ix_attach_student_ref", StudentAttachment.student_id, StudentAttachment.reference_no)


# ── Schema migrations & init ──────────────────
def run_migrations(target_engine=None):
    """Apply the numbered steps in schema_migrations.py that this database lacks."""
    from schema_migrations import apply_migrations
    eng = target_engine if target_engine is not None else get_engine("pg")
    if eng is not None:
        apply_migrations(eng)


def _ensure_declared_indexes(target_engine=None):
    """create_all only builds indexes together with a new table, so an index declared
    after its table already existed was never created. Add any that are missing
    (one catalog read; SQLite/libSQL only)."""
    eng = target_engine if target_engine is not None else get_engine("pg")
    if eng is None or eng.dialect.name != "sqlite":
        return
    try:
        with eng.connect() as conn:
            existing = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))}
        missing = [
            idx for table in Base.metadata.sorted_tables for idx in table.indexes
            if idx.name and idx.name not in existing
        ]
    except Exception as e:
        print(f"Note: index check skipped: {e}")
        return
    for idx in missing:
        try:
            with eng.begin() as conn:
                idx.create(conn, checkfirst=False)
            print(f"Created missing index {idx.name}")
        except Exception as e:
            print(f"Note: could not create index {idx.name}: {e}")


def _sync_shared_active_period() -> None:
    """Keep ACTIVE_ACADEMIC_YEAR, ACTIVE_TERM, DEFAULT_YEAR aligned across PG & UG on startup."""
    if not (is_workspace_configured("pg") and is_workspace_configured("ug")):
        return
    if get_engine("pg") is get_engine("ug"):
        return
    keys = ("ACTIVE_ACADEMIC_YEAR", "ACTIVE_TERM", "DEFAULT_YEAR", "FAWRY_ACTIVE_TERM_BANKS")
    try:
        with open_workspace_session("pg") as pg_db:
            pg_vals = {
                row.key: row.value
                for row in pg_db.query(SystemConfig).filter(SystemConfig.key.in_(keys)).all()
            }
        if not pg_vals:
            return
        with open_workspace_session("ug") as ug_db:
            changed = False
            for k, v in pg_vals.items():
                existing = ug_db.query(SystemConfig).filter(SystemConfig.key == k).first()
                if existing is None:
                    ug_db.add(SystemConfig(key=k, value=v))
                    changed = True
                elif existing.value != v:
                    existing.value = v
                    changed = True
            if changed:
                ug_db.commit()
    except Exception as exc:
        print(f"Note: active period sync skipped: {exc}")


def init_db(workspace: Optional[str] = None):
    """Explicitly create schema tables/indexes and apply additive column migrations."""
    targets = [normalize_workspace(workspace)] if workspace is not None else get_configured_workspaces()
    for ws in targets:
        eng = get_engine(ws)
        if eng is None:
            continue
        Base.metadata.create_all(eng)
        run_migrations(eng)
        _ensure_declared_indexes(eng)
        factory = get_session_factory(ws)
        if factory is not None:
            with factory() as db:
                sync_ref_counter(db)
    if workspace is None:
        _sync_shared_active_period()
    from auth_store import get_auth_store
    get_auth_store().init_schema()

# ── Seed default users (first run only) ───────
def seed_default_users():
    from auth_store import PRIMARY_ADMIN_EMAIL, get_auth_store
    from api.auth import hash_pw

    auth_store = get_auth_store()
    if not auth_store.is_remote_turso and not auth_store.has_any_users():
        admin_pw = os.getenv("SEED_ADMIN_PW")
        if not admin_pw:
            print('WARNING: SEED_ADMIN_PW not set — skipping user seed.')
            print('Set this env var on first deploy, then restart the service.')
        else:
            auth_store.create_user(PRIMARY_ADMIN_EMAIL, hash_pw(admin_pw), "admin", "system")
            editor_pw = os.getenv("SEED_EDITOR_PW")
            if editor_pw:
                auth_store.create_user("abdo_finance@nu.edu.eg", hash_pw(editor_pw), "operator", "system")

    for ws in get_configured_workspaces():
        factory = get_session_factory(ws)
        if factory is None:
            continue
        with factory() as db:
            if db.get(RefCounter, 1) is None:
                db.add(RefCounter(id=1, seq=0))
                db.commit()

def sync_ref_counter(db):
    """Called once at startup to align counter with actual max ID."""
    max_id = db.query(func.max(Transaction.id)).scalar() or 0
    row = db.get(RefCounter, 1)
    if row is None:
        db.add(RefCounter(id=1, seq=max_id + 100 if max_id > 0 else 0))
        db.commit()
    elif row.seq < max_id:
        row.seq = max_id + 100
        db.commit()


# ── Atomic Ref-counter helpers ────────────────
def next_ref_sequence(db) -> int:
    return next_ref_block(db, 1)


def next_ref_block(db, count: int) -> int:
    if count <= 0:
        count = 1
    res = with_db_write_retry(
        lambda: db.execute(
            text("UPDATE ref_counter SET seq = seq + :inc WHERE id = 1 RETURNING seq"),
            {"inc": count},
        ).fetchone()
    )
    if res is not None:
        new_seq = int(res[0])
        return new_seq - count + 1

    # Row id=1 did not exist yet
    row = RefCounter(id=1, seq=count)
    db.add(row)
    db.flush()
    return 1


import logging
try:
    from pythonjsonlogger.json import JsonFormatter
except ImportError:
    from pythonjsonlogger import jsonlogger
    JsonFormatter = jsonlogger.JsonFormatter

# Set up structured JSON logger
audit_logger = logging.getLogger("finance_audit")
audit_logger.setLevel(logging.INFO)
if not audit_logger.handlers:
    audit_log_path = os.getenv("AUDIT_LOG_PATH")
    if audit_log_path:
        log_handler = logging.FileHandler(audit_log_path)
    else:
        log_handler = logging.StreamHandler()
        
    formatter = JsonFormatter('%(asctime)s %(levelname)s %(name)s %(message)s')
    log_handler.setFormatter(formatter)
    audit_logger.addHandler(log_handler)

# ── Audit helper ──────────────────────────────
def write_audit(db, username: str, action: str, target: str = "", detail: str = ""):
    db.add(AuditLog(username=username, action=action, target=target, detail=detail))
    audit_logger.info("Audit Event", extra={
        "audit_username": username,
        "audit_action": action,
        "audit_target": target,
        "audit_detail": detail
    })
    # caller is responsible for commit


# ── Cached lookups ────────────────────────────
@lru_cache(maxsize=4)
def _get_static_lookups_for_workspace(ws: str):
    with workspace_context(ws):
        with open_workspace_session(ws) as s:
            sch_map = {sch.name: sch.id for sch in s.query(ScholarshipType).all()}
            bind = s.get_bind()
            if bind is not None and bind.dialect.name == "sqlite":
                # Loose index skip-scan over ix_student_college and ix_tx_year:
                # reads ~15-20 rows instead of scanning all students/transactions.
                colleges = [
                    r[0]
                    for r in s.execute(text("""
                        WITH RECURSIVE cols(c) AS (
                            SELECT MIN(college) FROM students WHERE college IS NOT NULL
                            UNION ALL
                            SELECT (SELECT MIN(college) FROM students WHERE college > c) FROM cols WHERE c IS NOT NULL
                        )
                        SELECT c FROM cols WHERE c IS NOT NULL
                    """)).fetchall()
                    if r[0]
                ]
                years = [
                    r[0]
                    for r in s.execute(text("""
                        WITH RECURSIVE yrs(y) AS (
                            SELECT MIN(academic_year) FROM transactions WHERE academic_year IS NOT NULL
                            UNION ALL
                            SELECT (SELECT MIN(academic_year) FROM transactions WHERE academic_year > y) FROM yrs WHERE y IS NOT NULL
                        )
                        SELECT y FROM yrs WHERE y IS NOT NULL
                    """)).fetchall()
                    if r[0]
                ]
            else:
                colleges = [c[0] for c in s.query(Student.college).distinct().all() if c[0]]
                years = [y[0] for y in s.query(Transaction.academic_year).distinct().all() if y[0]]

            if not years:
                from config import get_config_value
                years = [int(get_config_value("DEFAULT_YEAR"))]

            return sch_map, colleges, years


def get_static_lookups(workspace: Optional[str] = None):
    ws = normalize_workspace(workspace) if workspace is not None else get_current_workspace()
    return _get_static_lookups_for_workspace(ws)


get_static_lookups.cache_clear = _get_static_lookups_for_workspace.cache_clear
get_static_lookups.cache_info = _get_static_lookups_for_workspace.cache_info


def note_transaction_years(txns_or_years, workspace: Optional[str] = None) -> None:
    """Call after posting transactions instead of get_static_lookups.cache_clear().

    Postings only add transactions, and the only part of the cached lookups they
    can change is the list of years. So the cache (whose rebuild scans the whole
    transactions table) is cleared only when a year shows up that isn't listed."""
    if _get_static_lookups_for_workspace.cache_info().currsize == 0:
        return
    years: set[int] = set()
    for t in txns_or_years or []:
        y = t.get("academic_year") if isinstance(t, dict) else getattr(t, "academic_year", t)
        try:
            if y is not None:
                years.add(int(y))
        except (TypeError, ValueError):
            continue
    ws = normalize_workspace(workspace) if workspace is not None else get_current_workspace()
    _, _, cached_years = _get_static_lookups_for_workspace(ws)
    if years - set(cached_years):
        _get_static_lookups_for_workspace.cache_clear()
