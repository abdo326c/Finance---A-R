"""Shared notification center for Finance A/R and Student Payments.

The notifications live in the Student Payments database next to the shared
logins, so both apps show one list behind their bell. Student Payments has the
same table definition and audience rule in api/_lib/notifications.js; keep the
two in step.

    add_notification(...)          never raises: a notification must not break
                                   the action it reports
    list_notifications(user, ...)  newest first, only audiences the user may see
    mark_seen(user, up_to_id)
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from auth_store import AuthUser, get_auth_store, role_level

logger = logging.getLogger(__name__)

SEVERITIES = ("info", "success", "warning", "error")
# "ar" is every A/R user; "ar:pg" / "ar:ug" only users of that module, for anything
# that names a module's students, batches or gaps.
AUDIENCES = ("all", "payments", "ar", "ar:pg", "ar:ug", "admin")


def module_audience(workspace: str) -> str:
    return "ar:ug" if str(workspace).lower() == "ug" else "ar:pg"
MAX_LIST = 50

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS notifications (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
        source      TEXT NOT NULL,
        category    TEXT NOT NULL,
        severity    TEXT NOT NULL DEFAULT 'info',
        audience    TEXT NOT NULL DEFAULT 'all',
        title       TEXT NOT NULL,
        body        TEXT,
        link_app    TEXT,
        link_path   TEXT,
        actor       TEXT,
        dedupe_key  TEXT UNIQUE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications(id DESC)",
    """CREATE TABLE IF NOT EXISTS notification_reads (
        email         TEXT PRIMARY KEY,
        last_seen_id  INTEGER NOT NULL DEFAULT 0,
        updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
    )""",
)

_ensured_for: set[int] = set()
_ensure_lock = threading.Lock()


def _backend():
    return get_auth_store()._backend


def ensure_schema() -> None:
    backend = _backend()
    key = id(backend)
    if key in _ensured_for:
        return
    with _ensure_lock:
        if key in _ensured_for:
            return
        for sql in _SCHEMA:
            backend.execute_write(sql)
        _ensured_for.add(key)


def _clip(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s[:limit] if s else None


def add_notification(
    *,
    category: str,
    title: str,
    body: Optional[str] = None,
    severity: str = "info",
    audience: str = "all",
    link_app: Optional[str] = None,
    link_path: Optional[str] = None,
    actor: Optional[str] = None,
    dedupe_key: Optional[str] = None,
    source: str = "ar",
) -> bool:
    try:
        ensure_schema()
        _backend().execute_write(
            """INSERT OR IGNORE INTO notifications
               (source, category, severity, audience, title, body, link_app, link_path, actor, dedupe_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                _clip(source, 20) or "ar",
                _clip(category, 40) or "general",
                severity if severity in SEVERITIES else "info",
                audience if audience in AUDIENCES else "admin",  # unknown -> narrowest
                _clip(title, 200) or "Notification",
                _clip(body, 1000),
                link_app if link_app in ("ar", "payments") else None,
                _clip(link_path, 300),
                _clip(actor, 200),
                _clip(dedupe_key, 200),
            ],
        )
        return True
    except Exception:
        logger.warning("Could not add notification %r", title, exc_info=True)
        return False


def audiences_for(user: AuthUser) -> list[str]:
    """Same rule as Student Payments' audiencesFor()."""
    pay = role_level(user.payments_role)
    ar = max(role_level(user.ar_role), role_level(user.pg_role), role_level(user.ug_role))
    out = ["all"]
    if pay > 0:
        out.append("payments")
    if ar > 0:
        out.append("ar")
    # Module notices follow A/R's own rule: an A/R login and a role in that module.
    if role_level(user.ar_role) > 0:
        if role_level(user.pg_role) > 0:
            out.append("ar:pg")
        if role_level(user.ug_role) > 0:
            out.append("ar:ug")
    if pay >= role_level("admin") or ar >= role_level("admin") or user.is_primary_admin:
        out.append("admin")
    return out


def list_notifications(user: AuthUser, limit: int = 30, before_id: Optional[int] = None) -> dict[str, Any]:
    ensure_schema()
    backend = _backend()
    email = str(user.email or "").strip().lower()
    auds = audiences_for(user)
    marks = ", ".join("?" for _ in auds)
    lim = max(1, min(MAX_LIST, int(limit or 30)))
    before_sql = "AND id < ?" if before_id else ""
    rows = backend.query(
        f"""SELECT id, created_at, source, category, severity, audience, title, body, link_app, link_path, actor
            FROM notifications WHERE audience IN ({marks}) {before_sql}
            ORDER BY id DESC LIMIT ?""",
        [*auds, *([int(before_id)] if before_id else []), lim],
    )
    seen_rows = backend.query("SELECT last_seen_id FROM notification_reads WHERE email = ?", [email])
    last_seen = int(seen_rows[0]["last_seen_id"]) if seen_rows else 0
    unread_rows = backend.query(
        f"SELECT COUNT(*) AS n FROM notifications WHERE audience IN ({marks}) AND id > ?",
        [*auds, last_seen],
    )
    items = []
    for r in rows:
        nid = int(r["id"])
        items.append({
            "id": nid,
            "created_at": r.get("created_at"),
            "source": r.get("source"),
            "category": r.get("category"),
            "severity": r.get("severity"),
            "audience": r.get("audience"),
            "title": r.get("title"),
            "body": r.get("body"),
            "link_app": r.get("link_app"),
            "link_path": r.get("link_path"),
            "actor": r.get("actor"),
            "unread": nid > last_seen,
        })
    return {
        "items": items,
        "unread_count": int(unread_rows[0]["n"]) if unread_rows else 0,
        "last_seen_id": last_seen,
    }


def mark_seen(user: AuthUser, up_to_id: int) -> int:
    ensure_schema()
    email = str(user.email or "").strip().lower()
    nid = max(0, int(up_to_id or 0))
    if not email or not nid:
        return 0
    _backend().execute_write(
        """INSERT INTO notification_reads (email, last_seen_id, updated_at) VALUES (?, ?, datetime('now'))
           ON CONFLICT(email) DO UPDATE SET last_seen_id = MAX(notification_reads.last_seen_id, excluded.last_seen_id),
                                            updated_at = datetime('now')""",
        [email, nid],
    )
    return nid
