"""Numbered schema migrations for the A/R database.

Each step runs once and is recorded in the ``schema_version`` table, so the
database says which changes it has had and when. Startup applies the steps that
are not recorded yet, in order, each in its own transaction together with its
version row.

Steps must stay safe to run twice (check before you ALTER): a database made
before this table existed already has the early columns, two Cloud Run
instances starting together can both try the same pending step, and SQLite
drivers commit DDL at once, so a step that fails halfway is not rolled back. When a step
fails because another instance applied it first, its version row is already
there and the failure is ignored.

To change the schema, append a new ``Migration`` to ``MIGRATIONS`` with the next
version number. Never renumber, reorder or edit a step that has shipped.
New tables and declared indexes need no step: ``create_all`` and
``_ensure_declared_indexes`` in models.py add them.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger(__name__)

VERSION_TABLE = "schema_version"


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[Connection], None]


def _columns(conn: Connection, table: str) -> set[str] | None:
    """Column names of ``table``, or None when the table does not exist."""
    insp = inspect(conn)
    if table not in insp.get_table_names():
        return None
    return {c["name"] for c in insp.get_columns(table)}


def _add_columns(conn: Connection, table: str, columns: list[tuple[str, str]]) -> None:
    existing = _columns(conn, table)
    if existing is None:
        return  # create_all builds the table with every column
    for name, ddl in columns:
        if name not in existing:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _is_postgres(conn: Connection) -> bool:
    return conn.dialect.name == "postgresql"


# ── Steps ─────────────────────────────────────

def _m1_system_users(conn: Connection) -> None:
    ts = "TIMESTAMP WITH TIME ZONE" if _is_postgres(conn) else "DATETIME"
    _add_columns(conn, "system_users", [
        ("password_changed_at", f"{ts} DEFAULT CURRENT_TIMESTAMP"),
        ("is_active", "BOOLEAN DEFAULT TRUE"),
        ("token_version", "INTEGER NOT NULL DEFAULT 0"),
    ])


def _m2_students(conn: Connection) -> None:
    _add_columns(conn, "students", [
        *((c, "VARCHAR NULL") for c in ("level", "arabic_name", "personal_email", "guardian_name", "guardian_mobile")),
        ("use_custom_rate", "BOOLEAN DEFAULT FALSE"),
    ])


def _m3_scholarship_note(conn: Connection) -> None:
    _add_columns(conn, "student_scholarships", [("internal_note", "VARCHAR(1000) NULL")])


def _m4_transactions(conn: Connection) -> None:
    _add_columns(conn, "transactions", [
        ("pc_charge_credit_number", "VARCHAR NULL"),
        ("pc_receipt_number", "VARCHAR NULL"),
        ("remedial_hours_change", "FLOAT DEFAULT 0"),
        ("currency", "VARCHAR(3) NOT NULL DEFAULT 'EGP'"),
    ])


def _m5_tuition_policy_cohort(conn: Connection) -> None:
    if _columns(conn, "tuition_price_policies") is None:
        return
    _add_columns(conn, "tuition_price_policies", [
        ("price_per_hr_usd", "FLOAT NULL"),
        ("remedial_price_per_hr", "FLOAT NULL"),
        ("remedial_price_per_hr_usd", "FLOAT NULL"),
        ("cohort", "VARCHAR NOT NULL DEFAULT 'ALL'"),
    ])
    conn.execute(text("DROP INDEX IF EXISTS ux_tuition_policy_yr_col_lvl"))
    conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_tuition_policy_yr_col_lvl_coh "
        "ON tuition_price_policies (academic_year, college, level, cohort)"
    ))


def _m6_add_eee_college(conn: Connection) -> None:
    if _columns(conn, "system_configs") is None:
        return
    row = conn.execute(text("SELECT value FROM system_configs WHERE key = 'VALID_COLLEGES'")).fetchone()
    if not row or not row[0]:
        return
    try:
        colleges = json.loads(row[0])
    except ValueError:
        return
    if not isinstance(colleges, list) or "ENG" not in colleges or "EEE" in colleges:
        return
    if "MOT" in colleges:
        colleges.insert(colleges.index("MOT") + 1, "EEE")
    elif "UNASSIGNED" in colleges:
        colleges.insert(colleges.index("UNASSIGNED"), "EEE")
    else:
        colleges.append("EEE")
    conn.execute(
        text("UPDATE system_configs SET value = :val WHERE key = 'VALID_COLLEGES'"),
        {"val": json.dumps(colleges)},
    )


def _m7_postgres_trigram(conn: Connection) -> None:
    if not _is_postgres(conn):
        return
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_student_name_trgm ON students USING gin (name gin_trgm_ops)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_student_email_trgm ON students USING gin (email gin_trgm_ops)"))


def _m8_payment_link_allocations(conn: Connection) -> None:
    _add_columns(conn, "payment_links", [("allocations_json", "TEXT")])


def _m9_policy_document_r2(conn: Connection) -> None:
    _add_columns(conn, "policy_documents", [
        ("storage_key", "VARCHAR(512) NULL"),
        ("content_type", "VARCHAR(120) NULL"),
        ("size_bytes", "INTEGER NULL"),
    ])


def _m10_drop_redundant_indexes(conn: Connection) -> None:
    # Each index below is an exact leading prefix of a kept composite index, so dropping
    # them cuts write amplification on every insert/update/delete without slowing queries.
    for idx_name in (
        "ix_transactions_student_id",
        "ix_tx_student",
        "ix_tx_term_yr",
        "ix_ss_student",
        "ix_student_scholarships_student_id",
        "ix_stat_student",
        "ix_financial_status_history_student_id",
        "ix_sponsor_transactions_sponsor_id",
    ):
        conn.execute(text(f"DROP INDEX IF EXISTS {idx_name}"))


MIGRATIONS: list[Migration] = [
    Migration(1, "system_users: password_changed_at, is_active, token_version", _m1_system_users),
    Migration(2, "students: level, Arabic name, contact columns, use_custom_rate", _m2_students),
    Migration(3, "student_scholarships: internal_note", _m3_scholarship_note),
    Migration(4, "transactions: PowerCampus numbers, remedial hours, currency", _m4_transactions),
    Migration(5, "tuition_price_policies: USD and remedial prices, cohort", _m5_tuition_policy_cohort),
    Migration(6, "VALID_COLLEGES: add EEE", _m6_add_eee_college),
    Migration(7, "PostgreSQL: trigram search indexes", _m7_postgres_trigram),
    Migration(8, "payment_links: allocations_json for multi-semester split allocation", _m8_payment_link_allocations),
    Migration(9, "policy_documents: storage_key, content_type, size_bytes for R2", _m9_policy_document_r2),
    Migration(10, "drop redundant duplicate indexes to cut write amplification", _m10_drop_redundant_indexes),
]


# ── Runner ────────────────────────────────────

def _ensure_version_table(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            f"CREATE TABLE IF NOT EXISTS {VERSION_TABLE} ("
            "version INTEGER PRIMARY KEY, "
            "name VARCHAR(200) NOT NULL, "
            "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        ))


def applied_versions(engine: Engine) -> set[int]:
    with engine.connect() as conn:
        return {int(r[0]) for r in conn.execute(text(f"SELECT version FROM {VERSION_TABLE}"))}


def apply_migrations(engine: Engine, migrations: list[Migration] | None = None) -> list[int]:
    """Apply pending steps in order; return the versions this call applied.

    Stops at the first step that fails (and that no other instance applied), so a
    later step never runs on a schema missing an earlier one. Never raises: the
    app still starts, and the error is logged for the operator.
    """
    steps = sorted(migrations if migrations is not None else MIGRATIONS, key=lambda m: m.version)
    versions = [m.version for m in steps]
    if len(set(versions)) != len(versions):
        raise ValueError("Duplicate schema migration version")

    try:
        _ensure_version_table(engine)
        done = applied_versions(engine)
    except Exception:
        logger.exception("Schema migrations skipped: could not read %s", VERSION_TABLE)
        return []

    applied: list[int] = []
    for step in steps:
        if step.version in done:
            continue
        try:
            with engine.begin() as conn:
                step.apply(conn)
                conn.execute(
                    text(f"INSERT INTO {VERSION_TABLE} (version, name) VALUES (:v, :n)"),
                    {"v": step.version, "n": step.name},
                )
        except Exception:
            try:
                done = applied_versions(engine)
            except Exception:
                done = set()
            if step.version in done:
                logger.info("Schema migration %s was applied by another instance", step.version)
                continue
            logger.exception("Schema migration %s (%s) failed; later steps not applied", step.version, step.name)
            break
        applied.append(step.version)
        logger.info("Applied schema migration %s: %s", step.version, step.name)
    return applied
