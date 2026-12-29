"""Admin control: keep A/R's student identity in line with the shared student_master.

Runs audit_student_master_sync on the server, which already holds every database
connection, so nobody needs database tokens on their own computer. Reached by
A/R admins (System Admin page) and by Student Payments admins through that app's
server, which signs a short-lived bridge token for the same person.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

import pandas as pd
import notifications
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

import audit_student_master_sync as sync
import fawry_bridge
from api.auth import authorize_bridge_or_session
from auth_store import AuthUser, is_admin_role
from export_utils import dataframe_to_compressed_excel
from models import get_configured_workspaces
from security import sanitize_dataframe_for_excel

BRIDGE_SYNC_PURPOSE = "fawry-bridge-student-sync"
COLUMNS = ["workspace", "student_id", "kind", "field", "ar_value", "master_value", "action"]
KIND_LABELS = {
    "level_mismatch": "A/R level differs from the level in Student Payments",
    "fill_master": "Empty in Student Payments, A/R has a value",
    "stale_copy": "Old A/R copy of a Student Payments field",
    "missing_master": "In A/R but not in Student Payments",
    "bare_tag": "Program is only \"(PG)\" or \"(UG)\" (fix by hand)",
}
PREVIEW_ROWS = 300

router = APIRouter()


class ApplyRequest(BaseModel):
    workspace: Literal["pg", "ug", "all"] = "all"
    confirm: bool = False


def _admin_modules(user: AuthUser) -> list[str]:
    """The configured modules this person administers, from their own PG/UG roles
    (the same for a session and for a bridge token)."""
    roles = {"pg": user.pg_role, "ug": user.ug_role}
    if user.is_primary_admin:
        return list(get_configured_workspaces())
    return [ws for ws in get_configured_workspaces() if is_admin_role(roles.get(ws, "none"))]


def _require_admin(request: Request) -> AuthUser:
    user = authorize_bridge_or_session(request, BRIDGE_SYNC_PURPOSE)
    if not _admin_modules(user):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def _workspaces(workspace: str, user: AuthUser) -> list[str]:
    """The modules to read or change: "all" means every module this person administers;
    a module they do not administer is refused."""
    configured = get_configured_workspaces()
    mine = _admin_modules(user)
    if workspace == "all":
        if not mine:
            raise HTTPException(status_code=403, detail="Admin access required")
        return mine
    if workspace not in configured:
        raise HTTPException(status_code=400, detail=f"The {workspace.upper()} module is not configured.")
    if workspace not in mine:
        raise HTTPException(
            status_code=403,
            detail=f"You need admin access in the {workspace.upper()} module to sync its students.",
        )
    return [workspace]


def _collect(workspace: str, user: AuthUser) -> list[dict]:
    if not fawry_bridge.is_fawry_connected():
        raise HTTPException(status_code=503, detail="The Student Payments database is not reachable.")
    rows: list[dict] = []
    for ws in _workspaces(workspace, user):
        rows.extend(sync.build_audit(ws))
    return rows


def _summary(rows: list[dict]) -> list[dict]:
    out: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r["workspace"], r["kind"])
        item = out.setdefault(key, {"workspace": r["workspace"], "kind": r["kind"],
                                    "label": KIND_LABELS.get(r["kind"], r["kind"]),
                                    "rows": 0, "students": set()})
        item["rows"] += 1
        item["students"].add(r["student_id"])
    return [{**v, "students": len(v["students"])} for v in out.values()]


@router.get("/check")
def check(request: Request, workspace: Literal["pg", "ug", "all"] = "all"):
    """Dry run: what differs between A/R and Student Payments. Changes nothing."""
    user = _require_admin(request)
    rows = _collect(workspace, user)
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "workspace": workspace,
        "total_rows": len(rows),
        "total_students": len({(r["workspace"], r["student_id"]) for r in rows}),
        "summary": _summary(rows),
        "rows": rows[:PREVIEW_ROWS],
        "truncated": len(rows) > PREVIEW_ROWS,
    }


@router.get("/review.xlsx")
def review_file(request: Request, workspace: Literal["pg", "ug", "all"] = "all"):
    """Every difference, as a spreadsheet to review before applying."""
    user = _require_admin(request)
    df = sanitize_dataframe_for_excel(pd.DataFrame(_collect(workspace, user), columns=COLUMNS))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    return Response(
        content=dataframe_to_compressed_excel(df, sheet_name="Differences"),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=student_master_sync_{workspace}_{stamp}.xlsx",
            "Cache-Control": "no-store",
        },
    )


@router.post("/apply")
def apply(body: ApplyRequest, request: Request):
    """Make the safe changes. The differences are read again here, so only what is
    true right now is changed; "(PG)"/"(UG)"-only programs are never touched."""
    user = _require_admin(request)
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Confirm the changes first.")
    rows = _collect(body.workspace, user)
    actor = f"{user.email} (student data sync)"
    applied = {ws: sync.apply_changes(ws, rows, actor) for ws in _workspaces(body.workspace, user)}
    left = _collect(body.workspace, user)
    notifications.add_notification(
        category="sync", severity="info" if not left else "warning", audience="admin",
        title="Student data sync applied",
        body=(f"Run by {user.email}. " + ("Both apps now agree." if not left else f"{len(left)} difference(s) still need a manual fix.")),
        link_app="ar", link_path="/admin?tab=student-sync", actor=user.email,
    )
    return {
        "applied": applied,
        "remaining_rows": len(left),
        "remaining_summary": _summary(left),
    }
