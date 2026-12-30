"""Thread-safe per-workspace bounded TTL read cache with single-flight deduplication.

Automatically invalidated on every successful `RetryingSession.commit()` in `models.py`
so callers never observe stale data after any write. Returns deep copies so callers
mutating a response dict/list cannot corrupt cached entries.
"""
from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

MAX_ENTRIES = 128
_MISS = object()

_LOCK = threading.RLock()
_STORE: OrderedDict[tuple[str, str], tuple[float, Any]] = OrderedDict()
_KEY_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _norm_ws(workspace: Optional[str]) -> str:
    return "ug" if str(workspace or "").strip().lower() == "ug" else "pg"


def get_cached(workspace: str, key: str) -> Any:
    ckey = (_norm_ws(workspace), str(key))
    now = time.monotonic()
    with _LOCK:
        entry = _STORE.get(ckey)
        if entry is None:
            return _MISS
        expires_at, val = entry
        if expires_at <= now:
            _STORE.pop(ckey, None)
            return _MISS
        _STORE.move_to_end(ckey)
        return copy.deepcopy(val)


def set_cached(workspace: str, key: str, value: Any, ttl_seconds: float) -> None:
    if ttl_seconds <= 0:
        return
    ckey = (_norm_ws(workspace), str(key))
    with _LOCK:
        _STORE[ckey] = (time.monotonic() + float(ttl_seconds), copy.deepcopy(value))
        _STORE.move_to_end(ckey)
        while len(_STORE) > MAX_ENTRIES:
            _STORE.popitem(last=False)


def get_or_compute(
    workspace: str,
    key: str,
    ttl_seconds: float,
    compute_fn: Callable[[], Any],
) -> Any:
    """Return cached value or run `compute_fn` once per key (single-flight)."""
    hit = get_cached(workspace, key)
    if hit is not _MISS:
        return hit

    ckey = (_norm_ws(workspace), str(key))
    with _LOCK:
        key_lock = _KEY_LOCKS.get(ckey)
        if key_lock is None:
            key_lock = threading.Lock()
            _KEY_LOCKS[ckey] = key_lock

    with key_lock:
        hit = get_cached(workspace, key)
        if hit is not _MISS:
            return hit
        value = compute_fn()
        set_cached(workspace, key, value, ttl_seconds)
        return copy.deepcopy(value)


def invalidate_workspace_cache(workspace: Optional[str] = None) -> None:
    with _LOCK:
        if workspace is None:
            _STORE.clear()
            return
        ws = _norm_ws(workspace)
        for k in [k for k in _STORE if k[0] == ws]:
            _STORE.pop(k, None)


def cache_stats() -> dict[str, Any]:
    with _LOCK:
        return {"entries": len(_STORE), "keys": list(_STORE.keys())}
