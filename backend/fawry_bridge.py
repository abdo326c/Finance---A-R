"""
Shared bridge to Fawry Query's Turso database (student_master, closed_periods, transactions).
Reuses the database backend configured in auth_store (AUTH_TURSO_DATABASE_URL / AUTH_DB_URL).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from auth_store import _is_missing_column_error, _is_missing_table_error, get_auth_store
from concurrency import in_background
from helpers import STANDARD_COLLEGE_CODES, escape_like, map_college_code

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 300.0
_ROW_CACHE_TTL_SECONDS = 60.0
_CLOSED_PERIODS_TTL_SECONDS = 15.0
_CACHE_LOCK = threading.Lock()
_STUDENT_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}
_ROW_CACHE: dict[int, tuple[float, "FawryStudent"]] = {}
# Student IDs recently looked up and not found, so a miss isn't re-queried on every call.
_MISS_CACHE: dict[int, float] = {}
_TABLE_CHECK: dict[str, float] = {"ok_ts": 0.0}
_ARCHIVE_TABLE_CHECK: dict[str, Any] = {"ts": 0.0, "exists": False}
_CLOSED_PERIODS_CACHE: dict[str, Any] = {"ts": 0.0, "rows": []}
_IN_CHUNK = 500
_OPTIONAL_COLS_SUPPORTED = True
_YYYY_MM_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

_FULL_STUDENT_COLS = (
    "student_id, full_name, arabic_name, national_id, email, personal_email, "
    "mobile, guardian_name, guardian_mobile, college, program, source, updated_at"
)
_CORE_STUDENT_COLS = (
    "student_id, full_name, national_id, email, mobile, college, program, source, updated_at"
)


@dataclass
class FawryStudent:
    student_id: int
    student_id_str: str
    full_name: str
    arabic_name: Optional[str] = None
    national_id: Optional[str] = None
    email: Optional[str] = None
    personal_email: Optional[str] = None
    mobile: Optional[str] = None
    guardian_name: Optional[str] = None
    guardian_mobile: Optional[str] = None
    college: Optional[str] = None
    program: Optional[str] = None
    source: Optional[str] = None
    updated_at: Optional[str] = None


def _utc_now_str() -> str:
    """UTC time in the same ISO form the Student Payments app writes
    (JavaScript toISOString, e.g. 2026-12-13T10:15:42.123Z). That app reloads its
    student list when MAX(updated_at) grows; the old "YYYY-MM-DD HH:MM:SS" form
    sorts below same-day ISO values, so A/R edits never triggered a reload there."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def invalidate_student_cache() -> None:
    global _OPTIONAL_COLS_SUPPORTED
    with _CACHE_LOCK:
        _STUDENT_CACHE["ts"] = 0.0
        _STUDENT_CACHE["data"] = {}
        _ROW_CACHE.clear()
        _MISS_CACHE.clear()
        _TABLE_CHECK["ok_ts"] = 0.0
        _ARCHIVE_TABLE_CHECK["ts"] = 0.0
        _ARCHIVE_TABLE_CHECK["exists"] = False
        _CLOSED_PERIODS_CACHE["ts"] = 0.0
        _CLOSED_PERIODS_CACHE["rows"] = []
        _OPTIONAL_COLS_SUPPORTED = True


def invalidate_closed_periods_cache() -> None:
    with _CACHE_LOCK:
        _CLOSED_PERIODS_CACHE["ts"] = 0.0
        _CLOSED_PERIODS_CACHE["rows"] = []


def _expand_student_ids(student_ids: Iterable[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in student_ids:
        s = str(raw or "").strip()
        if not s:
            continue
        candidates = [s]
        if s.isdigit():
            no_pad = str(int(s))
            candidates.append(no_pad)
            if len(no_pad) < 9:
                candidates.append(no_pad.zfill(9))
        for c in candidates:
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


def has_transactions_archive_table() -> bool:
    now = time.monotonic()
    with _CACHE_LOCK:
        ts = float(_ARCHIVE_TABLE_CHECK["ts"] or 0.0)
        cached_exists = bool(_ARCHIVE_TABLE_CHECK["exists"])
        ttl = _CACHE_TTL_SECONDS if cached_exists else 60.0
        if ts and (now - ts) < ttl:
            return cached_exists
    backend = get_auth_store()._backend
    try:
        backend.query("SELECT 1 FROM transactions_archive LIMIT 1")
        with _CACHE_LOCK:
            _ARCHIVE_TABLE_CHECK["ts"] = now
            _ARCHIVE_TABLE_CHECK["exists"] = True
        return True
    except Exception as exc:
        if _is_missing_table_error(exc):
            with _CACHE_LOCK:
                _ARCHIVE_TABLE_CHECK["ts"] = now
                _ARCHIVE_TABLE_CHECK["exists"] = False
            return False
        logger.warning("Failed checking transactions_archive availability: %s", exc)
        return False


def _run_chunks(fn: Callable[[list[Any]], list[Any]], items: list[Any], size: int = _IN_CHUNK) -> list[Any]:
    """fn(chunk) for each chunk of items; several chunks go out in parallel."""
    chunks = [items[i : i + size] for i in range(0, len(items), size)]
    if len(chunks) <= 1:
        return fn(chunks[0]) if chunks else []
    futures = [in_background(fn, c) for c in chunks]
    out: list[Any] = []
    for f in futures:
        out.extend(f.result())
    return out


def _is_dir_cache_fresh_unlocked(now: float) -> bool:
    return _STUDENT_CACHE["ts"] > 0.0 and (now - _STUDENT_CACHE["ts"]) < _CACHE_TTL_SECONDS


def _student_cols(include_optional: bool) -> str:
    return _FULL_STUDENT_COLS if include_optional else _CORE_STUDENT_COLS


def _run_student_master_select(
    build_sql_and_args: Callable[[bool], tuple[str, list[Any]]],
) -> tuple[list[dict[str, Any]], bool]:
    global _OPTIONAL_COLS_SUPPORTED
    backend = get_auth_store()._backend
    with _CACHE_LOCK:
        include_opt = _OPTIONAL_COLS_SUPPORTED
    sql, args = build_sql_and_args(include_opt)
    try:
        return backend.query(sql, args), True
    except Exception as exc:
        if include_opt and _is_missing_column_error(exc):
            with _CACHE_LOCK:
                _OPTIONAL_COLS_SUPPORTED = False
            sql, args = build_sql_and_args(False)
            try:
                return backend.query(sql, args), True
            except Exception as retry_exc:
                if _is_missing_table_error(retry_exc):
                    return [], False
                logger.warning("Failed querying student_master: %s", retry_exc)
                return [], False
        if _is_missing_table_error(exc):
            return [], False
        logger.warning("Failed querying student_master: %s", exc)
        return [], False


def _normalize_college(raw: Any) -> Optional[str]:
    """Translate raw department/college names from student_master into canonical system codes."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    return map_college_code(cleaned, STANDARD_COLLEGE_CODES)


def _row_to_fawry_student(row: dict[str, Any]) -> Optional[FawryStudent]:
    sid_str = str(row.get("student_id") or "").strip()
    if not sid_str or not sid_str.isdigit():
        return None
    return FawryStudent(
        student_id=int(sid_str),
        student_id_str=sid_str,
        full_name=str(row.get("full_name") or "").strip(),
        arabic_name=str(row["arabic_name"]).strip() if row.get("arabic_name") else None,
        national_id=str(row["national_id"]).strip() if row.get("national_id") else None,
        email=str(row["email"]).strip() if row.get("email") else None,
        personal_email=str(row["personal_email"]).strip() if row.get("personal_email") else None,
        mobile=str(row["mobile"]).strip() if row.get("mobile") else None,
        guardian_name=str(row["guardian_name"]).strip() if row.get("guardian_name") else None,
        guardian_mobile=str(row["guardian_mobile"]).strip() if row.get("guardian_mobile") else None,
        college=_normalize_college(row.get("college")),
        program=str(row["program"]).strip() if row.get("program") else None,
        source=str(row["source"]).strip() if row.get("source") else None,
        updated_at=str(row["updated_at"]).strip() if row.get("updated_at") else None,
    )


def has_student_master_table() -> bool:
    now = time.monotonic()
    if _TABLE_CHECK["ok_ts"] and now - _TABLE_CHECK["ok_ts"] < _CACHE_TTL_SECONDS:
        return True
    backend = get_auth_store()._backend
    try:
        backend.query("SELECT 1 FROM student_master LIMIT 1")
        _TABLE_CHECK["ok_ts"] = now
        return True
    except Exception as exc:
        if _is_missing_table_error(exc):
            return False
        logger.warning("Failed checking student_master availability: %s", exc)
        return False


def is_fawry_connected() -> bool:
    return get_auth_store().is_remote_turso or has_student_master_table()


def get_student_directory(force_refresh: bool = False) -> dict[int, FawryStudent]:
    now = time.monotonic()
    with _CACHE_LOCK:
        if not force_refresh and _is_dir_cache_fresh_unlocked(now):
            return dict(_STUDENT_CACHE["data"])

    rows, ok = _run_student_master_select(
        lambda inc: (f"SELECT {_student_cols(inc)} FROM student_master", [])
    )
    if not ok:
        with _CACHE_LOCK:
            return dict(_STUDENT_CACHE["data"])

    directory: dict[int, FawryStudent] = {}
    for row in rows:
        fs = _row_to_fawry_student(row)
        if fs:
            directory[fs.student_id] = fs

    now_done = time.monotonic()
    with _CACHE_LOCK:
        _STUDENT_CACHE["ts"] = now_done
        _STUDENT_CACHE["data"] = directory
        for sid, fs in directory.items():
            _ROW_CACHE[sid] = (now_done, fs)
        return dict(directory)


def get_student(student_id: int, force_refresh: bool = False) -> Optional[FawryStudent]:
    sid = int(student_id)
    if not force_refresh:
        now = time.monotonic()
        with _CACHE_LOCK:
            if _is_dir_cache_fresh_unlocked(now) and sid in _STUDENT_CACHE["data"]:
                return _STUDENT_CACHE["data"][sid]
            cached_row = _ROW_CACHE.get(sid)
            if cached_row and (now - cached_row[0]) < _ROW_CACHE_TTL_SECONDS:
                return cached_row[1]
            missed_at = _MISS_CACHE.get(sid)
            if missed_at is not None and (now - missed_at) < _ROW_CACHE_TTL_SECONDS:
                return None

    rows, ok = _run_student_master_select(
        lambda inc: (
            f"SELECT {_student_cols(inc)} FROM student_master WHERE student_id = ? LIMIT 1",
            [str(sid)],
        )
    )
    if ok and not rows:
        rows, ok = _run_student_master_select(
            lambda inc: (
                f"SELECT {_student_cols(inc)} FROM student_master WHERE TRIM(student_id) = ? LIMIT 1",
                [str(sid)],
            )
        )

    if not rows:
        if ok:
            with _CACHE_LOCK:
                if len(_MISS_CACHE) > 5000:
                    _MISS_CACHE.clear()
                _MISS_CACHE[sid] = time.monotonic()
        return None
    fs = _row_to_fawry_student(rows[0])
    if fs:
        now_done = time.monotonic()
        with _CACHE_LOCK:
            _ROW_CACHE[fs.student_id] = (now_done, fs)
            if _is_dir_cache_fresh_unlocked(now_done):
                _STUDENT_CACHE["data"][fs.student_id] = fs
    return fs


def get_students_by_ids(student_ids: Iterable[int], fresh: bool = False) -> dict[int, FawryStudent]:
    """Student master rows for these IDs. fresh=True skips the caches and reads
    Fawry now (for checks right before writing, e.g. duplicate IDs)."""
    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_sid in student_ids:
        try:
            sid = int(raw_sid)
        except (TypeError, ValueError):
            continue
        if sid > 0 and sid not in seen:
            seen.add(sid)
            unique_ids.append(sid)
    if not unique_ids:
        return {}

    now = time.monotonic()
    result: dict[int, FawryStudent] = {}
    missing_ids: list[int] = []
    with _CACHE_LOCK:
        if fresh:
            missing_ids = list(unique_ids)
        elif _is_dir_cache_fresh_unlocked(now):
            dir_data = _STUDENT_CACHE["data"]
            return {sid: dir_data[sid] for sid in unique_ids if sid in dir_data}
        else:
            for sid in unique_ids:
                cached_row = _ROW_CACHE.get(sid)
                if cached_row and (now - cached_row[0]) < _ROW_CACHE_TTL_SECONDS:
                    result[sid] = cached_row[1]
                else:
                    missing_ids.append(sid)

    def _fetch_chunk(chunk: list[int]) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in chunk)
        args = [str(sid) for sid in chunk]
        rows, _ok = _run_student_master_select(
            lambda inc: (
                f"SELECT {_student_cols(inc)} FROM student_master WHERE student_id IN ({placeholders})",
                args,
            )
        )
        return rows

    fetched: dict[int, FawryStudent] = {}
    for row in _run_chunks(_fetch_chunk, missing_ids):
        fs = _row_to_fawry_student(row)
        if fs:
            fetched[fs.student_id] = fs

    if fetched:
        now_done = time.monotonic()
        with _CACHE_LOCK:
            dir_fresh = _is_dir_cache_fresh_unlocked(now_done)
            for sid, fs in fetched.items():
                _ROW_CACHE[sid] = (now_done, fs)
                if dir_fresh:
                    _STUDENT_CACHE["data"][sid] = fs
        result.update(fetched)

    return result


def get_student_master_count() -> int:
    now = time.monotonic()
    with _CACHE_LOCK:
        if _is_dir_cache_fresh_unlocked(now):
            return len(_STUDENT_CACHE["data"])

    backend = get_auth_store()._backend
    try:
        rows = backend.query("SELECT COUNT(*) AS cnt FROM student_master")
        if rows:
            return int(rows[0].get("cnt") or 0)
        return 0
    except Exception as exc:
        if not _is_missing_table_error(exc):
            logger.warning("Failed counting student_master rows: %s", exc)
        return 0


def search_students(q: str, limit: int = 20) -> list[FawryStudent]:
    raw_q = str(q or "").strip()
    if not raw_q or limit <= 0:
        return []
    needle = raw_q.lower()

    now = time.monotonic()
    with _CACHE_LOCK:
        if _is_dir_cache_fresh_unlocked(now):
            dir_vals = list(_STUDENT_CACHE["data"].values())
            matches: list[FawryStudent] = []
            for fs in dir_vals:
                if (
                    needle in fs.student_id_str.lower()
                    or needle in (fs.full_name or "").lower()
                    or needle in (fs.arabic_name or "").lower()
                    or needle in (fs.email or "").lower()
                    or needle in (fs.personal_email or "").lower()
                    or needle in (fs.national_id or "").lower()
                ):
                    matches.append(fs)
            matches.sort(
                key=lambda fs: (
                    0 if fs.student_id_str == raw_q else (1 if fs.student_id_str.startswith(raw_q) else 2),
                    fs.student_id_str,
                )
            )
            return matches[:limit]

    like_any = f"%{escape_like(needle)}%"
    like_prefix = f"{escape_like(raw_q)}%"
    like_raw = f"%{escape_like(raw_q)}%"
    lim = int(limit)

    def _build_search(include_optional: bool) -> tuple[str, list[Any]]:
        cols = _student_cols(include_optional)
        if include_optional:
            sql = f"""
                SELECT {cols}
                FROM student_master
                WHERE student_id = ?
                   OR student_id LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(full_name, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(arabic_name, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(email, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(personal_email, '')) LIKE ? ESCAPE '\\'
                   OR COALESCE(national_id, '') LIKE ? ESCAPE '\\'
                ORDER BY
                  CASE
                    WHEN student_id = ? THEN 0
                    WHEN student_id LIKE ? ESCAPE '\\' THEN 1
                    ELSE 2
                  END,
                  student_id ASC
                LIMIT ?
            """
            args = [raw_q, like_prefix, like_any, like_any, like_any, like_any, like_raw, raw_q, like_prefix, lim]
        else:
            sql = f"""
                SELECT {cols}
                FROM student_master
                WHERE student_id = ?
                   OR student_id LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(full_name, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(email, '')) LIKE ? ESCAPE '\\'
                   OR COALESCE(national_id, '') LIKE ? ESCAPE '\\'
                ORDER BY
                  CASE
                    WHEN student_id = ? THEN 0
                    WHEN student_id LIKE ? ESCAPE '\\' THEN 1
                    ELSE 2
                  END,
                  student_id ASC
                LIMIT ?
            """
            args = [raw_q, like_prefix, like_any, like_any, like_raw, raw_q, like_prefix, lim]
        return sql, args

    rows, ok = _run_student_master_select(_build_search)
    if not ok or not rows:
        return []

    results: list[FawryStudent] = []
    now_done = time.monotonic()
    with _CACHE_LOCK:
        dir_fresh = _is_dir_cache_fresh_unlocked(now_done)
        for row in rows:
            fs = _row_to_fawry_student(row)
            if fs:
                results.append(fs)
                _ROW_CACHE[fs.student_id] = (now_done, fs)
                if dir_fresh:
                    _STUDENT_CACHE["data"][fs.student_id] = fs
    return results


def _opt_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _execute_student_master_write(full_sql: str, full_args: list[Any], core_sql: str, core_args: list[Any]) -> None:
    global _OPTIONAL_COLS_SUPPORTED
    backend = get_auth_store()._backend
    with _CACHE_LOCK:
        include_opt = _OPTIONAL_COLS_SUPPORTED
    if include_opt:
        try:
            backend.execute_write(full_sql, full_args)
            return
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            with _CACHE_LOCK:
                _OPTIONAL_COLS_SUPPORTED = False
    backend.execute_write(core_sql, core_args)


# Identity columns A/R may change in student_master (the shared source of truth).
STUDENT_MASTER_EDITABLE = (
    "full_name", "arabic_name", "national_id", "email", "personal_email",
    "mobile", "guardian_name", "guardian_mobile", "college", "program",
)
_OPTIONAL_MASTER_COLS = {"arabic_name", "personal_email", "guardian_name", "guardian_mobile"}


def update_student_master_fields(student_id: int, changes: dict[str, Optional[str]], source: str = "Finance A/R") -> bool:
    """Write exactly these student_master columns for one student; None or "" clears a
    column. Other columns are left alone. Creates the row if it does not exist yet.
    Returns True when something was written."""
    clean: dict[str, Optional[str]] = {}
    for col, val in (changes or {}).items():
        if col not in STUDENT_MASTER_EDITABLE:
            raise ValueError(f"student_master column not editable: {col}")
        clean[col] = _opt_str(val)
    if not clean:
        return False
    if clean.get("full_name") is None and "full_name" in clean:
        clean.pop("full_name")  # a student always keeps a name
    if not clean:
        return False

    sid_str = str(int(student_id))
    backend = get_auth_store()._backend
    exists = backend.query("SELECT 1 AS x FROM student_master WHERE student_id = ? LIMIT 1", [sid_str])
    if not exists:
        upsert_student_master(
            student_id=int(student_id),
            full_name=clean.get("full_name") or f"Student {sid_str}",
            college=clean.get("college"), program=clean.get("program"),
            email=clean.get("email"), mobile=clean.get("mobile"),
            national_id=clean.get("national_id"), source=source,
            arabic_name=clean.get("arabic_name"), personal_email=clean.get("personal_email"),
            guardian_name=clean.get("guardian_name"), guardian_mobile=clean.get("guardian_mobile"),
        )
        return True

    def _sql(include_optional: bool) -> tuple[str, list[Any]]:
        cols = [c for c in clean if include_optional or c not in _OPTIONAL_MASTER_COLS]
        sets = ", ".join(f"{c} = ?" for c in cols)
        args: list[Any] = [clean[c] for c in cols]
        sets = f"{sets}, updated_at = ?" if sets else "updated_at = ?"
        args += [_utc_now_str(), sid_str]
        return f"UPDATE student_master SET {sets} WHERE student_id = ?", args

    full_sql, full_args = _sql(True)
    core_sql, core_args = _sql(False)
    _execute_student_master_write(full_sql, full_args, core_sql, core_args)
    invalidate_student_cache()
    return True


def upsert_student_master(
    student_id: int,
    full_name: str,
    college: Optional[str] = None,
    program: Optional[str] = None,
    email: Optional[str] = None,
    mobile: Optional[str] = None,
    national_id: Optional[str] = None,
    source: str = "Finance A/R",
    only_if_missing: bool = False,
    arabic_name: Optional[str] = None,
    personal_email: Optional[str] = None,
    guardian_name: Optional[str] = None,
    guardian_mobile: Optional[str] = None,
) -> None:
    sid_str = str(int(student_id))
    now_str = _utc_now_str()
    clean_name = str(full_name or "").strip() or f"Student {sid_str}"
    clean_college = _normalize_college(college)
    clean_program = _opt_str(program)
    clean_email = _opt_str(email)
    clean_mobile = _opt_str(mobile)
    clean_nid = _opt_str(national_id)
    clean_arabic = _opt_str(arabic_name)
    clean_personal_email = _opt_str(personal_email)
    clean_guardian_name = _opt_str(guardian_name)
    clean_guardian_mobile = _opt_str(guardian_mobile)

    core_args = [sid_str, clean_name, clean_nid, clean_email, clean_mobile, clean_college, clean_program, source, now_str]
    full_args = [
        sid_str, clean_name, clean_arabic, clean_nid, clean_email, clean_personal_email,
        clean_mobile, clean_guardian_name, clean_guardian_mobile, clean_college, clean_program, source, now_str,
    ]
    if only_if_missing:
        full_sql = """
            INSERT INTO student_master
                (student_id, full_name, arabic_name, national_id, email, personal_email,
                 mobile, guardian_name, guardian_mobile, college, program, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(student_id) DO NOTHING
        """
        core_sql = """
            INSERT INTO student_master
                (student_id, full_name, national_id, email, mobile, college, program, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(student_id) DO NOTHING
        """
    else:
        full_sql = """
            INSERT INTO student_master
                (student_id, full_name, arabic_name, national_id, email, personal_email,
                 mobile, guardian_name, guardian_mobile, college, program, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(student_id) DO UPDATE SET
                full_name = COALESCE(NULLIF(excluded.full_name, ''), student_master.full_name),
                arabic_name = COALESCE(NULLIF(excluded.arabic_name, ''), student_master.arabic_name),
                college = COALESCE(NULLIF(excluded.college, ''), student_master.college),
                program = COALESCE(excluded.program, student_master.program),
                email = COALESCE(excluded.email, student_master.email),
                personal_email = COALESCE(NULLIF(excluded.personal_email, ''), student_master.personal_email),
                mobile = COALESCE(excluded.mobile, student_master.mobile),
                guardian_name = COALESCE(NULLIF(excluded.guardian_name, ''), student_master.guardian_name),
                guardian_mobile = COALESCE(NULLIF(excluded.guardian_mobile, ''), student_master.guardian_mobile),
                national_id = COALESCE(excluded.national_id, student_master.national_id),
                updated_at = excluded.updated_at
        """
        core_sql = """
            INSERT INTO student_master
                (student_id, full_name, national_id, email, mobile, college, program, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(student_id) DO UPDATE SET
                full_name = COALESCE(NULLIF(excluded.full_name, ''), student_master.full_name),
                college = COALESCE(NULLIF(excluded.college, ''), student_master.college),
                program = COALESCE(excluded.program, student_master.program),
                email = COALESCE(excluded.email, student_master.email),
                mobile = COALESCE(excluded.mobile, student_master.mobile),
                national_id = COALESCE(excluded.national_id, student_master.national_id),
                updated_at = excluded.updated_at
        """

    _execute_student_master_write(full_sql, full_args, core_sql, core_args)
    invalidate_student_cache()


def insert_student_master_strict_many(rows: list[dict[str, Any]], source: str = "Finance A/R") -> set[int]:
    """Batch form of insert_student_master_strict: one multi-row insert per 100
    students instead of one request each. Existing rows are never touched; the
    returned set holds the IDs that were actually inserted, so any ID missing
    from it already existed (a duplicate)."""
    global _OPTIONAL_COLS_SUPPORTED
    if not rows:
        return set()
    backend = get_auth_store()._backend
    now_str = _utc_now_str()

    def _run_insert(include_opt: bool) -> set[int]:
        values = []
        for r in rows:
            sid_str = str(int(r["student_id"]))
            if include_opt:
                values.append([
                    sid_str,
                    str(r.get("full_name") or "").strip() or f"Student {sid_str}",
                    _opt_str(r.get("arabic_name")),
                    _opt_str(r.get("national_id")),
                    _opt_str(r.get("email")),
                    _opt_str(r.get("personal_email")),
                    _opt_str(r.get("mobile")),
                    _opt_str(r.get("guardian_name")),
                    _opt_str(r.get("guardian_mobile")),
                    _normalize_college(r.get("college")),
                    _opt_str(r.get("program")),
                    source,
                    now_str,
                ])
            else:
                values.append([
                    sid_str,
                    str(r.get("full_name") or "").strip() or f"Student {sid_str}",
                    _opt_str(r.get("national_id")),
                    _opt_str(r.get("email")),
                    _opt_str(r.get("mobile")),
                    _normalize_college(r.get("college")),
                    _opt_str(r.get("program")),
                    source,
                    now_str,
                ])
        col_list = (
            "(student_id, full_name, arabic_name, national_id, email, personal_email, mobile, guardian_name, guardian_mobile, college, program, source, updated_at)"
            if include_opt
            else "(student_id, full_name, national_id, email, mobile, college, program, source, updated_at)"
        )
        tuple_ph = "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)" if include_opt else "(?, ?, ?, ?, ?, ?, ?, ?, ?)"
        out_set: set[int] = set()
        chunk_size = 70 if include_opt else 100
        for i in range(0, len(values), chunk_size):
            chunk = values[i : i + chunk_size]
            sql = (
                f"INSERT OR IGNORE INTO student_master {col_list} VALUES "
                + ", ".join(tuple_ph for _ in chunk)
                + " RETURNING student_id"
            )
            out_rows, _ = backend.execute_write(sql, [v for row in chunk for v in row])
            out_set.update(int(str(r.get("student_id"))) for r in out_rows if r.get("student_id") is not None)
        return out_set

    with _CACHE_LOCK:
        include_opt = _OPTIONAL_COLS_SUPPORTED
    if include_opt:
        try:
            inserted = _run_insert(True)
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            with _CACHE_LOCK:
                _OPTIONAL_COLS_SUPPORTED = False
            inserted = _run_insert(False)
    else:
        inserted = _run_insert(False)
    if inserted:
        invalidate_student_cache()
    return inserted


def insert_student_master_strict(
    student_id: int,
    full_name: str,
    college: Optional[str] = None,
    program: Optional[str] = None,
    email: Optional[str] = None,
    mobile: Optional[str] = None,
    national_id: Optional[str] = None,
    source: str = "Finance A/R",
    arabic_name: Optional[str] = None,
    personal_email: Optional[str] = None,
    guardian_name: Optional[str] = None,
    guardian_mobile: Optional[str] = None,
) -> bool:
    """
    Strictly insert a brand-new row into student_master.
    Returns False (without modifying the existing row) if student_id already exists.
    """
    sid_str = str(int(student_id))
    now_str = _utc_now_str()
    clean_name = str(full_name or "").strip() or f"Student {sid_str}"
    clean_college = _normalize_college(college)
    clean_program = _opt_str(program)
    clean_email = _opt_str(email)
    clean_mobile = _opt_str(mobile)
    clean_nid = _opt_str(national_id)
    clean_arabic = _opt_str(arabic_name)
    clean_personal_email = _opt_str(personal_email)
    clean_guardian_name = _opt_str(guardian_name)
    clean_guardian_mobile = _opt_str(guardian_mobile)

    full_sql = """
        INSERT INTO student_master
            (student_id, full_name, arabic_name, national_id, email, personal_email,
             mobile, guardian_name, guardian_mobile, college, program, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    core_sql = """
        INSERT INTO student_master
            (student_id, full_name, national_id, email, mobile, college, program, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    full_args = [
        sid_str, clean_name, clean_arabic, clean_nid, clean_email, clean_personal_email,
        clean_mobile, clean_guardian_name, clean_guardian_mobile, clean_college, clean_program, source, now_str,
    ]
    core_args = [sid_str, clean_name, clean_nid, clean_email, clean_mobile, clean_college, clean_program, source, now_str]
    try:
        _execute_student_master_write(full_sql, full_args, core_sql, core_args)
    except Exception as exc:
        err_lower = str(exc).lower()
        if "unique" in err_lower or "primary key" in err_lower or "constraint" in err_lower:
            return False
        raise
    invalidate_student_cache()
    return True


def bulk_upsert_student_master_missing(records: list[dict[str, Any]]) -> int:
    global _OPTIONAL_COLS_SUPPORTED
    if not records:
        return 0
    backend = get_auth_store()._backend
    now_str = _utc_now_str()
    full_sql = """
        INSERT INTO student_master
            (student_id, full_name, arabic_name, national_id, email, personal_email,
             mobile, guardian_name, guardian_mobile, college, program, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(student_id) DO NOTHING
    """
    core_sql = """
        INSERT INTO student_master
            (student_id, full_name, national_id, email, mobile, college, program, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(student_id) DO NOTHING
    """

    def _run_batch(include_opt: bool) -> int:
        total = 0
        for i in range(0, len(records), 100):
            chunk = records[i : i + 100]
            if include_opt:
                stmts = [
                    (
                        full_sql,
                        [
                            str(int(r["student_id"])),
                            str(r.get("full_name") or "").strip() or f"Student {r['student_id']}",
                            _opt_str(r.get("arabic_name")),
                            _opt_str(r.get("national_id")),
                            _opt_str(r.get("email")),
                            _opt_str(r.get("personal_email")),
                            _opt_str(r.get("mobile")),
                            _opt_str(r.get("guardian_name")),
                            _opt_str(r.get("guardian_mobile")),
                            _normalize_college(r.get("college")),
                            _opt_str(r.get("program")),
                            str(r.get("source") or "Finance A/R"),
                            now_str,
                        ],
                    )
                    for r in chunk
                ]
            else:
                stmts = [
                    (
                        core_sql,
                        [
                            str(int(r["student_id"])),
                            str(r.get("full_name") or "").strip() or f"Student {r['student_id']}",
                            _opt_str(r.get("national_id")),
                            _opt_str(r.get("email")),
                            _opt_str(r.get("mobile")),
                            _normalize_college(r.get("college")),
                            _opt_str(r.get("program")),
                            str(r.get("source") or "Finance A/R"),
                            now_str,
                        ],
                    )
                    for r in chunk
                ]
            results = backend.execute_batch_tx(stmts)
            total += sum(int(aff or 0) for _, aff in results)
        return total

    with _CACHE_LOCK:
        include_opt = _OPTIONAL_COLS_SUPPORTED
    if include_opt:
        try:
            inserted = _run_batch(True)
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            with _CACHE_LOCK:
                _OPTIONAL_COLS_SUPPORTED = False
            inserted = _run_batch(False)
    else:
        inserted = _run_batch(False)
    invalidate_student_cache()
    return inserted


def bulk_update_student_master(records: list[dict[str, Any]]) -> int:
    """
    Partially update existing rows in student_master using COALESCE so omitted/None
    fields remain untouched.
    """
    global _OPTIONAL_COLS_SUPPORTED
    if not records:
        return 0
    backend = get_auth_store()._backend
    now_str = _utc_now_str()
    full_sql = """
        UPDATE student_master SET
            full_name = COALESCE(?, full_name),
            arabic_name = COALESCE(?, arabic_name),
            national_id = COALESCE(?, national_id),
            email = COALESCE(?, email),
            personal_email = COALESCE(?, personal_email),
            mobile = COALESCE(?, mobile),
            guardian_name = COALESCE(?, guardian_name),
            guardian_mobile = COALESCE(?, guardian_mobile),
            college = COALESCE(?, college),
            program = COALESCE(?, program),
            updated_at = ?
        WHERE student_id = ?
    """
    core_sql = """
        UPDATE student_master SET
            full_name = COALESCE(?, full_name),
            national_id = COALESCE(?, national_id),
            email = COALESCE(?, email),
            mobile = COALESCE(?, mobile),
            college = COALESCE(?, college),
            program = COALESCE(?, program),
            updated_at = ?
        WHERE student_id = ?
    """

    def _run_upd(include_opt: bool) -> int:
        total = 0
        for i in range(0, len(records), 100):
            chunk = records[i : i + 100]
            if include_opt:
                stmts = [
                    (
                        full_sql,
                        [
                            _opt_str(r.get("full_name")),
                            _opt_str(r.get("arabic_name")),
                            _opt_str(r.get("national_id")),
                            _opt_str(r.get("email")),
                            _opt_str(r.get("personal_email")),
                            _opt_str(r.get("mobile")),
                            _opt_str(r.get("guardian_name")),
                            _opt_str(r.get("guardian_mobile")),
                            _normalize_college(r.get("college")) if r.get("college") else None,
                            _opt_str(r.get("program")),
                            now_str,
                            str(int(r["student_id"])),
                        ],
                    )
                    for r in chunk
                ]
            else:
                stmts = [
                    (
                        core_sql,
                        [
                            _opt_str(r.get("full_name")),
                            _opt_str(r.get("national_id")),
                            _opt_str(r.get("email")),
                            _opt_str(r.get("mobile")),
                            _normalize_college(r.get("college")) if r.get("college") else None,
                            _opt_str(r.get("program")),
                            now_str,
                            str(int(r["student_id"])),
                        ],
                    )
                    for r in chunk
                ]
            results = backend.execute_batch_tx(stmts)
            total += sum(int(aff or 0) for _, aff in results)
        return total

    with _CACHE_LOCK:
        include_opt = _OPTIONAL_COLS_SUPPORTED
    if include_opt:
        try:
            updated = _run_upd(True)
        except Exception as exc:
            if not _is_missing_column_error(exc):
                raise
            with _CACHE_LOCK:
                _OPTIONAL_COLS_SUPPORTED = False
            updated = _run_upd(False)
    else:
        updated = _run_upd(False)
    invalidate_student_cache()
    return updated


def merge_student_view(
    student_id: int,
    local_student: Any = None,
    fawry_dir: Optional[dict[int, FawryStudent]] = None,
) -> dict[str, Any]:
    sid = int(student_id)
    fs = fawry_dir.get(sid) if fawry_dir is not None else get_student(sid)
    ls = local_student

    def _pick(fawry_val: Optional[str], local_val: Optional[str]) -> Optional[str]:
        if fawry_val is not None and str(fawry_val).strip():
            return str(fawry_val).strip()
        if local_val is not None and str(local_val).strip():
            return str(local_val).strip()
        return None

    bd = getattr(ls, "birth_date", None) if ls is not None else None
    if hasattr(bd, "isoformat"):
        bd = bd.isoformat()

    from helpers import infer_admit_year_from_student_id, infer_student_level
    local_admit = getattr(ls, "admit_year", None) if ls is not None else None
    if not local_admit or int(local_admit or 0) <= 0:
        inferred_admit = infer_admit_year_from_student_id(sid)
    else:
        inferred_admit = int(local_admit)

    eff_program = _pick(fs.program if fs else None, getattr(ls, "program", None) if ls else None)
    eff_level = infer_student_level(getattr(ls, "level", None) if ls else None, program=eff_program)

    return {
        "id": sid,
        "name": _pick(fs.full_name if fs else None, getattr(ls, "name", None) if ls else None) or f"Student {sid}",
        "level": eff_level,
        "college": _pick(fs.college if fs else None, getattr(ls, "college", None) if ls else None),
        "program": eff_program,
        "email": _pick(fs.email if fs else None, getattr(ls, "email", None) if ls else None),
        "mobile": _pick(fs.mobile if fs else None, getattr(ls, "mobile", None) if ls else None),
        "national_id": _pick(fs.national_id if fs else None, getattr(ls, "national_id", None) if ls else None),
        "nationality": getattr(ls, "nationality", None) if ls is not None else None,
        "admit_year": inferred_admit,
        "birth_date": bd,
        "price_per_hr": float(getattr(ls, "price_per_hr", 0.0) or 0.0) if ls is not None else 0.0,
        "financial_dimension": getattr(ls, "financial_dimension", None) if ls is not None else None,
        "is_sponsored": bool(getattr(ls, "is_sponsored", False)) if ls is not None else False,
        "sponsor_name": getattr(ls, "sponsor_name", None) if ls is not None else None,
        "sibling_id": getattr(ls, "sibling_id", None) if ls is not None else None,
        "general_notes": getattr(ls, "general_notes", None) if ls is not None else None,
        # Fawry Query master extras
        "arabic_name": _pick(fs.arabic_name if fs else None, getattr(ls, "arabic_name", None) if ls else None),
        "personal_email": _pick(fs.personal_email if fs else None, getattr(ls, "personal_email", None) if ls else None),
        "guardian_name": _pick(fs.guardian_name if fs else None, getattr(ls, "guardian_name", None) if ls else None),
        "guardian_mobile": _pick(fs.guardian_mobile if fs else None, getattr(ls, "guardian_mobile", None) if ls else None),
        "identity_source": "fawry_master" if fs else "local_ar",
    }


def ensure_ar_student_stub(db: Session, student_id: int, default_price: float = 0.0):
    """Return local Finance A/R Student row, auto-creating a billing-only stub if student exists in Fawry."""
    from helpers import infer_admit_year_from_student_id, infer_student_level
    from models import Student

    sid = int(student_id)
    inferred_admit = infer_admit_year_from_student_id(sid)
    local = db.get(Student, sid)
    if local is not None:
        if (local.admit_year is None or int(local.admit_year or 0) <= 0) and inferred_admit is not None:
            local.admit_year = inferred_admit
        return local

    fs = get_student(sid)
    if fs is None:
        return None

    inferred_lvl = infer_student_level(None, program=fs.program)
    stub = Student(id=sid, level=inferred_lvl, price_per_hr=default_price, admit_year=inferred_admit)
    db.add(stub)
    db.flush()
    return stub



def ensure_ar_student_stubs(db: Session, student_ids: Iterable[int], default_price: float = 0.0) -> set[int]:
    """Batch form of ensure_ar_student_stub for postings that touch many students.

    One A/R read for the whole set, one Fawry read for the ones A/R doesn't have,
    and one multi-row insert for their billing stubs (instead of two reads per
    student). Returns the IDs that now exist in A/R."""
    from helpers import bulk_insert_student_stubs, infer_admit_year_from_student_id, infer_student_level
    from models import Student

    ids = sorted({int(s) for s in student_ids if s is not None})
    if not ids:
        return set()
    present: set[int] = set()
    for i in range(0, len(ids), 500):
        for local in db.query(Student).filter(Student.id.in_(ids[i:i + 500])).all():
            present.add(local.id)
            inferred = infer_admit_year_from_student_id(local.id)
            if (local.admit_year is None or int(local.admit_year or 0) <= 0) and inferred is not None:
                local.admit_year = inferred

    missing = [sid for sid in ids if sid not in present]
    if missing:
        found = get_students_by_ids(missing)
        stub_rows = [
            {
                "id": sid,
                "level": infer_student_level(None, program=found[sid].program),
                "price_per_hr": default_price,
                "admit_year": infer_admit_year_from_student_id(sid),
            }
            for sid in missing
            if sid in found
        ]
        if stub_rows:
            bulk_insert_student_stubs(db, stub_rows)
            present.update(r["id"] for r in stub_rows)
    return present

# ── Shared Accounting Period Locks ───────────────────────────────────────────

def get_closed_periods() -> list[dict[str, Any]]:
    store = get_auth_store()
    now = time.monotonic()
    if store.is_remote_turso:
        with _CACHE_LOCK:
            ts = float(_CLOSED_PERIODS_CACHE["ts"] or 0.0)
            if ts and (now - ts) < _CLOSED_PERIODS_TTL_SECONDS:
                return [dict(r) for r in _CLOSED_PERIODS_CACHE["rows"]]

    backend = store._backend
    try:
        rows = backend.query(
            """
            SELECT period_month, is_closed, closed_by, closed_at, notes
            FROM closed_periods
            WHERE is_closed = 1
            ORDER BY period_month DESC
            """
        )
        out = [
            {
                "period_month": str(r["period_month"]),
                "closed_by": r.get("closed_by"),
                "closed_at": r.get("closed_at"),
                "notes": r.get("notes"),
            }
            for r in rows
        ]
        if store.is_remote_turso:
            with _CACHE_LOCK:
                _CLOSED_PERIODS_CACHE["ts"] = time.monotonic()
                _CLOSED_PERIODS_CACHE["rows"] = [dict(r) for r in out]
        return out
    except Exception as exc:
        if _is_missing_table_error(exc):
            return []
        logger.warning("Failed reading closed_periods: %s", exc)
        return []


def _extract_period_month(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m")
    if isinstance(val, date):
        return val.strftime("%Y-%m")
    s = str(val).strip()[:7]
    if _YYYY_MM_RE.match(s):
        return s
    return None


def assert_periods_unlocked(dates: Iterable[Any]) -> None:
    months = sorted({m for d in dates if (m := _extract_period_month(d))})
    if not months:
        return

    store = get_auth_store()
    if store.is_remote_turso:
        now = time.monotonic()
        with _CACHE_LOCK:
            ts = float(_CLOSED_PERIODS_CACHE["ts"] or 0.0)
            if ts and (now - ts) < _CLOSED_PERIODS_TTL_SECONDS:
                cached_set = {str(r["period_month"]) for r in _CLOSED_PERIODS_CACHE["rows"]}
                locked_cached = sorted(cached_set & set(months))
                if locked_cached:
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            f"Accounting period {', '.join(locked_cached)} is closed in Fawry Query. "
                            "Reopen the period in Fawry Query Admin before posting or modifying transactions."
                        ),
                    )
                return

    backend = store._backend
    placeholders = ", ".join("?" for _ in months)
    try:
        rows = backend.query(
            f"SELECT period_month FROM closed_periods WHERE is_closed = 1 AND period_month IN ({placeholders})",
            months,
        )
    except Exception as exc:
        if _is_missing_table_error(exc):
            return
        raise

    if rows:
        locked = ", ".join(sorted(str(r["period_month"]) for r in rows))
        raise HTTPException(
            status_code=403,
            detail=(
                f"Accounting period {locked} is closed in Fawry Query. "
                "Reopen the period in Fawry Query Admin before posting or modifying transactions."
            ),
        )


# ── Fawry Query Live Payment Reads ───────────────────────────────────────────

_FAWRY_PAYMENT_COLS = """
    id, reference_number, payment_date, student_id, total_amount, net_amount,
    item_name, item_price, mapping, second_mapping, bank, is_settled,
    erp_batch_number, student_level
"""


def _dedupe_fawry_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_ids: set[int] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        rid = r.get("id")
        if rid is not None:
            key = int(rid)
            if key in seen_ids:
                continue
            seen_ids.add(key)
        out.append(r)
    return out


def fetch_fawry_payments(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    settled_only: bool = True,
    mapping: Optional[str] = "Tuition",
    limit: int = 500,
    refs: Optional[list[str]] = None,
    student_ids: Optional[list[str]] = None,
    search: Optional[str] = None,
    bank: Optional[str] = None,
    item_name: Optional[str] = None,
    min_amount: Optional[float] = None,
    max_amount: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Valid paid Fawry payments (active + archived) matching every given filter (AND).

    refs / student_ids are exact-match lists; search, bank and item_name are
    case-insensitive "contains" matches; amounts compare item_price (or
    total_amount when there is no item price)."""
    store = get_auth_store()
    clauses = [
        "COALESCE(id_status, '') = 'Valid'",
        "UPPER(COALESCE(payment_status, 'PAID')) = 'PAID'",
        "student_id IS NOT NULL",
        "student_id != ''",
    ]
    args: list[Any] = []
    if settled_only:
        clauses.append("COALESCE(is_settled, 0) = 1")
    if mapping and mapping.strip().lower() != "all":
        clauses.append("LOWER(TRIM(COALESCE(mapping, ''))) = LOWER(?)")
        args.append(mapping.strip())
    if start_date:
        clauses.append("payment_date >= ?")
        args.append(start_date[:10])
    if end_date:
        clauses.append("payment_date <= ?")
        args.append(f"{end_date[:10]}\uffff")
    ref_list = list(dict.fromkeys(str(r).strip() for r in (refs or []) if str(r).strip()))[:2000]
    if ref_list:
        clauses.append(f"reference_number IN ({', '.join('?' for _ in ref_list)})")
        args.extend(ref_list)
    sid_list = _expand_student_ids(student_ids or [])[:2000]
    if sid_list:
        clauses.append(f"student_id IN ({', '.join('?' for _ in sid_list)})")
        args.extend(sid_list)
    if search and search.strip():
        like = f"%{search.strip().lower()}%"
        clauses.append(
            "(LOWER(COALESCE(reference_number, '')) LIKE ? OR LOWER(COALESCE(student_id, '')) LIKE ?"
            " OR LOWER(COALESCE(customer_mobile, '')) LIKE ? OR LOWER(COALESCE(item_name, '')) LIKE ?"
            " OR LOWER(COALESCE(mapping, '')) LIKE ? OR LOWER(COALESCE(second_mapping, '')) LIKE ?)"
        )
        args.extend([like] * 6)
    if bank and bank.strip():
        clauses.append("LOWER(COALESCE(bank, '')) LIKE ?")
        args.append(f"%{bank.strip().lower()}%")
    if item_name and item_name.strip():
        clauses.append("LOWER(COALESCE(item_name, '')) LIKE ?")
        args.append(f"%{item_name.strip().lower()}%")
    if min_amount is not None:
        clauses.append("COALESCE(item_price, total_amount, 0) >= ?")
        args.append(float(min_amount))
    if max_amount is not None:
        clauses.append("COALESCE(item_price, total_amount, 0) <= ?")
        args.append(float(max_amount))

    safe_limit = max(1, min(int(limit), 2000))
    args_with_lim = [*args, safe_limit]
    where_sql = " AND ".join(clauses)
    active_sql = f"""
        SELECT {_FAWRY_PAYMENT_COLS}
        FROM transactions
        WHERE {where_sql}
        ORDER BY payment_date DESC, id DESC
        LIMIT ?
    """
    include_archive = has_transactions_archive_table()
    stmts: list[tuple[str, Optional[list[Any]]]] = [(active_sql, args_with_lim)]
    if include_archive:
        arch_sql = f"""
            SELECT {_FAWRY_PAYMENT_COLS}
            FROM transactions_archive
            WHERE {where_sql}
            ORDER BY payment_date DESC, id DESC
            LIMIT ?
        """
        stmts.append((arch_sql, args_with_lim))

    try:
        res_sets = store.query_many(stmts)
    except Exception as exc:
        if _is_missing_table_error(exc):
            return []
        raise

    if len(res_sets) == 1:
        return res_sets[0]
    combined = _dedupe_fawry_rows([*res_sets[0], *res_sets[1]])
    combined.sort(key=lambda r: (str(r.get("payment_date") or ""), int(r.get("id") or 0)), reverse=True)
    return combined[:safe_limit]


def fetch_fawry_payments_by_refs(refs: list[str]) -> list[dict[str, Any]]:
    unique_refs = list(dict.fromkeys(str(r).strip() for r in refs if str(r).strip()))
    if not unique_refs:
        return []
    store = get_auth_store()
    include_archive = has_transactions_archive_table()

    def _fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in chunk)

        def _run_ref_expr(ref_expr: str, targets: list[str]) -> list[dict[str, Any]]:
            ph = ", ".join("?" for _ in targets)
            base_where = f"""
                WHERE {ref_expr} IN ({ph})
                  AND COALESCE(id_status, '') = 'Valid'
                  AND UPPER(COALESCE(payment_status, 'PAID')) = 'PAID'
                ORDER BY id
            """
            stmts: list[tuple[str, Optional[list[Any]]]] = [
                (f"SELECT {_FAWRY_PAYMENT_COLS} FROM transactions {base_where}", targets)
            ]
            if include_archive:
                stmts.append((f"SELECT {_FAWRY_PAYMENT_COLS} FROM transactions_archive {base_where}", targets))
            try:
                res_sets = store.query_many(stmts)
            except Exception as exc:
                if _is_missing_table_error(exc):
                    return []
                raise
            return res_sets[0] if len(res_sets) == 1 else _dedupe_fawry_rows([*res_sets[0], *res_sets[1]])

        exact_rows = _run_ref_expr("reference_number", chunk)
        matched_refs = {str(r.get("reference_number") or "").strip() for r in exact_rows}
        missing = [r for r in chunk if r not in matched_refs]
        if missing:
            # Handle legacy un-trimmed rows only for refs that missed exact indexed lookup.
            trim_rows = _run_ref_expr("TRIM(reference_number)", missing)
            if trim_rows:
                return _dedupe_fawry_rows([*exact_rows, *trim_rows])
        return exact_rows

    return _run_chunks(_fetch_chunk, unique_refs)


def fetch_valid_fawry_refs(refs: list[str]) -> set[str]:
    """Which of these link references still have a valid, paid row: in Fawry
    (active or archive), or for "BM:..." references, a BM deposit still matched to a student."""
    fawry_refs, bm_refs = split_link_refs(refs)
    valid_bm = {
        bm_link_ref(r.get("reference_number"))
        for r in fetch_bm_deposits_by_refs(bm_refs)
    } if bm_refs else set()
    unique_refs = list(dict.fromkeys(fawry_refs))
    if not unique_refs:
        return valid_bm
    store = get_auth_store()
    include_archive = has_transactions_archive_table()

    def _fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in chunk)
        where_sql = f"""
            WHERE reference_number IN ({placeholders})
              AND COALESCE(id_status, '') = 'Valid'
              AND UPPER(COALESCE(payment_status, 'PAID')) = 'PAID'
        """
        stmts: list[tuple[str, Optional[list[Any]]]] = [
            (f"SELECT DISTINCT reference_number FROM transactions {where_sql}", chunk)
        ]
        if include_archive:
            stmts.append((f"SELECT DISTINCT reference_number FROM transactions_archive {where_sql}", chunk))
        try:
            res_sets = store.query_many(stmts)
        except Exception as exc:
            if _is_missing_table_error(exc):
                return []
            raise
        return [row for rs in res_sets for row in rs]

    return valid_bm | {str(r.get("reference_number") or "").strip() for r in _run_chunks(_fetch_chunk, unique_refs)}


def fetch_fawry_ref_statuses(refs: list[str]) -> dict[str, str]:
    """Fawry's own status for each reference (active + archive), whatever it is, e.g.
    "Invalid / PAID" or "Valid / REVERSED". References Fawry no longer has are
    left out. "BM:..." references report the BM deposit's matching status."""
    fawry_refs, bm_refs = split_link_refs(refs)
    bm_statuses = {
        bm_link_ref(r.get("reference_number")): f"BM deposit: {r.get('id_status') or 'Not matched'}"
        for r in fetch_bm_deposits_by_refs(bm_refs, valid_only=False)
    } if bm_refs else {}
    unique_refs = list(dict.fromkeys(fawry_refs))
    if not unique_refs:
        return bm_statuses
    store = get_auth_store()
    include_archive = has_transactions_archive_table()

    def _fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in chunk)
        where_sql = f"WHERE reference_number IN ({placeholders}) ORDER BY id"
        stmts: list[tuple[str, Optional[list[Any]]]] = [
            (f"SELECT reference_number, id_status, payment_status FROM transactions {where_sql}", chunk)
        ]
        if include_archive:
            stmts.append((f"SELECT reference_number, id_status, payment_status FROM transactions_archive {where_sql}", chunk))
        try:
            res_sets = store.query_many(stmts)
        except Exception as exc:
            if _is_missing_table_error(exc):
                return []
            raise
        return [row for rs in res_sets for row in rs]

    statuses: dict[str, list[str]] = {}
    for row in _run_chunks(_fetch_chunk, unique_refs):
        ref = str(row.get("reference_number") or "").strip()
        label = f"{row.get('id_status') or 'No status'} / {row.get('payment_status') or 'PAID'}"
        bucket = statuses.setdefault(ref, [])
        if label not in bucket:
            bucket.append(label)
    return {**{ref: ", ".join(labels) for ref, labels in statuses.items()}, **bm_statuses}


def search_bm_payment_refs(needle: str, limit: int = 500) -> list[str]:
    """BM link refs ("BM:...") of valid deposits matching bank name, reference, or description."""
    q = str(needle or "").strip().lower()
    if not q:
        return []
    safe_limit = max(1, min(int(limit), 2000))
    if q in BM_BANK.lower() or q == "bm":
        sql = """
            SELECT reference_number
            FROM foreign_transactions
            WHERE COALESCE(id_status, '') = 'Valid'
              AND COALESCE(amount, 0) > 0
            ORDER BY id DESC
            LIMIT ?
        """
        rows = _bm_query(sql, [safe_limit])
        return [bm_link_ref(r.get("reference_number")) for r in rows if r.get("reference_number")]

    q_no_prefix = q[len(BM_REF_PREFIX.lower()):] if q.startswith(BM_REF_PREFIX.lower()) else q
    like = f"%{q}%"
    like_ref = f"%{q_no_prefix}%"
    sql = """
        SELECT reference_number
        FROM foreign_transactions
        WHERE COALESCE(id_status, '') = 'Valid'
          AND COALESCE(amount, 0) > 0
          AND (
              LOWER(COALESCE(reference_number, '')) LIKE ?
              OR LOWER(COALESCE(transaction_ref, '')) LIKE ?
              OR LOWER(COALESCE(deposit_method, '')) LIKE ?
              OR LOWER(COALESCE(description, '')) LIKE ?
              OR LOWER(COALESCE(matched_student_name, '')) LIKE ?
              OR LOWER(COALESCE(extracted_name, '')) LIKE ?
          )
        ORDER BY id DESC
        LIMIT ?
    """
    rows = _bm_query(sql, [like_ref, like, like, like, like, like, safe_limit])
    return [bm_link_ref(r.get("reference_number")) for r in rows if r.get("reference_number")]


def search_fawry_payment_refs(needle: str, limit: int = 500) -> list[str]:
    """Reference numbers of valid paid Fawry/BM payments (active + archive) whose bank,
    reference or item name contains `needle` (used for statement bank/description searches)."""
    q = str(needle or "").strip()
    if not q:
        return []
    like = f"%{q.lower()}%"
    safe_limit = max(1, min(int(limit), 2000))
    store = get_auth_store()
    where_sql = """
        WHERE COALESCE(id_status, '') = 'Valid'
          AND UPPER(COALESCE(payment_status, 'PAID')) = 'PAID'
          AND (
              LOWER(COALESCE(bank, '')) LIKE ?
              OR LOWER(COALESCE(reference_number, '')) LIKE ?
              OR LOWER(COALESCE(item_name, '')) LIKE ?
          )
        LIMIT ?
    """
    stmts: list[tuple[str, Optional[list[Any]]]] = [
        (f"SELECT reference_number FROM transactions {where_sql}", [like, like, like, safe_limit])
    ]
    if has_transactions_archive_table():
        stmts.append((f"SELECT reference_number FROM transactions_archive {where_sql}", [like, like, like, safe_limit]))
    try:
        res_sets = store.query_many(stmts)
        rows = [row for rs in res_sets for row in rs]
    except Exception as exc:
        if not _is_missing_table_error(exc):
            raise
        rows = []
    fawry_hits = [str(r.get("reference_number") or "").strip() for r in rows if r.get("reference_number")]
    bm_hits = search_bm_payment_refs(q, limit=safe_limit)
    return list(dict.fromkeys(fawry_hits + bm_hits))



# ---------------------------------------------------------------------------
# Banque Misr (BM) USD deposits: `foreign_transactions` in the Student Payments
# Database. A/R links them like Fawry payments, with the link reference stored
# as "BM:<reference_number>" so the two sources never collide.
# ---------------------------------------------------------------------------
BM_REF_PREFIX = "BM:"
BM_BANK = "Banque Misr"
_BM_DATE = "COALESCE(NULLIF(TRIM(value_date), ''), transaction_date)"
_BM_COLS = f"""
    id, reference_number, transaction_ref, {_BM_DATE} AS payment_date, amount, currency,
    student_id, student_level, extracted_name, matched_student_name, handler_name,
    deposit_method, description, id_status, erp_batch_number
"""


def is_bm_ref(ref: Any) -> bool:
    """True for an A/R link reference that points at a BM deposit ("BM:...")."""
    return str(ref or "").startswith(BM_REF_PREFIX)


def bm_link_ref(reference_number: Any) -> str:
    return f"{BM_REF_PREFIX}{str(reference_number or '').strip()}"


def split_link_refs(refs: Iterable[Any]) -> tuple[list[str], list[str]]:
    """(fawry_refs, bm_refs) with the "BM:" prefix removed from the BM ones."""
    fawry: list[str] = []
    bm: list[str] = []
    for r in refs:
        ref = str(r or "").strip()
        if not ref:
            continue
        if is_bm_ref(ref):
            bm.append(ref[len(BM_REF_PREFIX):])
        else:
            fawry.append(ref)
    return fawry, bm


def _bm_query(sql: str, args: list[Any]) -> list[dict[str, Any]]:
    try:
        return get_auth_store()._backend.query(sql, args)
    except Exception as exc:
        if _is_missing_table_error(exc):
            return []
        raise


def fetch_bm_deposits(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 500,
    refs: Optional[list[str]] = None,
    student_ids: Optional[list[str]] = None,
    search: Optional[str] = None,
    min_amount: Optional[float] = None,
    max_amount: Optional[float] = None,
) -> list[dict[str, Any]]:
    """BM deposits matching every filter, matched to a student or not (the caller
    decides what may be posted). Dates use the value date, else the transaction date."""
    clauses = ["COALESCE(amount, 0) > 0"]
    args: list[Any] = []
    if start_date:
        clauses.append(f"{_BM_DATE} >= ?")
        args.append(start_date[:10])
    if end_date:
        clauses.append(f"{_BM_DATE} <= ?")
        args.append(f"{end_date[:10]}\uffff")
    ref_list = list(dict.fromkeys(str(r).strip() for r in (refs or []) if str(r).strip()))[:2000]
    if ref_list:
        clauses.append(f"reference_number IN ({', '.join('?' for _ in ref_list)})")
        args.extend(ref_list)
    sid_list = _expand_student_ids(student_ids or [])[:2000]
    if sid_list:
        clauses.append(f"student_id IN ({', '.join('?' for _ in sid_list)})")
        args.extend(sid_list)
    if search and search.strip():
        like = f"%{search.strip().lower()}%"
        cols = ("reference_number", "transaction_ref", "student_id", "extracted_name",
                "matched_student_name", "handler_name", "description")
        clauses.append("(" + " OR ".join(f"LOWER(COALESCE({c}, '')) LIKE ?" for c in cols) + ")")
        args.extend([like] * len(cols))
    if min_amount is not None:
        clauses.append("COALESCE(amount, 0) >= ?")
        args.append(float(min_amount))
    if max_amount is not None:
        clauses.append("COALESCE(amount, 0) <= ?")
        args.append(float(max_amount))
    args.append(max(1, min(int(limit), 2000)))
    sql = f"""
        SELECT {_BM_COLS}
        FROM foreign_transactions
        WHERE {' AND '.join(clauses)}
        ORDER BY {_BM_DATE} DESC, id DESC
        LIMIT ?
    """
    return _bm_query(sql, args)


def fetch_bm_deposits_by_refs(refs: list[str], valid_only: bool = True) -> list[dict[str, Any]]:
    """BM deposits by reference number (without the "BM:" prefix). valid_only keeps
    the ones matched to a student (id_status 'Valid')."""
    unique_refs = list(dict.fromkeys(str(r).strip() for r in refs if str(r).strip()))
    if not unique_refs:
        return []
    status_clause = "AND COALESCE(id_status, '') = 'Valid'" if valid_only else ""

    def _fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
        sql_exact = f"""
            SELECT {_BM_COLS}
            FROM foreign_transactions
            WHERE reference_number IN ({', '.join('?' for _ in chunk)})
              AND COALESCE(amount, 0) > 0
              {status_clause}
            ORDER BY id
        """
        rows = _bm_query(sql_exact, chunk)
        found = {str(r.get("reference_number") or "").strip() for r in rows}
        missing = [r for r in chunk if r not in found]
        if missing:
            sql_trim = f"""
                SELECT {_BM_COLS}
                FROM foreign_transactions
                WHERE TRIM(reference_number) IN ({', '.join('?' for _ in missing)})
                  AND COALESCE(amount, 0) > 0
                  {status_clause}
                ORDER BY id
            """
            extra = _bm_query(sql_trim, missing)
            if extra:
                seen_ids = {int(r["id"]) for r in rows if r.get("id") is not None}
                rows.extend(r for r in extra if r.get("id") is None or int(r["id"]) not in seen_ids)
        return rows

    return _run_chunks(_fetch_chunk, unique_refs)


def bm_deposit_currency(row: dict[str, Any]) -> str:
    cur = str(row.get("currency") or "USD").strip().upper()
    return cur if len(cur) == 3 else "USD"


def init_local_fawry_tables_for_tests() -> None:
    """Create local Fawry tables in test SQLite DB (only when using a separate AUTH_DB_URL)."""
    store = get_auth_store()
    if store.is_remote_turso:
        return
    backend = store._backend
    ddl_stmts = [
        """
        CREATE TABLE IF NOT EXISTS student_master (
          student_id      TEXT PRIMARY KEY,
          full_name       TEXT,
          arabic_name     TEXT,
          national_id     TEXT,
          email           TEXT,
          personal_email  TEXT,
          mobile          TEXT,
          guardian_name   TEXT,
          guardian_mobile TEXT,
          college         TEXT,
          program         TEXT,
          source          TEXT,
          updated_at      TEXT DEFAULT (datetime('now'))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS closed_periods (
          period_month TEXT PRIMARY KEY,
          is_closed    INTEGER NOT NULL DEFAULT 0,
          closed_by    TEXT,
          closed_at    TEXT,
          reopened_by  TEXT,
          reopened_at  TEXT,
          notes        TEXT,
          updated_at   TEXT DEFAULT (datetime('now'))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS transactions (
          id                  INTEGER PRIMARY KEY AUTOINCREMENT,
          reference_number    TEXT NOT NULL,
          payment_date        TEXT,
          student_id          TEXT,
          customer_mobile     TEXT,
          total_amount        REAL,
          net_amount          REAL,
          payment_status      TEXT DEFAULT 'PAID',
          item_name           TEXT,
          item_price          REAL,
          mapping             TEXT,
          second_mapping      TEXT,
          bank                TEXT,
          check_column        TEXT,
          id_status           TEXT,
          erp_batch_number    TEXT,
          is_settled          INTEGER DEFAULT 0,
          student_level       TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS transactions_archive (
          id                  INTEGER PRIMARY KEY,
          reference_number    TEXT NOT NULL,
          payment_date        TEXT,
          student_id          TEXT,
          customer_mobile     TEXT,
          total_amount        REAL,
          net_amount          REAL,
          payment_status      TEXT DEFAULT 'PAID',
          item_name           TEXT,
          item_price          REAL,
          mapping             TEXT,
          second_mapping      TEXT,
          bank                TEXT,
          check_column        TEXT,
          id_status           TEXT,
          erp_batch_number    TEXT,
          is_settled          INTEGER DEFAULT 0,
          student_level       TEXT,
          archived_at         TEXT NOT NULL DEFAULT (datetime('now')),
          archived_by         TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS foreign_transactions (
          id                   INTEGER PRIMARY KEY AUTOINCREMENT,
          reference_number     TEXT UNIQUE NOT NULL,
          transaction_ref      TEXT,
          value_date           TEXT,
          transaction_date     TEXT,
          amount               REAL NOT NULL DEFAULT 0,
          currency             TEXT NOT NULL DEFAULT 'USD',
          student_id           TEXT,
          student_level        TEXT,
          extracted_name       TEXT,
          matched_student_name TEXT,
          handler_name         TEXT,
          deposit_method       TEXT DEFAULT 'Cash Deposit',
          description          TEXT,
          id_status            TEXT,
          erp_batch_number     TEXT
        )
        """,
    ]
    for ddl in ddl_stmts:
        backend.execute_write(ddl)
    invalidate_student_cache()
