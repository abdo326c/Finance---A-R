"""What Student Payments (the Fawry app) shows about A/R without opening A/R.

Both endpoints take the signed-in A/R session, or a short-lived bridge token
from the Fawry app (X-Fawry-Bridge-Token, purpose BRIDGE_STATUS_PURPOSE).
They only cover the A/R modules (PG / UG) the user has a role in.

  POST /posting-status  For up to MAX_REFS Fawry and BM references: is each
                        one posted in A/R, in which module, and how.
  GET  /summary         Per module: payments waiting to be posted (the same
                        counts as A/R's "Unposted" pill) and the last
                        automatic daily check.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import fawry_bridge
from api.auth import authorize_bridge_or_session
from auth_store import AuthUser, role_level
from models import (
    PaymentLink,
    SystemConfig,
    Transaction,
    get_configured_workspaces,
    open_workspace_session,
    workspace_context,
)

logger = logging.getLogger(__name__)
router = APIRouter()

BRIDGE_STATUS_PURPOSE = "fawry-bridge-status"
MAX_REFS = 200
_CHUNK = 500

# Keep in step with api.fawry_sync / api.reconciliation.
_COPIED_PREFIX = "FAWRY:"
_MIGRATED_PREFIX = "PGMIG:"
_LAST_SCHEDULED_KEY = "fawry_daily_check.last_scheduled"


class PostingStatusRequest(BaseModel):
    fawry_refs: list[str] = Field(default_factory=list)
    bm_refs: list[str] = Field(default_factory=list)


def _user_workspaces(user: AuthUser) -> list[str]:
    out = []
    for ws in get_configured_workspaces():
        ws_role = user.pg_role if ws == "pg" else user.ug_role
        if role_level(ws_role) > 0:
            out.append(ws)
    return out


def _clean_refs(raw: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for r in raw or []:
        ref = str(r or "").strip()
        if ref and len(ref) <= 64:
            seen.setdefault(ref, None)
    return list(seen)


def _chunks(items: list[str]):
    for i in range(0, len(items), _CHUNK):
        yield items[i:i + _CHUNK]


def _status_in_workspace(sess, fawry_refs: list[str], bm_refs: list[str]) -> tuple[dict, dict]:
    """Posted Fawry and BM refs in one A/R module: ref -> {kind, student_id}."""
    fawry: dict[str, dict[str, Any]] = {}
    bm: dict[str, dict[str, Any]] = {}

    for chunk in _chunks(fawry_refs):
        for ref, sid in sess.query(PaymentLink.fawry_ref, PaymentLink.student_id).filter(PaymentLink.fawry_ref.in_(chunk)):
            fawry.setdefault(ref, {"kind": "linked", "student_id": sid})
        tagged = {f"{_COPIED_PREFIX}{r}": ("copied", r) for r in chunk}
        tagged.update({f"{_MIGRATED_PREFIX}{r}": ("migrated", r) for r in chunk})
        for pc_ref, sid in (
            sess.query(Transaction.pc_receipt_number, Transaction.student_id)
            .filter(Transaction.pc_receipt_number.in_(list(tagged)))
        ):
            kind, ref = tagged[pc_ref]
            fawry.setdefault(ref, {"kind": kind, "student_id": sid})

    if bm_refs:
        link_to_ref = {fawry_bridge.bm_link_ref(r): r for r in bm_refs}
        for chunk in _chunks(list(link_to_ref)):
            for link_ref, sid in sess.query(PaymentLink.fawry_ref, PaymentLink.student_id).filter(PaymentLink.fawry_ref.in_(chunk)):
                bm.setdefault(link_to_ref[link_ref], {"kind": "linked", "student_id": sid})
        for chunk in _chunks(bm_refs):
            tagged = {f"{_MIGRATED_PREFIX}{r}": r for r in chunk}
            for pc_ref, sid in (
                sess.query(Transaction.pc_receipt_number, Transaction.student_id)
                .filter(Transaction.pc_receipt_number.in_(list(tagged)))
            ):
                bm.setdefault(tagged[pc_ref], {"kind": "migrated", "student_id": sid})
    return fawry, bm


@router.post("/posting-status")
def posting_status(req: PostingStatusRequest, request: Request):
    """For each reference: {"posted": bool, "workspace", "kind", "statement_path"}.

    kind is "linked" (posted through Live Sync), "copied" (an older copied
    receipt) or "migrated" (history brought over from the old system).
    A reference missing from every module is {"posted": false}. Payments dated
    before the migration cut-over that the old system counted under a bank
    reference are not detected here; Live Sync still blocks them."""
    user = authorize_bridge_or_session(request, BRIDGE_STATUS_PURPOSE)
    fawry_refs = _clean_refs(req.fawry_refs)
    bm_refs = _clean_refs(req.bm_refs)
    if len(fawry_refs) + len(bm_refs) > MAX_REFS:
        raise HTTPException(status_code=413, detail=f"Ask for at most {MAX_REFS} references at a time.")

    workspaces = _user_workspaces(user)
    if not workspaces:
        raise HTTPException(status_code=403, detail="Your account does not have access to PG or UG A/R modules.")

    found_fawry: dict[str, dict[str, Any]] = {}
    found_bm: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for ws in workspaces:
        try:
            with workspace_context(ws, explicit=True):
                with open_workspace_session(ws) as sess:
                    f_hits, b_hits = _status_in_workspace(sess, fawry_refs, bm_refs)
        except Exception:
            logger.warning("Posting status skipped for %s", ws, exc_info=True)
            errors.append(ws)
            continue
        for target, hits in ((found_fawry, f_hits), (found_bm, b_hits)):
            for ref, info in hits.items():
                target.setdefault(ref, {"workspace": ws, **info})

    def _shape(refs: list[str], found: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out = {}
        for ref in refs:
            hit = found.get(ref)
            if not hit:
                out[ref] = {"posted": False}
                continue
            sid = hit.get("student_id")
            out[ref] = {
                "posted": True,
                "workspace": hit["workspace"],
                "kind": hit["kind"],
                "statement_path": f"/statement?sid={sid}&workspace={hit['workspace']}" if sid else None,
            }
        return out

    return {
        "workspaces": workspaces,
        # A module that could not be read makes "not posted" uncertain for it.
        "workspace_errors": errors,
        "fawry": _shape(fawry_refs, found_fawry),
        "bm": _shape(bm_refs, found_bm),
    }


def _last_scheduled(sess) -> Optional[dict]:
    row = sess.query(SystemConfig).filter(SystemConfig.key == _LAST_SCHEDULED_KEY).first()
    if not row or not row.value:
        return None
    try:
        return json.loads(row.value)
    except (TypeError, ValueError):
        return None


@router.get("/summary")
def payments_summary(request: Request):
    """Per A/R module: payments waiting to be posted, and the last automatic daily check."""
    from api.fawry_sync import _compute_inbox_summary

    user = authorize_bridge_or_session(request, BRIDGE_STATUS_PURPOSE)
    workspaces = _user_workspaces(user)
    if not workspaces:
        raise HTTPException(status_code=403, detail="Your account does not have access to PG or UG A/R modules.")

    modules: dict[str, dict[str, Any]] = {}
    for ws in workspaces:
        entry: dict[str, Any] = {"workspace": ws}
        try:
            with workspace_context(ws, explicit=True):
                with open_workspace_session(ws) as sess:
                    inbox = _compute_inbox_summary(sess)
                    entry["daily_check"] = _last_scheduled(sess)
            entry.update({
                "unposted_fawry_count": int(inbox.get("fawry_count") or 0),
                "unposted_fawry_amount_egp": float(inbox.get("fawry_amount_egp") or 0.0),
                "unposted_bm_count": int(inbox.get("bm_count") or 0),
                "unposted_bm_amounts": inbox.get("bm_amounts") or {},
                "connected": bool(inbox.get("connected", True)),
            })
        except Exception:
            logger.warning("Payments summary skipped for %s", ws, exc_info=True)
            entry["error"] = "This A/R module could not be read."
        modules[ws] = entry
    return {"modules": modules, "live_sync_path": "/bulk?tab=fawry-sync"}
