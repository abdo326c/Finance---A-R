# models.py
# ─────────────────────────────────────────────
# SQLAlchemy ORM models + DB engine + helpers
# All DB indexes are declared here.
# ─────────────────────────────────────────────
import os
from request_timing import instrument_engine
import threading
import time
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

def _resolve_db_config():
    turso_url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    turso_token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    raw_db_url = os.environ.get("DB_URL", "sqlite:///finance.db").strip()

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

DB_URL, IS_TURSO, IS_LOCAL_SQLITE, TURSO_AUTH_TOKEN = _resolve_db_config()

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


@lru_cache(maxsize=1)
def get_db_engine():
    if os.environ.get("TURSO_HTTP_SCHEMA_ONLY") == "1":
        return create_engine("sqlite:///:memory:")
    db_url, is_turso, is_local_sqlite, turso_token = _resolve_db_config()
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
            cursor.execute("PRAGMA cache_size=-64000") # 64MB cache
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA busy_timeout=30000") # 30s busy timeout
            cursor.close()
            
        return eng

    return create_engine(db_url, pool_size=10, max_overflow=20, pool_pre_ping=True)

_DB_WRITE_LOCK = threading.RLock()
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
    """Session subclass that serializes in-process write transactions cleanly."""

    def __init__(self, *args, **kwargs):
        self._holds_write_lock = False
        super().__init__(*args, **kwargs)

    def _acquire_write_lock(self) -> None:
        if not self._holds_write_lock:
            _DB_WRITE_LOCK.acquire()
            self._holds_write_lock = True

    def _release_write_lock(self) -> None:
        if self._holds_write_lock:
            self._holds_write_lock = False
            _DB_WRITE_LOCK.release()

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
            return super().commit()
        finally:
            self._release_write_lock()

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


engine       = get_db_engine()
instrument_engine(engine, "db")  # per-request query counts (Server-Timing)
Base         = declarative_base()
SessionLocal = sessionmaker(bind=engine, class_=RetryingSession)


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
    db = SessionLocal()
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
    student_id         = Column(Integer, ForeignKey("students.id"), nullable=False, index=True)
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
    student_id    = Column(Integer, ForeignKey("students.id"), nullable=False, index=True)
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
    student_id       = Column(Integer, ForeignKey("students.id"), index=True)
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
    file_data    = Column(LargeBinary, nullable=False)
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
    sponsor_id       = Column(Integer, ForeignKey("sponsors.id"), nullable=False, index=True)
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


# ── Indexes (performance) ─────────────────────
Index("ix_tx_student",  Transaction.student_id)
Index("ix_tx_batch",    Transaction.batch_id)
Index("ix_tx_term_yr",  Transaction.term, Transaction.academic_year)
Index("ix_tx_year",     Transaction.academic_year)  # DISTINCT years for the lookups
Index("ix_ss_student",  StudentScholarship.student_id)
Index("ix_stat_student",StudentStatus.student_id)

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


# ── Dynamic Schema Migrations & Init ──────────
def run_migrations():
    from sqlalchemy import inspect
    try:
        inspector = inspect(engine)
        table_names = inspector.get_table_names()

        if "system_users" in table_names:
            user_cols = [c["name"] for c in inspector.get_columns("system_users")]
            with engine.begin() as conn:
                col_type = "TIMESTAMP WITH TIME ZONE" if "postgres" in DB_URL else "DATETIME"
                bool_type = "BOOLEAN"
                if "password_changed_at" not in user_cols:
                    conn.execute(text(f"ALTER TABLE system_users ADD COLUMN password_changed_at {col_type} DEFAULT CURRENT_TIMESTAMP"))
                if "is_active" not in user_cols:
                    conn.execute(text(f"ALTER TABLE system_users ADD COLUMN is_active {bool_type} DEFAULT TRUE"))
                if "token_version" not in user_cols:
                    conn.execute(text("ALTER TABLE system_users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"))
                    
        if "students" in table_names:
            student_cols = [c["name"] for c in inspector.get_columns("students")]
            with engine.begin() as conn:
                for col_name in ("level", "arabic_name", "personal_email", "guardian_name", "guardian_mobile"):
                    if col_name not in student_cols:
                        conn.execute(text(f"ALTER TABLE students ADD COLUMN {col_name} VARCHAR NULL"))
                if "use_custom_rate" not in student_cols:
                    conn.execute(text("ALTER TABLE students ADD COLUMN use_custom_rate BOOLEAN DEFAULT FALSE"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_student_level ON students (level)"))

        if "student_scholarships" in table_names:
            columns = [c["name"] for c in inspector.get_columns("student_scholarships")]
            if "internal_note" not in columns:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE student_scholarships ADD COLUMN internal_note VARCHAR(1000) NULL"))
                    
        if "transactions" in table_names:
            tx_cols = [c["name"] for c in inspector.get_columns("transactions")]
            with engine.begin() as conn:
                if "pc_charge_credit_number" not in tx_cols:
                    conn.execute(text("ALTER TABLE transactions ADD COLUMN pc_charge_credit_number VARCHAR NULL"))
                if "pc_receipt_number" not in tx_cols:
                    conn.execute(text("ALTER TABLE transactions ADD COLUMN pc_receipt_number VARCHAR NULL"))
                if "remedial_hours_change" not in tx_cols:
                    conn.execute(text("ALTER TABLE transactions ADD COLUMN remedial_hours_change FLOAT DEFAULT 0"))
                if "currency" not in tx_cols:
                    conn.execute(text("ALTER TABLE transactions ADD COLUMN currency VARCHAR(3) NOT NULL DEFAULT 'EGP'"))

        if "tuition_price_policies" in table_names:
            pol_cols = [c["name"] for c in inspector.get_columns("tuition_price_policies")]
            with engine.begin() as conn:
                for col_name in ("price_per_hr_usd", "remedial_price_per_hr", "remedial_price_per_hr_usd"):
                    if col_name not in pol_cols:
                        conn.execute(text(f"ALTER TABLE tuition_price_policies ADD COLUMN {col_name} FLOAT NULL"))
                if "cohort" not in pol_cols:
                    conn.execute(text("ALTER TABLE tuition_price_policies ADD COLUMN cohort VARCHAR NOT NULL DEFAULT 'ALL'"))
                conn.execute(text("DROP INDEX IF EXISTS ux_tuition_policy_yr_col_lvl"))
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_tuition_policy_yr_col_lvl_coh ON tuition_price_policies (academic_year, college, level, cohort)"))

        if "system_configs" in table_names:
            with engine.begin() as conn:
                row = conn.execute(text("SELECT value FROM system_configs WHERE key = 'VALID_COLLEGES'")).fetchone()
                if row and row[0]:
                    import json as _json
                    try:
                        cols_list = _json.loads(row[0])
                        if isinstance(cols_list, list) and "ENG" in cols_list and "EEE" not in cols_list:
                            if "MOT" in cols_list:
                                cols_list.insert(cols_list.index("MOT") + 1, "EEE")
                            elif "UNASSIGNED" in cols_list:
                                cols_list.insert(cols_list.index("UNASSIGNED"), "EEE")
                            else:
                                cols_list.append("EEE")
                            conn.execute(
                                text("UPDATE system_configs SET value = :val WHERE key = 'VALID_COLLEGES'"),
                                {"val": _json.dumps(cols_list)},
                            )
                    except Exception:
                        pass
            
            # Enable pg_trgm for fast ILIKE searches (if PostgreSQL)
            if "postgres" in DB_URL:
                with engine.begin() as conn:
                    conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm;"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_student_name_trgm ON students USING gin (name gin_trgm_ops);"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_student_email_trgm ON students USING gin (email gin_trgm_ops);"))
            
    except Exception as e:
        print(f"Note: Database auto-migration alert: {e}")


def _ensure_declared_indexes():
    """create_all only builds indexes together with a new table, so an index declared
    after its table already existed was never created. Add any that are missing
    (one catalog read; SQLite/libSQL only)."""
    if engine.dialect.name != "sqlite":
        return
    try:
        with engine.connect() as conn:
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
            with engine.begin() as conn:
                idx.create(conn, checkfirst=False)
            print(f"Created missing index {idx.name}")
        except Exception as e:
            print(f"Note: could not create index {idx.name}: {e}")


def init_db():
    """Explicitly create schema tables/indexes and apply additive column migrations."""
    Base.metadata.create_all(engine)
    run_migrations()
    _ensure_declared_indexes()
    from auth_store import get_auth_store
    get_auth_store().init_schema()

# ── Seed default users (first run only) ───────
def seed_default_users():
    from auth_store import PRIMARY_ADMIN_EMAIL, get_auth_store
    from api.auth import hash_pw

    auth_store = get_auth_store()
    if auth_store.is_remote_turso:
        return

    if not auth_store.has_any_users():
        admin_pw = os.getenv("SEED_ADMIN_PW")
        if not admin_pw:
            print('WARNING: SEED_ADMIN_PW not set — skipping user seed.')
            print('Set this env var on first deploy, then restart the service.')
        else:
            auth_store.create_user(PRIMARY_ADMIN_EMAIL, hash_pw(admin_pw), "admin", "system")
            editor_pw = os.getenv("SEED_EDITOR_PW")
            if editor_pw:
                auth_store.create_user("abdo_finance@nu.edu.eg", hash_pw(editor_pw), "operator", "system")

    db = SessionLocal()
    try:
        if db.get(RefCounter, 1) is None:
            db.add(RefCounter(id=1, seq=0))
            db.commit()
    finally:
        db.close()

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
@lru_cache(maxsize=1)
def get_static_lookups():
    from contextlib import contextmanager
    with contextmanager(get_db)() as s:
        sch_map  = {sch.name: sch.id for sch in s.query(ScholarshipType).all()}
        colleges = [c[0] for c in s.query(Student.college).distinct().all() if c[0]]
        years    = [y[0] for y in s.query(Transaction.academic_year).distinct().all() if y[0]]
        
        # حماية بسيطة لو years رجعت فاضية
        if not years:
            from config import get_config_value
            years = [int(get_config_value("DEFAULT_YEAR"))]
            
        return sch_map, colleges, years


def note_transaction_years(txns_or_years) -> None:
    """Call after posting transactions instead of get_static_lookups.cache_clear().

    Postings only add transactions, and the only part of the cached lookups they
    can change is the list of years. So the cache (whose rebuild scans the whole
    transactions table) is cleared only when a year shows up that isn't listed."""
    if get_static_lookups.cache_info().currsize == 0:
        return
    years: set[int] = set()
    for t in txns_or_years or []:
        y = t.get("academic_year") if isinstance(t, dict) else getattr(t, "academic_year", t)
        try:
            if y is not None:
                years.add(int(y))
        except (TypeError, ValueError):
            continue
    _, _, cached_years = get_static_lookups()
    if years - set(cached_years):
        get_static_lookups.cache_clear()
