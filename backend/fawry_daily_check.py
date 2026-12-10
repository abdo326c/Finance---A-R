"""Daily check that Fawry and A/R agree.

For every payment day in a window it compares the settled, valid, paid Fawry
Tuition payments with the ones A/R has posted (linked, or copied from the old PG
system), and lists the days where some were never posted. It also counts linked
payments that Fawry no longer has as valid and paid (the Missing Fawry Payments
card lists those one by one).

The most recent ``grace_days`` are left out, because new payments are posted by
hand through Fawry Live Sync and a day or two of lag is normal.

The result carries day totals and counts only: no student IDs, names or
references, so the scheduled run can print it in a CI log.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy.orm import Session

import fawry_bridge
from auth_store import _is_missing_table_error, get_auth_store
from linked_payments import fawry_reference_amount, group_fawry_rows
from models import PaymentLink

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 30
DEFAULT_GRACE_DAYS = 3
MAX_DAYS = 120
CHECK_MAPPING = "Tuition"


def _fetch_window(start: date, end: date, mapping: str) -> list[dict[str, Any]]:
    """Every settled, valid, paid Fawry item row dated start..end (no row limit)."""
    sql = """
        SELECT reference_number, payment_date, student_id, total_amount, item_price
        FROM transactions
        WHERE COALESCE(id_status, '') = 'Valid'
          AND UPPER(COALESCE(payment_status, 'PAID')) = 'PAID'
          AND COALESCE(is_settled, 0) = 1
          AND LOWER(TRIM(COALESCE(mapping, ''))) = LOWER(?)
          AND substr(payment_date, 1, 10) >= ?
          AND substr(payment_date, 1, 10) <= ?
        ORDER BY payment_date, id
    """
    try:
        return get_auth_store()._backend.query(sql, [mapping, start.isoformat(), end.isoformat()])
    except Exception as exc:
        if _is_missing_table_error(exc):
            return []
        raise


def run_check(
    db: Session,
    today: Optional[date] = None,
    days: int = DEFAULT_DAYS,
    grace_days: int = DEFAULT_GRACE_DAYS,
) -> dict[str, Any]:
    # Imported here: api.fawry_sync imports routers and auth, which import models.
    from api.fawry_sync import _already_posted_refs, _legacy_blocked_refs

    today = today or date.today()
    days = max(1, min(int(days), MAX_DAYS))
    grace_days = max(0, int(grace_days))
    end = today - timedelta(days=grace_days)
    start = end - timedelta(days=days - 1)

    rows = _fetch_window(start, end, CHECK_MAPPING)
    by_ref = group_fawry_rows(rows)
    refs = list(by_ref)
    posted = _already_posted_refs(db, refs) if refs else set()
    migrated = _legacy_blocked_refs(db, rows) if rows else set()

    per_day: dict[str, dict[str, Any]] = {}
    no_student_id = 0
    for ref, ref_rows in by_ref.items():
        first = ref_rows[0]
        day = str(first.get("payment_date") or "").strip()[:10]
        amount = fawry_reference_amount(ref_rows)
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

    links = [r[0] for r in db.query(PaymentLink.fawry_ref).all()]
    valid = fawry_bridge.fetch_valid_fawry_refs(links) if links else set()
    vanished = sum(1 for r in links if r not in valid)

    unposted_count = sum(d["unposted_count"] for d in day_list)
    unposted_amount = round(sum(d["unposted_amount"] for d in day_list), 2)
    return {
        "ok": unposted_count == 0 and vanished == 0,
        "mapping": CHECK_MAPPING,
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
    }
