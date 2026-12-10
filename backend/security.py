"""
Shared backend security, upload-bounding, sanitization, and database retry helpers.
Inspired by the Fawry Query defense-in-depth patterns.
"""
import hmac
import os
import posixpath
import random
import re
import time
from typing import Callable, Iterable, TypeVar
from xml.sax.saxutils import escape as xml_escape

from fastapi import HTTPException, Request, UploadFile

T = TypeVar("T")

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

RETRYABLE_DB_RE = re.compile(
    r"SQLITE_BUSY|SQLITE_LOCKED|database is locked|database table is locked|"
    r"econnreset|etimedout|timeout|connection reset|broken pipe",
    re.IGNORECASE,
)

WRITE_RETRYABLE_RE = re.compile(
    r"SQLITE_BUSY|SQLITE_LOCKED|database is locked|database table is locked",
    re.IGNORECASE,
)


def safe_filename(name: str, fallback: str = "download") -> str:
    """Sanitize a filename for Content-Disposition headers and persistence."""
    raw = str(name or "").strip().replace("\\", "/")
    base = posixpath.basename(raw)
    base = re.sub(r'[\r\n"\'\x00-\x1f\x7f]+', "", base)
    stem, ext = os.path.splitext(base)
    clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    clean_ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)[:16]
    if not clean_stem:
        clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", fallback).strip("._-") or "download"
    return f"{clean_stem}{clean_ext}"[:180]


def sanitize_excel_cell(value):
    """Neutralize CSV/Excel formula injection on string cells without altering numbers."""
    if not isinstance(value, str):
        return value
    stripped = value.lstrip(" ")
    if stripped.startswith(_FORMULA_PREFIXES) or value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def sanitize_dataframe_for_excel(df):
    """Return a shallow copy of a DataFrame with object/string columns formula-escaped."""
    if df is None or df.empty:
        return df
    out = df.copy()
    for col in out.columns:
        dtype_name = str(out[col].dtype)
        if out[col].dtype == object or dtype_name == "str" or dtype_name.startswith("string"):
            out[col] = out[col].map(sanitize_excel_cell)
    return out


def escape_pdf_text(value) -> str:
    """Escape XML/HTML entities before interpolating dynamic text into ReportLab Paragraphs."""
    return xml_escape(str(value if value is not None else ""))


def read_upload_bounded(
    upload_file: UploadFile,
    max_bytes: int,
    allowed_exts: Iterable[str],
) -> bytes:
    """Validate upload extension and read in 64 KiB chunks up to max_bytes."""
    filename = (upload_file.filename or "").strip()
    exts = tuple(e.lower() for e in allowed_exts)
    if not filename or not filename.lower().endswith(exts):
        allowed_str = ", ".join(exts)
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type. Allowed formats: {allowed_str}",
        )

    chunk_size = 65_536
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = upload_file.file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            limit_mb = max(1, max_bytes // (1024 * 1024))
            raise HTTPException(
                status_code=413,
                detail=f"File too large. Maximum size is {limit_mb} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _error_haystack(exc: BaseException) -> str:
    parts = [str(exc)]
    cause = getattr(exc, "__cause__", None) or getattr(exc, "orig", None)
    if cause:
        parts.append(str(cause))
    return " ".join(parts)


def is_retryable_db_error(exc: BaseException) -> bool:
    return bool(RETRYABLE_DB_RE.search(_error_haystack(exc)))


def is_write_retryable_db_error(exc: BaseException) -> bool:
    return bool(WRITE_RETRYABLE_RE.search(_error_haystack(exc)))


def with_db_retry(fn: Callable[[], T], attempts: int = 4, base_delay_s: float = 0.06) -> T:
    """Execute a read DB operation with jittered exponential backoff for transient errors."""
    last_exc: BaseException | None = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if not is_retryable_db_error(exc) or i == attempts - 1:
                raise
            delay = base_delay_s * (2 ** i) + random.uniform(0.0, 0.04)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def with_db_write_retry(fn: Callable[[], T], attempts: int = 6, base_delay_s: float = 0.12) -> T:
    """Retry write operations only on SQLite lock errors (never transport/timeout)."""
    last_exc: BaseException | None = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if not is_write_retryable_db_error(exc) or i == attempts - 1:
                raise
            delay = base_delay_s * (2 ** i) + random.uniform(0.0, 0.04)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _trusted_proxy_count() -> int:
    try:
        return max(0, int(os.getenv("TRUSTED_PROXY_COUNT", "1")))
    except ValueError:
        return 1


def came_through_vercel(request: Request) -> bool:
    """True when the request carries the secret header Vercel's /api proxy adds.

    vercel.json sets x-origin-secret from the ORIGIN_SECRET env var on Vercel;
    Cloud Run must have the same ORIGIN_SECRET. Vercel replaces any value a
    visitor sends, and a direct request to Cloud Run can't know the secret."""
    secret = os.getenv("ORIGIN_SECRET", "").strip()
    if not secret:
        return False
    sent = request.headers.get("x-origin-secret", "").strip()
    return bool(sent) and hmac.compare_digest(sent.encode(), secret.encode())


def get_client_ip(request: Request) -> str:
    """Resolve the real client IP without trusting client-supplied header values.

    Each trusted proxy appends the address it received the connection from to the
    *right* of X-Forwarded-For, so anything to the left of those entries may have
    been forged by the client. With TRUSTED_PROXY_COUNT=N (default 1, matching
    Cloud Run's front end) the client IP is the N-th entry from the right.
    Set TRUSTED_PROXY_COUNT=0 when running with no proxy in front (local dev).

    Requests proxied by Vercel pass one more proxy: Vercel puts the visitor's IP
    in X-Forwarded-For and Cloud Run appends Vercel's. Those are trusted one
    hop further only when Vercel's secret header proves where they came from,
    so every user doesn't share Vercel's address for rate limits and lockouts.

    request.client.host is not used when the header is present because uvicorn's
    --forwarded-allow-ips='*' rewrites it from the *leftmost* (forgeable) entry.
    """
    hops = _trusted_proxy_count()
    if hops > 0 and came_through_vercel(request):
        hops += 1
    if hops > 0:
        xff = request.headers.get("x-forwarded-for", "")
        entries = [e.strip() for e in xff.split(",") if e.strip()]
        if entries:
            return entries[-hops] if len(entries) >= hops else entries[0]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
