"""
Schema-only migration script for Turso (libSQL) or local SQLite / PostgreSQL.

Creates all tables, indexes, ref_counter row (seq=0), default system_configs,
and optionally seeds default system_users (when SEED_ADMIN_PW & SEED_EDITOR_PW
are set and system_users is empty). Copies ZERO student or transaction data.

Usage:
    python init_turso_schema.py [--dry-run]
"""
import argparse
import json
import os
import sys

from dotenv import load_dotenv

load_dotenv()

from sqlalchemy import inspect, text
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import CreateIndex, CreateTable


def _has_sqlalchemy_libsql() -> bool:
    try:
        import sqlalchemy_libsql  # noqa: F401
        return True
    except Exception:
        return False


if (
    os.environ.get("TURSO_DATABASE_URL", "").strip()
    or os.environ.get("UG_TURSO_DATABASE_URL", "").strip()
    or os.environ.get("DB_URL", "").startswith("sqlite+libsql://")
) and not _has_sqlalchemy_libsql():
    os.environ["TURSO_HTTP_SCHEMA_ONLY"] = "1"

import models
from models import Base, RefCounter, SessionLocal, engine, init_db, seed_default_users


DEFAULT_SYSTEM_CONFIGS = {
    "VALID_TERMS": json.dumps(["Fall", "Spring", "Summer"]),
    "VALID_STATUSES": json.dumps([
        "Active", "Inactive", "Graduated", "Program Withdraw", "Semester Withdraw"
    ]),
    "VALID_COLLEGES": json.dumps(["ENG", "BBA", "IT_CS", "BIO_TECH", "MOT", "EEE", "EDU", "EXEC", "UNASSIGNED"]),
    "VALID_LEVELS": json.dumps(["UG", "PG"]),
    "VALID_ROLES": json.dumps(["admin", "accountant", "operator", "viewer"]),
    "DEFAULT_YEAR": "2026",
    "ACTIVE_ACADEMIC_YEAR": "2025/2026",
    "ACTIVE_TERM": "Spring",
    "USD_TO_EGP": "50.0",
}


def compile_sqlite_ddl() -> list[str]:
    """Compile all SQLAlchemy tables and indexes for SQLite/libSQL."""
    dialect = sqlite_dialect.dialect()
    statements: list[str] = []

    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table, if_not_exists=True).compile(dialect=dialect)).strip()
        statements.append(ddl)

    for table in Base.metadata.sorted_tables:
        for index in sorted(table.indexes, key=lambda idx: idx.name or ""):
            ddl = str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect)).strip()
            statements.append(ddl)

    return statements


def _turso_pipeline_url(turso_url: str) -> str:
    host = turso_url.strip()
    for prefix in ("libsql://", "https://", "http://", "sqlite+libsql://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    host = host.split("?")[0].rstrip("/")
    return f"https://{host}/v2/pipeline"


def _execute_turso_http(pipeline_url: str, auth_token: str, statements: list[dict]) -> list[dict]:
    """Execute a batch of statements via Turso's official /v2/pipeline HTTP API."""
    import requests

    reqs = [{"type": "execute", "stmt": stmt} for stmt in statements]
    reqs.append({"type": "close"})

    resp = requests.post(
        pipeline_url,
        headers={
            "Authorization": f"Bearer {auth_token}",
            "Content-Type": "application/json",
        },
        json={"requests": reqs},
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()

    results = payload.get("results", [])
    for idx, item in enumerate(results):
        if item.get("type") == "error":
            err = item.get("error", {})
            raise RuntimeError(f"Turso statement #{idx} failed: {err.get('message', err)}")
    return results


def migrate_via_turso_http(turso_url: str, auth_token: str) -> None:
    """Create schema & defaults directly over Turso HTTPS /v2/pipeline."""
    if not auth_token:
        raise RuntimeError("TURSO_AUTH_TOKEN is required when TURSO_DATABASE_URL is set.")

    pipeline_url = _turso_pipeline_url(turso_url)
    ddl_statements = compile_sqlite_ddl()

    stmts = [{"sql": sql} for sql in ddl_statements]
    stmts.append({"sql": "INSERT OR IGNORE INTO ref_counter (id, seq) VALUES (1, 0)"})
    for key, val in DEFAULT_SYSTEM_CONFIGS.items():
        stmts.append({
            "sql": "INSERT OR IGNORE INTO system_configs (key, value) VALUES (?, ?)",
            "args": [
                {"type": "text", "value": key},
                {"type": "text", "value": val},
            ],
        })

    _execute_turso_http(pipeline_url, auth_token, stmts)

    # Ensure additive columns exist on pre-existing Turso tables
    user_cols_res = _execute_turso_http(
        pipeline_url,
        auth_token,
        [{"sql": "PRAGMA table_info(system_users)"}],
    )
    user_col_names = {
        row[1]["value"]
        for row in user_cols_res[0]["response"]["result"].get("rows", [])
        if len(row) > 1 and row[1].get("value")
    }
    if user_col_names and "token_version" not in user_col_names:
        _execute_turso_http(
            pipeline_url,
            auth_token,
            [{"sql": "ALTER TABLE system_users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"}],
        )

    student_cols_res = _execute_turso_http(
        pipeline_url,
        auth_token,
        [{"sql": "PRAGMA table_info(students)"}],
    )
    student_col_names = {
        row[1]["value"]
        for row in student_cols_res[0]["response"]["result"].get("rows", [])
        if len(row) > 1 and row[1].get("value")
    }
    if student_col_names:
        alter_stmts = [
            {"sql": f"ALTER TABLE students ADD COLUMN {col_name} TEXT"}
            for col_name in ("level", "arabic_name", "personal_email", "guardian_name", "guardian_mobile")
            if col_name not in student_col_names
        ]
        if "use_custom_rate" not in student_col_names:
            alter_stmts.append({"sql": "ALTER TABLE students ADD COLUMN use_custom_rate BOOLEAN DEFAULT FALSE"})
        alter_stmts.append({"sql": "CREATE INDEX IF NOT EXISTS ix_student_level ON students (level)"})
        _execute_turso_http(pipeline_url, auth_token, alter_stmts)

    for tbl_name, new_cols in (
        ("transactions", [("remedial_hours_change", "FLOAT DEFAULT 0"), ("currency", "VARCHAR(3) NOT NULL DEFAULT 'EGP'")]),
        ("tuition_price_policies", [
            ("price_per_hr_usd", "FLOAT"),
            ("remedial_price_per_hr", "FLOAT"),
            ("remedial_price_per_hr_usd", "FLOAT"),
            ("cohort", "TEXT NOT NULL DEFAULT 'ALL'"),
        ]),
    ):
        cols_res = _execute_turso_http(
            pipeline_url,
            auth_token,
            [{"sql": f"PRAGMA table_info({tbl_name})"}],
        )
        col_names = {
            row[1]["value"]
            for row in cols_res[0]["response"]["result"].get("rows", [])
            if len(row) > 1 and row[1].get("value")
        }
        if col_names:
            alters = [
                {"sql": f"ALTER TABLE {tbl_name} ADD COLUMN {col} {ctype}"}
                for col, ctype in new_cols
                if col not in col_names
            ]
            if tbl_name == "tuition_price_policies":
                alters.append({"sql": "DROP INDEX IF EXISTS ux_tuition_policy_yr_col_lvl"})
                alters.append({"sql": "CREATE UNIQUE INDEX IF NOT EXISTS ux_tuition_policy_yr_col_lvl_coh ON tuition_price_policies (academic_year, college, level, cohort)"})
            if alters:
                _execute_turso_http(pipeline_url, auth_token, alters)

    # Optionally seed initial users only if system_users is empty
    admin_pw = os.getenv("SEED_ADMIN_PW", "").strip()
    editor_pw = os.getenv("SEED_EDITOR_PW", "").strip()
    if admin_pw and editor_pw:
        count_res = _execute_turso_http(
            pipeline_url,
            auth_token,
            [{"sql": "SELECT COUNT(*) FROM system_users"}],
        )
        user_count = int(count_res[0]["response"]["result"]["rows"][0][0]["value"])
        if user_count == 0:
            import bcrypt

            admin_hash = bcrypt.hashpw(admin_pw.encode(), bcrypt.gensalt()).decode()
            editor_hash = bcrypt.hashpw(editor_pw.encode(), bcrypt.gensalt()).decode()
            seed_stmts = [
                {
                    "sql": (
                        "INSERT INTO system_users (username, password_hash, role, is_active) "
                        "VALUES (?, ?, ?, 1)"
                    ),
                    "args": [
                        {"type": "text", "value": "fin_admin"},
                        {"type": "text", "value": admin_hash},
                        {"type": "text", "value": "Admin"},
                    ],
                },
                {
                    "sql": (
                        "INSERT INTO system_users (username, password_hash, role, is_active) "
                        "VALUES (?, ?, ?, 1)"
                    ),
                    "args": [
                        {"type": "text", "value": "abdo_finance"},
                        {"type": "text", "value": editor_hash},
                        {"type": "text", "value": "Editor"},
                    ],
                },
            ]
            _execute_turso_http(pipeline_url, auth_token, seed_stmts)
            print("Seeded default users: fin_admin (Admin), abdo_finance (Editor).")
    else:
        print("Skipped user seeding (set SEED_ADMIN_PW & SEED_EDITOR_PW to seed initial users).")

    # Verify created tables and row counts
    tbl_res = _execute_turso_http(
        pipeline_url,
        auth_token,
        [{
            "sql": (
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        }],
    )
    table_names = [row[0]["value"] for row in tbl_res[0]["response"]["result"]["rows"]]

    count_stmts = [{"sql": f'SELECT COUNT(*) FROM "{name}"'} for name in table_names]
    count_results = _execute_turso_http(pipeline_url, auth_token, count_stmts)

    print(f"\nTurso schema initialized at {pipeline_url} ({len(table_names)} tables):")
    for idx, name in enumerate(table_names):
        cnt = count_results[idx]["response"]["result"]["rows"][0][0]["value"]
        print(f"  - {name}: {cnt} rows")


def migrate_via_sqlalchemy(workspace: str = "pg") -> None:
    """Create schema & defaults via SQLAlchemy engine (local SQLite, Postgres, or libSQL)."""
    from config import get_dynamic_configs

    ws = models.normalize_workspace(workspace)
    factory = models.get_session_factory(ws)
    eng = models.get_engine(ws)
    if factory is None or eng is None:
        raise RuntimeError(f"Workspace '{ws}' database is not configured.")

    init_db(ws)
    with factory() as db:
        if db.get(RefCounter, 1) is None:
            db.add(RefCounter(id=1, seq=0))
            db.commit()

    with models.workspace_context(ws):
        get_dynamic_configs.cache_clear(ws)
        get_dynamic_configs()
    seed_default_users()

    inspector = inspect(eng)
    table_names = sorted(inspector.get_table_names())
    print(f"\n[{ws.upper()}] Database schema initialized ({len(table_names)} tables):")
    with factory() as db:
        for name in table_names:
            cnt = db.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar()
            print(f"  - {name}: {cnt} rows")


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize Finance A/R empty schema.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print compiled SQLite/libSQL DDL statements without modifying any database.",
    )
    parser.add_argument(
        "--workspace",
        choices=("pg", "ug"),
        default="pg",
        help="Target A/R workspace database ('pg' or 'ug'). Defaults to 'pg'.",
    )
    args = parser.parse_args()

    if args.dry_run:
        ddl_list = compile_sqlite_ddl()
        print("-- Dry Run: Compiled SQLite/libSQL Schema DDL --")
        for stmt in ddl_list:
            print(stmt + ";\n")
        print("INSERT OR IGNORE INTO ref_counter (id, seq) VALUES (1, 0);")
        for key, val in DEFAULT_SYSTEM_CONFIGS.items():
            print(f"INSERT OR IGNORE INTO system_configs (key, value) VALUES ('{key}', '{val}');")
        return 0

    ws = args.workspace
    if ws == "ug":
        turso_url = os.environ.get("UG_TURSO_DATABASE_URL", "").strip()
        turso_token = os.environ.get("UG_TURSO_AUTH_TOKEN", "").strip()
    else:
        turso_url = os.environ.get("PG_TURSO_DATABASE_URL", "").strip() or os.environ.get("TURSO_DATABASE_URL", "").strip()
        turso_token = os.environ.get("PG_TURSO_AUTH_TOKEN", "").strip() or os.environ.get("TURSO_AUTH_TOKEN", "").strip()

    if turso_url and not _has_sqlalchemy_libsql():
        migrate_via_turso_http(turso_url, turso_token)
    elif (models.UG_IS_TURSO if ws == "ug" else models.IS_TURSO) and not _has_sqlalchemy_libsql():
        migrate_via_turso_http(models.UG_DB_URL if ws == "ug" else models.DB_URL, turso_token)
    else:
        migrate_via_sqlalchemy(ws)

    return 0


if __name__ == "__main__":
    sys.exit(main())
