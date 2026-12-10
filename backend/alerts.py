"""Send a short alert to a chat webhook when the API fails.

Set ALERT_WEBHOOK_URL to a Microsoft Teams (Workflows "post to a channel when a
webhook request is received") or Slack incoming-webhook URL; leave it unset to
turn alerts off. Alerts carry the route template, error type and time only:
never the request body, query values, student IDs or the exception message,
which can quote SQL parameters.

The same (route, error type) alerts at most once per ALERT_COOLDOWN_SECONDS
(default 600); the next alert says how many were held back meanwhile.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone

from concurrency import in_background

logger = logging.getLogger(__name__)

WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "").strip()
ENV_LABEL = os.getenv("ALERT_ENV_LABEL", "").strip() or os.getenv("ENV", "").strip() or "A/R API"
COOLDOWN_SECONDS = float(os.getenv("ALERT_COOLDOWN_SECONDS", "600"))
_TIMEOUT_SECONDS = 5

_lock = threading.Lock()
_last_sent: dict[tuple[str, str], float] = {}
_held_back: dict[tuple[str, str], int] = {}


def _post(url: str, text: str) -> None:
    body = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:  # noqa: S310 - URL is admin config
            resp.read()
    except Exception as exc:  # an alert must never break a request
        logger.warning("Alert webhook failed: %s", type(exc).__name__)


def _should_send(key: tuple[str, str], now: float) -> int | None:
    """Return how many alerts were held back for this key if one should go now, else None."""
    with _lock:
        last = _last_sent.get(key)
        if last is not None and now - last < COOLDOWN_SECONDS:
            _held_back[key] = _held_back.get(key, 0) + 1
            return None
        _last_sent[key] = now
        return _held_back.pop(key, 0)


def notify_error(kind: str, route: str, error_type: str, status: int | None = None, url: str | None = None):
    """Queue an alert; returns the Future, or None when alerts are off or throttled."""
    target = url if url is not None else WEBHOOK_URL
    if not target:
        return None
    key = (route, error_type)
    held = _should_send(key, time.monotonic())
    if held is None:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"⚠️ {ENV_LABEL}: {kind}", f"Route: {route}", f"Error: {error_type}"]
    if status is not None:
        lines.append(f"Status: {status}")
    lines.append(f"Time: {stamp}")
    if held:
        lines.append(f"Same error {held} more time(s) since the last alert.")
    return in_background(_post, target, "\n".join(lines))
