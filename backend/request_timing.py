"""Per-request timing for production.

Every /api response gets:
  Server-Timing:   app;dur=412.3, db;desc="A/R DB x7";dur=180.2, fawry;desc="Fawry x2";dur=95.0
  X-Response-Time: 412ms
and one JSON log line (logger "finance_requests") with method, route, status,
total ms and the database/Fawry counts, so slow pages can be found in the Cloud
Run logs and in the browser's Network tab (Timing).

Query counts come from SQLAlchemy cursor events (A/R database and the local
Fawry stand-in) and from the Fawry Turso HTTP client. in_background() copies the
request context, so work done on helper threads is counted too.
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import threading
import time
from typing import Any, Optional

try:
    from pythonjsonlogger.json import JsonFormatter
except ImportError:  # older python-json-logger
    from pythonjsonlogger import jsonlogger
    JsonFormatter = jsonlogger.JsonFormatter

SLOW_REQUEST_MS = float(os.getenv("SLOW_REQUEST_MS", "3000"))
REQUEST_LOG_ENABLED = os.getenv("REQUEST_LOG", "1").lower() not in ("0", "false", "no")

request_logger = logging.getLogger("finance_requests")
request_logger.setLevel(logging.INFO)
request_logger.propagate = False
if not request_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(JsonFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    request_logger.addHandler(_handler)

_LABELS = {"db": "A/R DB", "fawry": "Fawry"}


class RequestStats:
    __slots__ = ("_lock", "counts", "ms")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self.ms: dict[str, float] = {}

    def add(self, kind: str, ms: float) -> None:
        with self._lock:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.ms[kind] = self.ms.get(kind, 0.0) + ms


_STATS: contextvars.ContextVar[Optional[RequestStats]] = contextvars.ContextVar("request_stats", default=None)


def record(kind: str, ms: float) -> None:
    """Count one database/Fawry call of `ms` milliseconds against the current request."""
    stats = _STATS.get()
    if stats is not None:
        stats.add(kind, ms)


def instrument_engine(engine: Any, kind: str) -> None:
    """Count and time every statement an SQLAlchemy engine runs."""
    from sqlalchemy import event

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        conn.info.setdefault("_rt_start", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        starts = conn.info.get("_rt_start")
        if starts:
            record(kind, (time.perf_counter() - starts.pop()) * 1000.0)

    @event.listens_for(engine, "handle_error")
    def _error(exception_context):  # noqa: ANN001
        conn = exception_context.connection
        starts = conn.info.get("_rt_start") if conn is not None else None
        if starts:
            record(kind, (time.perf_counter() - starts.pop()) * 1000.0)


def server_timing_header(total_ms: float, stats: RequestStats) -> str:
    parts = [f"app;dur={total_ms:.1f}"]
    for kind in sorted(stats.counts):
        label = _LABELS.get(kind, kind)
        parts.append(f'{kind};desc="{label} x{stats.counts[kind]}";dur={stats.ms.get(kind, 0.0):.1f}')
    return ", ".join(parts)


_NUMERIC_SEGMENT = re.compile(r"/\d+(?=/|$)")


def route_template(scope: dict) -> str:
    """The matched route as a template, e.g. /api/explorer/profile/{student_id},
    so student IDs stay out of the logs. FastAPI keeps routes of included routers
    relative (/profile/{student_id}), so the router prefix is taken from the real
    path. Falls back to the path with numeric segments masked."""
    full = scope.get("path", "") or ""
    route = scope.get("route")
    fmt = getattr(route, "path_format", None) or getattr(route, "path", None)
    if fmt:
        concrete = fmt
        for key, value in (scope.get("path_params") or {}).items():
            concrete = concrete.replace("{" + key + "}", str(value))
        if full.endswith(concrete):
            return full[: len(full) - len(concrete)] + fmt
    return _NUMERIC_SEGMENT.sub("/{id}", full)


class RequestTimingMiddleware:
    """Pure ASGI middleware (no BaseHTTPMiddleware overhead)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):  # noqa: ANN001
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            await self.app(scope, receive, send)
            return

        stats = RequestStats()
        token = _STATS.set(stats)
        started = time.perf_counter()
        status_holder: dict[str, int] = {}

        async def send_wrapper(message):  # noqa: ANN001
            if message["type"] == "http.response.start":
                total_ms = (time.perf_counter() - started) * 1000.0
                status_holder["status"] = message.get("status", 0)
                headers = list(message.get("headers") or [])
                headers.append((b"server-timing", server_timing_header(total_ms, stats).encode("latin-1")))
                headers.append((b"x-response-time", f"{total_ms:.0f}ms".encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _STATS.reset(token)
            if REQUEST_LOG_ENABLED:
                total_ms = (time.perf_counter() - started) * 1000.0
                path = route_template(scope)
                level = logging.WARNING if total_ms >= SLOW_REQUEST_MS else logging.INFO
                request_logger.log(level, "request", extra={
                    "http_method": scope.get("method"),
                    "route": path,
                    "status": status_holder.get("status", 500),
                    "duration_ms": round(total_ms, 1),
                    "db_queries": stats.counts.get("db", 0),
                    "db_ms": round(stats.ms.get("db", 0.0), 1),
                    "fawry_calls": stats.counts.get("fawry", 0),
                    "fawry_ms": round(stats.ms.get("fawry", 0.0), 1),
                    "slow": total_ms >= SLOW_REQUEST_MS,
                })
