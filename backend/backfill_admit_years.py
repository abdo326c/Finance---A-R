"""
Backfill `students.admit_year` from each student's NU Student ID (skipping leading zeros).

Usage:
    python backend/backfill_admit_years.py --dry-run
    python backend/backfill_admit_years.py
    python backend/backfill_admit_years.py --overwrite
"""
import argparse
from collections import Counter
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

load_dotenv(BACKEND_DIR / ".env")

from init_turso_schema import _execute_turso_http, _has_sqlalchemy_libsql, _turso_pipeline_url  # noqa: E402
from helpers import infer_admit_year_from_student_id  # noqa: E402


def _parse_int(val) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "null"):
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def backfill_turso_http(turso_url: str, auth_token: str, dry_run: bool, overwrite: bool) -> None:
    pipeline_url = _turso_pipeline_url(turso_url)
    res = _execute_turso_http(
        pipeline_url,
        auth_token,
        [{"sql": "SELECT id, admit_year FROM students ORDER BY id"}],
    )
    rows = res[0]["response"]["result"].get("rows", [])
    updates: list[tuple[int, int]] = []
    cohort_counts: Counter[int] = Counter()
    already_set = 0
    unrecognized: list[int] = []

    for row in rows:
        sid = _parse_int(row[0].get("value"))
        cur_admit = _parse_int(row[1].get("value")) if len(row) > 1 else None
        if sid is None:
            continue
        inferred = infer_admit_year_from_student_id(sid)
        if inferred is None:
            unrecognized.append(sid)
            continue

        needs_update = (cur_admit is None or cur_admit <= 0) if not overwrite else (cur_admit != inferred)
        if needs_update:
            updates.append((sid, inferred))
            cohort_counts[inferred] += 1
        else:
            already_set += 1

    print(
        f"Turso HTTP students scan: total={len(rows)}, to_update={len(updates)}, "
        f"unchanged={already_set}, unrecognized_id={len(unrecognized)}"
    )
    if cohort_counts:
        print("Cohort breakdown for updates:", dict(sorted(cohort_counts.items())))
    if unrecognized:
        print("Sample unrecognized IDs (skipped):", unrecognized[:10])

    if dry_run or not updates:
        return

    for idx in range(0, len(updates), 200):
        batch = updates[idx:idx + 200]
        stmts = [
            {
                "sql": "UPDATE students SET admit_year = ? WHERE id = ?",
                "args": [
                    {"type": "integer", "value": str(inferred)},
                    {"type": "integer", "value": str(sid)},
                ],
            }
            for sid, inferred in batch
        ]
        _execute_turso_http(pipeline_url, auth_token, stmts)
    print(f"Applied {len(updates)} admit_year update(s) in Turso.")


def backfill_sqlalchemy(dry_run: bool, overwrite: bool) -> None:
    from models import SessionLocal, Student

    updates: list[tuple[int, int]] = []
    cohort_counts: Counter[int] = Counter()
    already_set = 0
    unrecognized: list[int] = []

    with SessionLocal() as db:
        rows = db.query(Student.id, Student.admit_year).order_by(Student.id.asc()).all()
        for sid, cur_admit in rows:
            inferred = infer_admit_year_from_student_id(sid)
            if inferred is None:
                unrecognized.append(sid)
                continue
            needs_update = (cur_admit is None or int(cur_admit) <= 0) if not overwrite else (int(cur_admit) != inferred)
            if needs_update:
                updates.append((sid, inferred))
                cohort_counts[inferred] += 1
            else:
                already_set += 1

        print(
            f"SQLAlchemy students scan: total={len(rows)}, to_update={len(updates)}, "
            f"unchanged={already_set}, unrecognized_id={len(unrecognized)}"
        )
        if cohort_counts:
            print("Cohort breakdown for updates:", dict(sorted(cohort_counts.items())))
        if unrecognized:
            print("Sample unrecognized IDs (skipped):", unrecognized[:10])

        if dry_run or not updates:
            return

        for sid, inferred in updates:
            db.query(Student).filter(Student.id == sid).update({"admit_year": inferred})
        db.commit()
        print(f"Applied {len(updates)} admit_year update(s).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill students.admit_year from Student ID prefix.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying the database.")
    parser.add_argument("--overwrite", action="store_true", help="Also overwrite non-null admit_year values when they differ.")
    args = parser.parse_args()

    turso_url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    turso_token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()

    if turso_url and auth_token_ok(turso_token) and not _has_sqlalchemy_libsql():
        backfill_turso_http(turso_url, turso_token, dry_run=args.dry_run, overwrite=args.overwrite)
    else:
        backfill_sqlalchemy(dry_run=args.dry_run, overwrite=args.overwrite)
    return 0


def auth_token_ok(tok: str) -> bool:
    return bool(tok)


if __name__ == "__main__":
    sys.exit(main())
