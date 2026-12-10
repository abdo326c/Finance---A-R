# config.py
# ─────────────────────────────────────────────
# Centralized constants & environment config
# ─────────────────────────────────────────────
import os
import threading
import time
from functools import wraps

MAX_BULK_ROWS  = 25_000         # guard against huge uploads freezing the app
TIMEOUT_MIN    = 30             # session idle timeout in minutes
DB_URL = os.environ.get("DB_URL", "sqlite:///finance.db")
CONFIG_CACHE_TTL_S = 60          # other Cloud Run instances pick up admin edits within this window


def _ttl_cache(ttl_seconds: float):
    """Per-workspace TTL cache that expires so instances pick up admin edits.

    Exposes .cache_clear(workspace=None) like functools.lru_cache.
    """
    def decorator(fn):
        lock = threading.Lock()
        states: dict[str, dict] = {}

        @wraps(fn)
        def wrapper():
            from models import get_current_workspace
            ws = get_current_workspace()
            now = time.monotonic()
            with lock:
                state = states.get(ws)
                if state and state["set"] and now - state["at"] < ttl_seconds:
                    return state["value"]
            value = fn()
            with lock:
                states[ws] = {"value": value, "at": time.monotonic(), "set": True}
            return value

        def cache_clear(workspace=None):
            with lock:
                if workspace is None:
                    states.clear()
                else:
                    states.pop(str(workspace).strip().lower(), None)

        wrapper.cache_clear = cache_clear
        return wrapper
    return decorator


@_ttl_cache(CONFIG_CACHE_TTL_S)
def get_dynamic_configs():
    """
    Dynamically loads configuration lists from the database.
    If the database is not ready or the keys don't exist,
    it populates them with initial defaults and returns them.
    """
    from contextlib import contextmanager
    from models import get_db, SystemConfig
    
    defaults = {
        "VALID_TERMS": '["Fall", "Spring", "Summer"]',
        "VALID_STATUSES": '["Active", "Inactive", "Graduated", "Program Withdraw", "Semester Withdraw"]',
        "VALID_COLLEGES": '["ENG", "BBA", "IT_CS", "BIO_TECH", "MOT", "EEE", "EDU", "EXEC", "UNASSIGNED"]',
        "VALID_LEVELS": '["UG", "PG"]',
        "VALID_ROLES": '["admin", "accountant", "operator", "viewer"]',
        "DEFAULT_YEAR": "2026",
        "ACTIVE_ACADEMIC_YEAR": "2025/2026",
        "ACTIVE_TERM": "Spring",
    }
    
    configs = {}
    try:
        with contextmanager(get_db)() as db:
            for key, def_val in defaults.items():
                row = db.query(SystemConfig).filter_by(key=key).first()
                if not row:
                    row = SystemConfig(key=key, value=def_val)
                    db.add(row)
                    db.commit()
                configs[key] = row.value
    except Exception:
        configs = defaults
        
    import json
    
    def _parse_list(val):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
        return [x.strip() for x in str(val).split(",") if x.strip()]

    return {
        "VALID_TERMS": _parse_list(configs["VALID_TERMS"]),
        "VALID_STATUSES": _parse_list(configs["VALID_STATUSES"]),
        "VALID_COLLEGES": _parse_list(configs["VALID_COLLEGES"]),
        "VALID_LEVELS": _parse_list(configs["VALID_LEVELS"]),
        "VALID_ROLES": _parse_list(configs["VALID_ROLES"]),
        "DEFAULT_YEAR": int(configs["DEFAULT_YEAR"]),
        "ACTIVE_ACADEMIC_YEAR": str(configs["ACTIVE_ACADEMIC_YEAR"]).strip(),
        "ACTIVE_TERM": str(configs["ACTIVE_TERM"]).strip(),
    }


def get_config_value(key: str):
    """Fetch a live configuration value (cache-invalidated on admin updates)."""
    return get_dynamic_configs().get(key)


# Import-time snapshots, kept only as fallbacks for code that also reads the DB.
# They do NOT update after admin edits; use get_config_value() for live values.
_cfg = get_dynamic_configs()
VALID_TERMS    = _cfg["VALID_TERMS"]
VALID_STATUSES = _cfg["VALID_STATUSES"]
VALID_COLLEGES = _cfg["VALID_COLLEGES"]
VALID_LEVELS   = _cfg["VALID_LEVELS"]
VALID_ROLES    = _cfg["VALID_ROLES"]
DEFAULT_YEAR   = _cfg["DEFAULT_YEAR"]
ACTIVE_ACADEMIC_YEAR = _cfg["ACTIVE_ACADEMIC_YEAR"]
ACTIVE_TERM    = _cfg["ACTIVE_TERM"]
