"""Idempotently applies Migration 10 (drop 8 redundant duplicate indexes to cut Turso
write amplification) over HTTPS `/v2/pipeline` so it works on any Python version.

Also records version 10 in `schema_version` so Cloud Run startup sees it as applied.

Usage:
    cd F:\\NU\\Nile_ERP\\Finance---A-R\\backend
    python apply_ar_perf_migrations.py [optional_path_to_env]
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from dotenv import load_dotenv

_env_path = (
    sys.argv[1]
    if len(sys.argv) > 1
    else (os.environ.get("ENV_FILE") or os.path.join(os.path.dirname(__file__), ".env"))
)
load_dotenv(_env_path)

REDUNDANT_INDEXES = (
    "ix_transactions_student_id",
    "ix_tx_student",
    "ix_tx_term_yr",
    "ix_ss_student",
    "ix_student_scholarships_student_id",
    "ix_stat_student",
    "ix_financial_status_history_student_id",
    "ix_sponsor_transactions_sponsor_id",
)

MIGRATION_VERSION = 10
MIGRATION_NAME = "drop redundant duplicate indexes to cut write amplification"


def _pipeline_url(libsql_url: str) -> str:
    base = libsql_url.strip()
    if base.startswith("libsql://"):
        base = "https://" + base[len("libsql://"):]
    return base.rstrip("/") + "/v2/pipeline"


def _exec(url: str, token: str, statements: list[tuple[str, list]]) -> list[dict]:
    reqs = []
    for sql, args in statements:
        stmt: dict = {"sql": sql}
        if args:
            stmt["args"] = [
                {"type": "integer", "value": str(a)} if isinstance(a, int)
                else {"type": "text", "value": str(a)}
                for a in args
            ]
        reqs.append({"type": "execute", "stmt": stmt})
    reqs.append({"type": "close"})

    req = urllib.request.Request(
        _pipeline_url(url),
        data=json.dumps({"requests": reqs}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    results = []
    for item in data.get("results", [])[:-1]:
        if item.get("type") == "error":
            raise RuntimeError(f"Turso error: {item.get('error')}")
        results.append(item.get("response", {}).get("result", {}))
    return results


def _index_names(url: str, token: str) -> list[str]:
    res = _exec(url, token, [
        ("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY name", [])
    ])[0]
    return [row[0]["value"] for row in res.get("rows", [])]


def apply_to_workspace(label: str, url: str, token: str) -> None:
    before = _index_names(url, token)
    stmts: list[tuple[str, list]] = [
        (f"DROP INDEX IF EXISTS {idx}", []) for idx in REDUNDANT_INDEXES
    ]
    stmts.append((
        "INSERT OR IGNORE INTO schema_version (version, name) VALUES (?, ?)",
        [MIGRATION_VERSION, MIGRATION_NAME],
    ))
    _exec(url, token, stmts)
    after = _index_names(url, token)
    dropped = sorted(set(before) - set(after))
    print(f"[{label}] indexes: {len(before)} -> {len(after)} | dropped ({len(dropped)}): {dropped}")


def main() -> None:
    targets = []
    pg_url = os.environ.get("PG_TURSO_DATABASE_URL") or os.environ.get("TURSO_DATABASE_URL")
    pg_tok = os.environ.get("PG_TURSO_AUTH_TOKEN") or os.environ.get("TURSO_AUTH_TOKEN")
    if pg_url and pg_tok:
        targets.append(("pg", pg_url, pg_tok))

    ug_url = os.environ.get("UG_TURSO_DATABASE_URL")
    ug_tok = os.environ.get("UG_TURSO_AUTH_TOKEN")
    if ug_url and ug_tok:
        targets.append(("ug", ug_url, ug_tok))

    if not targets:
        raise RuntimeError("No Turso URL/token configured in backend/.env")

    for label, url, tok in targets:
        apply_to_workspace(label, url, tok)


if __name__ == "__main__":
    main()
