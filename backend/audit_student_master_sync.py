"""Compare A/R's copies of student identity with the shared student_master.

Student Payments' student_master is the single source of a student's identity
(name, Arabic name, IDs, emails, phones, guardian, college, program and the
level, which its program decides). A/R keeps only its own billing details. Older
A/R rows still hold their own copies, which can disagree with the master.

Dry run (default): reads both databases, writes a review workbook, prints counts.
Nothing is changed.

    python audit_student_master_sync.py [--workspace pg|ug|all] [--out file.xlsx]

--apply makes these changes, and only these:
  * level_mismatch   - A/R's stored level is set to the master's level.
  * fill_master      - a field empty in the master is filled from A/R's copy.
  * missing_master   - a student with no master row gets one from A/R's copy.
  * stale_copy       - A/R's own copies of identity fields are cleared (the
                       master already has a value, and A/R shows the master's).
Rows marked bare_tag (a program that is only "(PG)" or "(UG)", left by an old
Student Payments bug) are listed for review and never changed automatically.
"""
from __future__ import annotations

import argparse
import os
import sys

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import pandas as pd  # noqa: E402

import fawry_bridge  # noqa: E402
from helpers import infer_student_level, normalize_student_level  # noqa: E402
from models import Student, get_configured_workspaces, init_db, open_workspace_session, write_audit  # noqa: E402

# A/R column -> student_master column (FawryStudent attribute)
FIELDS = (
    ("name", "full_name"), ("arabic_name", "arabic_name"), ("national_id", "national_id"),
    ("email", "email"), ("personal_email", "personal_email"), ("mobile", "mobile"),
    ("guardian_name", "guardian_name"), ("guardian_mobile", "guardian_mobile"),
    ("college", "college"), ("program", "program"),
)
_BARE_TAGS = {"(PG)", "(UG)", "[PG]", "[UG]"}


def _txt(value) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def build_audit(workspace: str) -> list[dict]:
    rows: list[dict] = []
    with open_workspace_session(workspace) as db:
        students = db.query(Student).all()
    ids = [s.id for s in students]
    master = fawry_bridge.get_students_by_ids(ids, fresh=True) if ids else {}

    for st in students:
        fs = master.get(st.id)
        base = {"workspace": workspace, "student_id": st.id}
        if fs is None:
            copies = {ar: _txt(getattr(st, ar, None)) for ar, _ in FIELDS}
            rows.append({**base, "kind": "missing_master", "field": "", "ar_value": "",
                         "master_value": "", "action": "create master row from A/R copy"
                         if copies.get("name") else "none (A/R has no name either)"})
            continue

        program = _txt(fs.program)
        bare = bool(program) and program.upper() in _BARE_TAGS
        if bare:
            rows.append({**base, "kind": "bare_tag", "field": "program", "ar_value": st.level or "",
                         "master_value": program, "action": "review: set a real program in Student Payments"})
        # The master's own level: from its program, else its level field. None = it does not say.
        tag = infer_student_level(fs.level, program=None if bare else program)
        local_level = normalize_student_level(st.level)
        if tag and local_level != tag:
            rows.append({**base, "kind": "level_mismatch", "field": "level", "ar_value": local_level or "",
                         "master_value": tag, "action": f"set A/R level to {tag}"})

        for ar_col, m_col in FIELDS:
            local_val = _txt(getattr(st, ar_col, None))
            if local_val is None:
                continue
            master_val = _txt(getattr(fs, m_col, None))
            if master_val is None:
                rows.append({**base, "kind": "fill_master", "field": m_col, "ar_value": local_val,
                             "master_value": "", "action": "fill master from A/R copy"})
            else:
                rows.append({**base, "kind": "stale_copy", "field": ar_col, "ar_value": local_val,
                             "master_value": master_val,
                             "action": "clear A/R copy" + ("" if local_val == master_val else " (differs; master wins)")})
    return rows


def apply_changes(workspace: str, rows: list[dict], actor: str) -> dict[str, int]:
    done = {"level_mismatch": 0, "fill_master": 0, "missing_master": 0, "stale_copy": 0}
    mine = [r for r in rows if r["workspace"] == workspace]
    fills: dict[int, dict[str, str]] = {}
    for r in mine:
        if r["kind"] == "fill_master":
            fills.setdefault(r["student_id"], {})[r["field"]] = r["ar_value"]
    unfilled: set[int] = set()
    for sid, changes in fills.items():
        if fawry_bridge.update_student_master_fields(sid, changes):
            done["fill_master"] += len(changes)
        else:
            unfilled.add(sid)  # keep A/R's copy: it is still the only one

    with open_workspace_session(workspace) as db:
        for r in mine:
            st = db.get(Student, r["student_id"])
            if st is None:
                continue
            if r["kind"] == "level_mismatch":
                st.level = r["master_value"]
                done["level_mismatch"] += 1
            elif r["kind"] == "missing_master" and _txt(st.name):
                fawry_bridge.upsert_student_master(
                    student_id=st.id, full_name=st.name, college=st.college, program=st.program,
                    email=st.email, mobile=st.mobile, national_id=st.national_id,
                    arabic_name=st.arabic_name, personal_email=st.personal_email,
                    guardian_name=st.guardian_name, guardian_mobile=st.guardian_mobile,
                    only_if_missing=True,
                )
                done["missing_master"] += 1
                # The master row now holds them, so A/R's copies are no longer needed.
                for ar_col, _ in FIELDS:
                    if getattr(st, ar_col, None) is not None:
                        setattr(st, ar_col, None)
                        done["stale_copy"] += 1
        # Clear copies only after any fill/create above has read them.
        for r in mine:
            if r["kind"] == "fill_master" and r["student_id"] in unfilled:
                continue
            if r["kind"] in ("stale_copy", "fill_master"):
                st = db.get(Student, r["student_id"])
                ar_col = r["field"] if r["kind"] == "stale_copy" else dict((m, a) for a, m in FIELDS)[r["field"]]
                if st is not None and getattr(st, ar_col, None) is not None:
                    setattr(st, ar_col, None)
                    done["stale_copy"] += 1
        write_audit(db, actor, "STUDENT_MASTER_SYNC", workspace,
                    ", ".join(f"{k}={v}" for k, v in done.items()))
        db.commit()
    fawry_bridge.invalidate_student_cache()
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workspace", default="all", choices=["pg", "ug", "all"])
    ap.add_argument("--out", default="student_master_sync_review.xlsx")
    ap.add_argument("--apply", action="store_true", help="make the listed changes (see the module docstring)")
    ap.add_argument("--actor", default="student_master_sync_script")
    args = ap.parse_args()

    init_db()
    if not fawry_bridge.is_fawry_connected():
        print("Student Payments database (AUTH_TURSO_*) is not reachable; nothing to compare.")
        return 1
    workspaces = get_configured_workspaces() if args.workspace == "all" else [args.workspace]

    all_rows: list[dict] = []
    for ws in workspaces:
        all_rows.extend(build_audit(ws))

    df = pd.DataFrame(all_rows, columns=["workspace", "student_id", "kind", "field", "ar_value", "master_value", "action"])
    df.to_excel(args.out, index=False)
    print(f"Review file: {os.path.abspath(args.out)}")
    if df.empty:
        print("A/R and the student master agree. Nothing to do.")
        return 0
    summary = df.groupby(["workspace", "kind"]).agg(rows=("student_id", "size"), students=("student_id", "nunique"))
    print(summary.to_string())

    if args.apply:
        for ws in workspaces:
            print(f"Applied in {ws}: {apply_changes(ws, all_rows, args.actor)}")
    else:
        print("Dry run: nothing was changed. Re-run with --apply to make the listed changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
