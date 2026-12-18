"""Daily check that the Student Payments Database and A/R agree.

For every payment day in a window it compares the settled, valid, paid Fawry
Tuition payments with the ones A/R has posted (linked, or copied from the old PG
system), and lists the days where some were never posted. Banque Misr (BM) USD
deposits get the same check: a deposit matched to a student that A/R has not
posted is a gap; deposits not matched to a student are counted but do not fail
the check, because Live Sync can't post them until they are matched in the
payments app. It also counts linked payments that are no longer valid there
(the Missing Fawry Payments card lists those one by one).

The most recent ``grace_days`` are left out, because new payments are posted by
hand through Fawry Live Sync and a day or two of lag is normal.

The result carries day totals and counts only: no student IDs, names or
references, so the scheduled run can print it in a CI log.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

import fawry_bridge
from auth_store import _is_missing_table_error, get_auth_store
from linked_payments import fawry_reference_amount, group_fawry_rows, linked_fawry_refs
from models import PaymentLink, get_configured_workspaces, get_current_workspace, open_workspace_session

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 30
DEFAULT_GRACE_DAYS = 3
MAX_DAYS = 120
CHECK_MAPPING = "Tuition"


def _fetch_window(start: date, end: date, mapping: str) -> list[dict[str, Any]]:
    """Every settled, valid, paid Fawry item row (active + archive) dated start..end (no row limit)."""
    where_sql = """
        WHERE COALESCE(id_status, '') = 'Valid'
          AND UPPER(COALESCE(payment_status, 'PAID')) = 'PAID'
          AND COALESCE(is_settled, 0) = 1
          AND LOWER(TRIM(COALESCE(mapping, ''))) = LOWER(?)
          AND payment_date >= ?
          AND payment_date <= ?
        ORDER BY payment_date, id
    """
    args = [mapping, start.isoformat(), f"{end.isoformat()}\uffff"]
    store = get_auth_store()
    stmts: list[tuple[str, Optional[list[Any]]]] = [
        (f"SELECT id, reference_number, payment_date, student_id, total_amount, item_price FROM transactions {where_sql}", args)
    ]
    if fawry_bridge.has_transactions_archive_table():
        stmts.append((f"SELECT id, reference_number, payment_date, student_id, total_amount, item_price FROM transactions_archive {where_sql}", args))
    try:
        res_sets = store.query_many(stmts)
        if len(res_sets) == 1:
            return res_sets[0]
        return fawry_bridge._dedupe_fawry_rows([*res_sets[0], *res_sets[1]])
    except Exception as exc:
        if _is_missing_table_error(exc):
            return []
        raise


def _fetch_bm_window(start: date, end: date) -> list[dict[str, Any]]:
    """Every BM deposit dated start..end (value date, else transaction date), matched or not."""
    date_expr = fawry_bridge._BM_DATE
    sql = f"""
        SELECT reference_number, {date_expr} AS payment_date, amount, currency, student_id, id_status
        FROM foreign_transactions
        WHERE COALESCE(amount, 0) > 0
          AND {date_expr} >= ?
          AND {date_expr} <= ?
        ORDER BY {date_expr}, id
    """
    try:
        return get_auth_store()._backend.query(sql, [start.isoformat(), f"{end.isoformat()}\uffff"])
    except Exception as exc:
        if _is_missing_table_error(exc):
            return []
        raise


def _check_bm(db: Session, start: date, end: date, modules: set[str]) -> dict[str, Any]:
    from api.fawry_sync import _bm_block_reason, _bm_posted_refs, _legacy_blocked_refs

    rows = [r for r in _fetch_bm_window(start, end) if str(r.get("reference_number") or "").strip()]
    refs = [str(r.get("reference_number")).strip() for r in rows]
    posted = _bm_posted_refs(db, refs) if refs else set()
    migrated = _legacy_blocked_refs(db, rows) if rows else set()
    module_of = _student_modules(db, {sid for sid in (_numeric_sid(r) for r in rows) if sid is not None})

    per_day: dict[str, dict[str, Any]] = {}
    out_of_scope: dict[str, dict[str, Any]] = {}
    currencies: set[str] = set()
    unmatched_count = 0
    unmatched_amount = 0.0
    for row, ref in zip(rows, refs):
        day = str(row.get("payment_date") or "").strip()[:10]
        amount = round(float(row.get("amount") or 0.0), 2)
        currencies.add(fawry_bridge.bm_deposit_currency(row))
        is_posted = ref in posted or ref in migrated
        sid = _numeric_sid(row)
        module = module_of.get(sid) if sid is not None else None
        if module is not None and module not in modules and (is_posted or not _bm_block_reason(row)):
            _note_out_of_scope(out_of_scope, module, amount, is_posted)
            continue
        bucket = per_day.setdefault(day, {
            "date": day,
            "deposit_count": 0, "deposit_amount": 0.0,
            "posted_count": 0, "posted_amount": 0.0,
            "unposted_count": 0, "unposted_amount": 0.0,
        })
        if is_posted:
            bucket["deposit_count"] += 1
            bucket["deposit_amount"] += amount
            bucket["posted_count"] += 1
            bucket["posted_amount"] += amount
        elif _bm_block_reason(row):
            unmatched_count += 1
            unmatched_amount += amount
        else:
            bucket["deposit_count"] += 1
            bucket["deposit_amount"] += amount
            bucket["unposted_count"] += 1
            bucket["unposted_amount"] += amount

    day_list = []
    for day in sorted(per_day):
        b = per_day[day]
        for k in ("deposit_amount", "posted_amount", "unposted_amount"):
            b[k] = round(b[k], 2)
        if b["deposit_count"]:
            day_list.append(b)
    unposted_days = [d for d in day_list if d["unposted_count"]]
    return {
        "currency": (sorted(currencies)[0] if len(currencies) == 1 else "mixed") if currencies else "USD",
        "deposit_count": sum(d["deposit_count"] for d in day_list),
        "deposit_amount": round(sum(d["deposit_amount"] for d in day_list), 2),
        "unposted_count": sum(d["unposted_count"] for d in day_list),
        "unposted_amount": round(sum(d["unposted_amount"] for d in day_list), 2),
        "unposted_days": unposted_days,
        "unmatched_count": unmatched_count,
        "unmatched_amount": round(unmatched_amount, 2),
        "out_of_scope": out_of_scope,
    }


def _student_modules(db: Session, student_ids: set[int]) -> dict[int, str]:
    """Which A/R module ('pg' / 'ug') each student belongs to, by the same rule
    Live Sync uses to list them; 'unregistered' when neither module has them."""
    from api.fawry_sync import _classify_students_by_module

    if not student_ids:
        return {}
    current = get_current_workspace()
    directory = fawry_bridge.get_students_by_ids(student_ids)
    status, sibling = _classify_students_by_module(db, set(student_ids), directory)
    out: dict[int, str] = {}
    for sid in student_ids:
        st = status.get(sid, "unregistered")
        out[sid] = current if st in ("current", "both") else sibling if st == "other" else "unregistered"
    return out


def _numeric_sid(row: dict) -> Optional[int]:
    raw = str(row.get("student_id") or "").strip()
    return int(raw) if raw.isdigit() else None


def _note_out_of_scope(acc: dict[str, dict[str, Any]], module: str, amount: float, posted: bool) -> None:
    b = acc.setdefault(module, {"count": 0, "amount": 0.0, "unposted_count": 0, "unposted_amount": 0.0})
    b["count"] += 1
    b["amount"] = round(b["amount"] + amount, 2)
    if not posted:
        b["unposted_count"] += 1
        b["unposted_amount"] = round(b["unposted_amount"] + amount, 2)


def _per_workspace(db: Session, refs: list[str]) -> tuple[dict[str, dict[str, int]], dict[str, str], list[str]]:
    """For each configured A/R workspace (PG, UG): how many of the window's Fawry
    refs it has linked, and how many links it holds in all. A workspace whose
    database can't be read is reported in the errors, never silently skipped,
    because its payments would otherwise all look unposted."""
    current = get_current_workspace()
    stats: dict[str, dict[str, int]] = {}
    errors: dict[str, str] = {}
    all_links: list[str] = []
    for ws in get_configured_workspaces():
        try:
            if ws == current:
                linked = linked_fawry_refs(db, refs) if refs else set()
                links = [r[0] for r in db.query(PaymentLink.fawry_ref).all()]
            else:
                with open_workspace_session(ws) as other_db:
                    linked = linked_fawry_refs(other_db, refs) if refs else set()
                    links = [r[0] for r in other_db.query(PaymentLink.fawry_ref).all()]
        except Exception as exc:
            logger.warning("Daily check could not read the %s workspace: %s", ws, exc)
            errors[ws] = type(exc).__name__
            continue
        stats[ws] = {"linked_in_window": len(linked), "links_total": len(links)}
        all_links.extend(links)
    return stats, errors, all_links


def run_check(
    db: Session,
    today: Optional[date] = None,
    days: int = DEFAULT_DAYS,
    grace_days: int = DEFAULT_GRACE_DAYS,
    modules: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """modules: the A/R modules ('pg', 'ug') whose students' payments must all be
    posted; defaults to the current one. Payments of students in other modules,
    or in none, are counted in out_of_scope and never fail the check, since a
    module that is not live yet has nothing posted."""
    # Imported here: api.fawry_sync imports routers and auth, which import models.
    from api.fawry_sync import _already_posted_refs, _legacy_blocked_refs

    today = today or date.today()
    days = max(1, min(int(days), MAX_DAYS))
    grace_days = max(0, int(grace_days))
    scope = {str(m).strip().lower() for m in (modules or [get_current_workspace()]) if str(m).strip()}
    end = today - timedelta(days=grace_days)
    start = end - timedelta(days=days - 1)

    rows = _fetch_window(start, end, CHECK_MAPPING)
    by_ref = group_fawry_rows(rows)
    refs = list(by_ref)
    posted = _already_posted_refs(db, refs) if refs else set()
    migrated = _legacy_blocked_refs(db, rows) if rows else set()
    module_of = _student_modules(
        db, {sid for sid in (_numeric_sid(r[0]) for r in by_ref.values()) if sid is not None}
    )

    per_day: dict[str, dict[str, Any]] = {}
    out_of_scope: dict[str, dict[str, Any]] = {}
    no_student_id = 0
    for ref, ref_rows in by_ref.items():
        first = ref_rows[0]
        day = str(first.get("payment_date") or "").strip()[:10]
        amount = fawry_reference_amount(ref_rows)
        sid = _numeric_sid(first)
        module = module_of.get(sid) if sid is not None else None
        if module is not None and module not in scope:
            _note_out_of_scope(out_of_scope, module, amount, ref in posted or ref in migrated)
            continue
        bucket = per_day.setdefault(day, {
            "date": day,
            "fawry_count": 0, "fawry_amount": 0.0,
            "posted_count": 0, "posted_amount": 0.0,
            "unposted_count": 0, "unposted_amount": 0.0,
        })
        bucket["fawry_count"] += 1
        bucket["fawry_amount"] += amount
        if ref in posted or ref in migrated:
            bucket["posted_count"] += 1
            bucket["posted_amount"] += amount
        elif not str(first.get("student_id") or "").strip().isdigit():
            # Live Sync can't post a payment without a numeric student ID: count it
            # separately so it does not show as a posting gap.
            no_student_id += 1
            bucket["fawry_count"] -= 1
            bucket["fawry_amount"] -= amount
        else:
            bucket["unposted_count"] += 1
            bucket["unposted_amount"] += amount

    day_list = []
    for day in sorted(per_day):
        b = per_day[day]
        for k in ("fawry_amount", "posted_amount", "unposted_amount"):
            b[k] = round(b[k], 2)
        if b["fawry_count"] or b["unposted_count"]:
            day_list.append(b)

    ws_stats, ws_errors, links = _per_workspace(db, refs)
    links = list(dict.fromkeys(links))
    valid = fawry_bridge.fetch_valid_fawry_refs(links) if links else set()
    vanished = sum(1 for r in links if r not in valid)

    unposted_count = sum(d["unposted_count"] for d in day_list)
    unposted_amount = round(sum(d["unposted_amount"] for d in day_list), 2)
    bm = _check_bm(db, start, end, scope)
    return {
        "ok": unposted_count == 0 and vanished == 0 and bm["unposted_count"] == 0 and not ws_errors,
        "mapping": CHECK_MAPPING,
        "modules": sorted(scope),
        "out_of_scope": out_of_scope,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "grace_days": grace_days,
        "fawry_count": sum(d["fawry_count"] for d in day_list),
        "fawry_amount": round(sum(d["fawry_amount"] for d in day_list), 2),
        "unposted_count": unposted_count,
        "unposted_amount": unposted_amount,
        "unposted_days": [d for d in day_list if d["unposted_count"]],
        "days": day_list,
        "no_student_id_count": no_student_id,
        "vanished_count": vanished,
        "links_checked": len(links),
        "workspaces": ws_stats,
        "workspace_errors": ws_errors,
        "bm": bm,
    }
