"""Run independent remote calls side by side.

Both databases are remote (Turso over HTTPS), so a request that needs the A/R DB
and the Fawry Query DB pays each round trip in turn. Fawry calls (plain HTTPS
through auth_store) are safe to run on a worker thread while the request thread
keeps using its SQLAlchemy session. Never hand a SQLAlchemy Session to these
workers: sessions are not thread-safe.
"""
from __future__ import annotations

import contextvars
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, TypeVar

T = TypeVar("T")

_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="remote-io")


def in_background(fn: Callable[..., T], *args: Any, **kwargs: Any) -> "Future[T]":
    """Start fn on a worker thread; call .result() on the returned future to get its value
    (exceptions are re-raised there). The worker runs in a copy of the caller's
    context, so per-request timing (request_timing) counts its calls too."""
    ctx = contextvars.copy_context()
    return _EXECUTOR.submit(ctx.run, fn, *args, **kwargs)
