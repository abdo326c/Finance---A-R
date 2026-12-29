"""Turns any recorded program name (old or new) into the clean one, with its level.

    "(UG) Undergraduate / Bachelor of Science / Computer_Science-25" -> Computer Science, UG

Same steps and data as program-catalog.js in the Student Payments app, so both apps save and
show the same thing. tests/program_catalog_cases.json is checked by both.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple, Optional

CATALOG = json.loads((Path(__file__).with_name("program_catalog.json")).read_text(encoding="utf-8"))

_TAG_RE = re.compile(r"^\s*[(\[]\s*(UG|PG)\s*[)\]]\s*", re.IGNORECASE)
_KINDS = ("UG", "MASTER", "PHD", "DIPLOMA")
_MIN_PREFIX = 24  # the student system cuts names at ~38 characters
_PLACEHOLDERS = {"UG": "Undeclared", "MASTER": "Master (General)", "PHD": "PhD (General)"}
_DEGREE_ONLY_RE = re.compile(
    r"^(?:undergraduate|graduate|postgraduate|phd|ph\.d\.?|master|masters|diploma|"
    r"bachelor(?: of (?:science|arts|engineering|business))?|master of (?:science|engineering))$",
    re.IGNORECASE,
)


class Program(NamedTuple):
    program: Optional[str]
    level: Optional[str]
    known: bool
    placeholder: bool = False


def program_key(text) -> str:
    """Lower case, no punctuation, no "and", no curriculum version (-20, -23, -25, -old)."""
    s = re.sub(r"[-_ ]*(?:old|(?:20)?[0-9]{2})$", "", str(text or "").strip().lower())
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\band\b", "", s, flags=re.ASCII))


_BY_NAME = {p["name"]: p for p in CATALOG["programs"]}
_BY_KEY = {program_key(p["name"]): p for p in CATALOG["programs"]}
_COLLEGE_NAME = {c["code"]: c["name"] for c in CATALOG["colleges"]}


def _only(names) -> Optional[str]:
    unique = set(names)
    return unique.pop() if len(unique) == 1 else None


def _lookup_in_kind(kind: str, key: str) -> Optional[str]:
    aliases = CATALOG["aliases"][kind]
    if key in aliases:
        return aliases[key]
    if len(key) < _MIN_PREFIX:
        return None
    return _only(
        name for a, name in aliases.items()
        if len(a) >= _MIN_PREFIX and (a.startswith(key) or key.startswith(a))
    )


def _kind_of(parts: list[str]) -> Optional[str]:
    low = [p.lower() for p in parts]
    if "undergrad" in (low[0] if low else "") or any("bachelor" in p for p in low):
        return "UG"
    if any(re.search(r"^ph\.?d|doctor", p) for p in low):
        return "PHD"
    if any("diploma" in p for p in low):
        return "DIPLOMA"
    if any("master" in p or "graduate" in p for p in low):
        return "MASTER"
    return None


def _keyword_level(text: str) -> Optional[str]:
    if re.search(r"\b(undergraduate|undergrad|bachelor|ug)\b", text, re.IGNORECASE):
        return "UG"
    if re.search(r"\b(postgraduate|post\s*grad|graduate|masters?|msc|mba|phd|doctorate|diploma|pg)\b", text, re.IGNORECASE):
        return "PG"
    return None


def _find_program(text: str, tag: Optional[str]) -> Optional[str]:
    key = program_key(text)
    if key in CATALOG["text"]:
        return CATALOG["text"][key]
    if key in _BY_KEY:
        return _BY_KEY[key]["name"]

    parts = [p.strip() for p in re.split(r"\s+/\s+", text) if p.strip()]
    name = parts[-1] if parts else ""
    if len(parts) > 1 and not _DEGREE_ONLY_RE.match(name):
        kind = _kind_of(parts[:-1])
        part_key = program_key(name)
        in_kind = _lookup_in_kind(kind, part_key) if kind else None
        if in_kind:
            return in_kind
        exact = _BY_KEY.get(part_key)
        if exact:
            return exact["name"]
        # e.g. an Executive MBA filed under "Undergraduate / Bachelor of Arts": the program decides.
        return _only(filter(None, (_lookup_in_kind(k, part_key) for k in _KINDS if k != kind)))
    # Only a level and a degree, no program name ("Undergraduate / Bachelor of Science").
    if len(parts) > 1 and all(_DEGREE_ONLY_RE.match(p) for p in parts):
        return _PLACEHOLDERS.get(_kind_of(parts) or "")
    if len(parts) == 1:
        found = filter(None, (_lookup_in_kind(k, key) for k in _KINDS))
        return _only(n for n in found if not tag or _BY_NAME[n]["level"] == tag)
    return None


@lru_cache(maxsize=5000)
def _recognize(raw: str) -> Program:
    m = _TAG_RE.match(raw)
    tag = m.group(1).upper() if m else None
    text = (raw[m.end():] if m else raw).strip()
    if not text or text.upper() in ("UG", "PG"):
        return Program(None, None, False)
    name = _find_program(text, tag)
    if name:
        return Program(name, _BY_NAME[name]["level"], True, name in _PLACEHOLDERS.values())
    return Program(text, tag or _keyword_level(text), False)


def recognize_program(raw) -> Program:
    """known=True when the name is on the clean list. An unknown name is kept as written
    (without its level tag), with the level its text states, if any."""
    return _recognize("" if raw is None else str(raw))


def known_program_level(raw) -> Optional[str]:
    """'UG'/'PG' of a program on the clean list (under any of its names), else None."""
    r = recognize_program(raw)
    return r.level if r.known else None


def college_name(code) -> Optional[str]:
    """The clean college name for an A/R college code; anything else is returned as it is."""
    if code is None or not str(code).strip():
        return None
    text = str(code).strip()
    return _COLLEGE_NAME.get(text.upper(), text)


def program_options() -> list[dict]:
    """The clean list for the forms: name, level and usual college code."""
    return [dict(p) for p in CATALOG["programs"]]


def college_options() -> list[dict]:
    return [dict(c) for c in CATALOG["colleges"]]
