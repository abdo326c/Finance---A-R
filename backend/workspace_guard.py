"""Cross-module (PG vs UG) student & tuition isolation helpers."""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from helpers import normalize_student_level, program_level_tag
from program_catalog import known_program_level
from models import (
    Student,
    get_configured_workspaces,
    get_current_workspace,
    get_engine,
    get_workspace_explicit,
    open_workspace_session,
)

_PG_PROGRAM_RE = re.compile(
    r"\b(?:MBA|EMBA|MSC|M\.SC|M\.ENG|MASTER|MASTERS|PHD|PH\.D|DOCTORATE|DIPLOMA|POSTGRAD|POSTGRADUATE|MOT|EXEC|EXECUTIVE)\b",
    re.IGNORECASE,
)
_UG_PROGRAM_RE = re.compile(
    r"\b(?:BSC|B\.SC|BACHELOR|BACHELORS|BBA|B\.ENG|UNDERGRAD|UNDERGRADUATE)\b",
    re.IGNORECASE,
)


def workspace_expected_level(ws: Optional[str] = None) -> str:
    curr = (ws or get_current_workspace()).strip().lower()
    return "UG" if curr == "ug" else "PG"


def other_workspace(ws: Optional[str] = None) -> str:
    curr = (ws or get_current_workspace()).strip().lower()
    return "pg" if curr == "ug" else "ug"


def workspace_label(ws: Optional[str] = None) -> str:
    curr = (ws or get_current_workspace()).strip().lower()
    return "UG (Undergraduate)" if curr == "ug" else "PG (Postgraduate)"


def is_strict_workspace_mode() -> bool:
    """Enforce strict PG/UG module isolation whenever X-AR-Workspace was explicitly sent,
    UG Turso DB is configured, or STRICT_WORKSPACE_ISOLATION=1."""
    if get_workspace_explicit():
        return True
    if os.environ.get("UG_TURSO_DATABASE_URL", "").strip():
        return True
    if os.environ.get("STRICT_WORKSPACE_ISOLATION", "").strip().lower() in ("1", "true", "yes"):
        return True
    return False


def infer_explicit_program_level(program: Optional[str]) -> Optional[str]:
    text = str(program or "").strip()
    if not text:
        return None
    known, tag = known_program_level(text), program_level_tag(text)
    if (known or tag) and (not known or not tag or known == tag):
        return known or tag
    is_pg = bool(_PG_PROGRAM_RE.search(text))
    is_ug = bool(_UG_PROGRAM_RE.search(text))
    if is_pg and not is_ug:
        return "PG"
    if is_ug and not is_pg:
        return "UG"
    return None


def master_program_level(fs) -> Optional[str]:
    """The level Student Payments records for a student: from the program, else the level field."""
    if fs is None:
        return None
    return infer_explicit_program_level(getattr(fs, "program", None)) or getattr(fs, "level", None)


def validate_registration_for_workspace(
    level: Optional[str],
    program: Optional[str],
    ws: Optional[str] = None,
) -> Optional[str]:
    curr = (ws or get_current_workspace()).strip().lower()
    expected = workspace_expected_level(curr)
    curr_lbl = workspace_label(curr)

    norm_lvl = normalize_student_level(level) if level and str(level).strip() else None
    if norm_lvl and norm_lvl != expected:
        target_lbl = workspace_label("ug" if norm_lvl == "UG" else "pg")
        return f"Level '{norm_lvl}' belongs to {target_lbl} — cannot register inside {curr_lbl}."

    prog_lvl = infer_explicit_program_level(program)
    if prog_lvl and prog_lvl != expected:
        target_lbl = workspace_label("ug" if prog_lvl == "UG" else "pg")
        return f"Program '{str(program).strip()}' belongs to {target_lbl} — cannot register inside {curr_lbl}."

    return None


def find_students_in_other_workspace(
    student_ids: Iterable[int],
    current_ws: Optional[str] = None,
    current_bind=None,
) -> dict[int, dict]:
    curr = (current_ws or get_current_workspace()).strip().lower()
    sib = other_workspace(curr)
    if sib not in get_configured_workspaces():
        return {}
    sib_eng = get_engine(sib)
    if sib_eng is None or sib_eng is current_bind:
        return {}

    ids = sorted({int(s) for s in student_ids if s is not None})
    if not ids:
        return {}

    found: dict[int, dict] = {}
    with open_workspace_session(sib) as sib_db:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            rows = (
                sib_db.query(Student.id, Student.name, Student.level, Student.college, Student.program)
                .filter(Student.id.in_(chunk))
                .all()
            )
            for r in rows:
                found[int(r[0])] = {
                    "id": int(r[0]),
                    "name": r[1] or "",
                    "level": normalize_student_level(r[2]) if r[2] else workspace_expected_level(sib),
                    "college": r[3] or "",
                    "program": r[4] or "",
                    "workspace": sib,
                }
    return found


def check_students_for_workspace(
    db: Session,
    student_ids: Iterable[int],
    fawry_dir: dict,
    *,
    current_ws: Optional[str] = None,
) -> list[dict]:
    """Validate that every student ID in `student_ids` belongs to the active module."""
    curr = (current_ws or get_current_workspace()).strip().lower()
    expected = workspace_expected_level(curr)
    other_ws = other_workspace(curr)
    curr_code = expected
    other_code = workspace_expected_level(other_ws)

    ids = sorted({int(s) for s in student_ids if s is not None})
    if not ids:
        return []

    local_by_id: dict[int, tuple[Optional[str], Optional[str], Optional[str]]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in db.query(Student.id, Student.name, Student.level, Student.program).filter(Student.id.in_(chunk)).all():
            local_by_id[int(r[0])] = (r[1], r[2], r[3])

    missing_ids = [sid for sid in ids if sid not in local_by_id]
    current_bind = None
    try:
        current_bind = db.get_bind()
    except Exception:
        pass
    in_other = find_students_in_other_workspace(missing_ids, current_ws=curr, current_bind=current_bind)

    violations: list[dict] = []
    for sid in ids:
        fs = fawry_dir.get(sid)
        fs_name = getattr(fs, "full_name", None) or ""
        fs_prog = getattr(fs, "program", None) or ""

        if sid in local_by_id:
            loc_name, loc_level_raw, loc_prog = local_by_id[sid]
            loc_level = normalize_student_level(loc_level_raw) if loc_level_raw else None
            if loc_level and loc_level != expected:
                violations.append({
                    "student_id": sid,
                    "name": loc_name or fs_name or f"Student {sid}",
                    "other_workspace": other_ws,
                    "reason": f"Student {sid} has level '{loc_level}', which does not match {curr_code} module.",
                })
            else:
                prog_lvl = infer_explicit_program_level(loc_prog) or master_program_level(fs)
                if prog_lvl and prog_lvl != expected:
                    violations.append({
                        "student_id": sid,
                        "name": loc_name or fs_name or f"Student {sid}",
                        "other_workspace": other_ws,
                        "reason": f"Student {sid} has program '{loc_prog or fs_prog}' ({prog_lvl}), not {curr_code}.",
                    })
            continue

        if sid in in_other:
            sib_info = in_other[sid]
            sib_name = fs_name or sib_info.get("name") or f"Student {sid}"
            violations.append({
                "student_id": sid,
                "name": sib_name,
                "other_workspace": other_ws,
                "reason": (
                    f"Student {sid} ({sib_name}) belongs to {other_code}, not {curr_code}. "
                    f"Switch to the {other_code} module."
                ),
            })
            continue

        prog_lvl = master_program_level(fs)
        if prog_lvl and prog_lvl != expected:
            violations.append({
                "student_id": sid,
                "name": fs_name or f"Student {sid}",
                "other_workspace": other_ws,
                "reason": (
                    f"Student {sid} ({fs_name or 'Master'}) program '{fs_prog}' belongs to "
                    f"{other_code}, not {curr_code}."
                ),
            })
        else:
            violations.append({
                "student_id": sid,
                "name": fs_name or f"Student {sid}",
                "other_workspace": None,
                "reason": (
                    f"Student {sid} is not registered in the {curr_code} module. "
                    f"Register the student in {curr_code} first before posting."
                ),
            })

    return violations


def build_rejection_payload(message: str, rejected_rows: list[dict], ws: Optional[str] = None) -> dict:
    curr = (ws or get_current_workspace()).strip().lower()
    formatted = [
        {
            "ID": row.get("ID") if "ID" in row else row.get("student_id"),
            "Name": row.get("Name") if "Name" in row else row.get("name") or "",
            "Error Reason": row.get("Error Reason") if "Error Reason" in row else row.get("reason") or "",
            **({"Other Module": str(row["other_workspace"]).upper()} if row.get("other_workspace") else {}),
        }
        for row in rejected_rows
    ]
    return {
        "message": message,
        "workspace": curr,
        "rejected_count": len(formatted),
        "rejected_rows": formatted,
    }


def assert_students_in_workspace(db: Session, student_ids: Iterable[int]) -> None:
    """Refuse a write that would touch students of the other module (PG/UG). The shared
    student record belongs to both apps, but each module may only edit its own students.
    Only enforced in strict workspace mode, like every other module check."""
    if not is_strict_workspace_mode():
        return
    ids = sorted({int(s) for s in student_ids if s is not None})
    if not ids:
        return
    from fastapi import HTTPException
    import fawry_bridge

    # Students already in this module's database are its own (even with an odd level,
    # which is fixed right here), and students in no module yet may be added; only
    # students that belong to the other module are refused.
    local_ids: set[int] = set()
    for i in range(0, len(ids), 500):
        local_ids.update(int(r[0]) for r in db.query(Student.id).filter(Student.id.in_(ids[i : i + 500])).all())
    outside = [sid for sid in ids if sid not in local_ids]
    if not outside:
        return
    fawry_map = fawry_bridge.get_students_by_ids(outside)
    violations = [v for v in check_students_for_workspace(db, outside, fawry_map) if v.get('other_workspace')]
    if violations:
        first = violations[0]
        more = f" (and {len(violations) - 1} more)" if len(violations) > 1 else ""
        raise HTTPException(status_code=403, detail=f"{first['reason']}{more}")
