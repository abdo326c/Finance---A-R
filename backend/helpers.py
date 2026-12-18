# helpers.py
# ─────────────────────────────────────────────
# Business-logic helpers shared across pages:
#   • scholarship discount builders
#   • retroactive adjustment
#   • cap enforcement
# ─────────────────────────────────────────────
import re
from sqlalchemy import insert
from sqlalchemy.sql import func
from models import (
    Student, StudentScholarship, ScholarshipType,
    Transaction, SystemConfig, TuitionPricePolicy, next_ref_block,
)

TUITION_TX_TYPES = (
    "Invoice",
    "Bulk Invoices (Tuition)",
    "Credit Hours Adjustment",
    "Credit Hours Adjustments",
)


# Transaction types whose amounts are denominated in the student's TUITION currency
# (USD for non-Egyptian students). Everything else (other fees, payments, general
# adjustments) defaults to EGP unless the source states a currency explicitly.
TUITION_CURRENCY_TX_TYPES = frozenset(TUITION_TX_TYPES) | {
    "Discount",
    "Bulk Scholarships",
    "Scholarship",
    "Scholarship Adjustment",
}

SUPPORTED_CURRENCIES = ("EGP", "USD")
DEFAULT_CURRENCY = "EGP"


def normalize_currency(raw, default: str | None = DEFAULT_CURRENCY) -> str | None:
    """Return 'EGP'/'USD' for user input (case/whitespace/aliases tolerant).

    Blank input returns `default`. Raises ValueError for any other currency.
    """
    val = str(raw if raw is not None else "").strip().upper()
    if val in ("", "NAN", "NONE", "NULL"):
        return default
    aliases = {"LE": "EGP", "L.E": "EGP", "L.E.": "EGP", "EGY": "EGP", "جنيه": "EGP", "$": "USD", "US$": "USD", "DOLLAR": "USD"}
    val = aliases.get(val, val)
    if val not in SUPPORTED_CURRENCIES:
        raise ValueError(f"Unsupported currency '{raw}'. Use EGP or USD.")
    return val


def tuition_currency_for_nationality(nationality) -> str:
    return "EGP" if is_egyptian_nationality(nationality) else "USD"


def get_tuition_currency_map(db, student_ids) -> dict[int, str]:
    """{student_id: 'EGP'|'USD'} using local nationality first, then the Fawry directory
    (same precedence as tuition rate resolution)."""
    ids = sorted({int(s) for s in student_ids if s is not None})
    if not ids:
        return {}
    local: dict[int, str | None] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for sid, nat in db.query(Student.id, Student.nationality).filter(Student.id.in_(chunk)).all():
            local[int(sid)] = nat
    missing = [sid for sid in ids if not str(local.get(sid) or "").strip()]
    fawry_nat: dict[int, str | None] = {}
    if missing:
        try:
            import fawry_bridge
            for sid, fs in fawry_bridge.get_students_by_ids(missing).items():
                fawry_nat[int(sid)] = getattr(fs, "nationality", None)
        except Exception:
            fawry_nat = {}
    return {
        sid: tuition_currency_for_nationality(local.get(sid) or fawry_nat.get(sid))
        for sid in ids
    }


def assign_transaction_currencies(db, tx_objs) -> None:
    """Fill `currency` on transactions that don't set one explicitly.

    Tuition, credit-hour adjustments and scholarship discounts follow the student's
    tuition currency; every other type defaults to EGP.
    """
    pending = [tx for tx in tx_objs if not getattr(tx, "currency", None)]
    if not pending:
        return
    tuition_ids = {tx.student_id for tx in pending if tx.transaction_type in TUITION_CURRENCY_TX_TYPES}
    cur_map = get_tuition_currency_map(db, tuition_ids) if tuition_ids else {}
    for tx in pending:
        if tx.transaction_type in TUITION_CURRENCY_TX_TYPES:
            tx.currency = cur_map.get(int(tx.student_id), DEFAULT_CURRENCY) if tx.student_id is not None else DEFAULT_CURRENCY
        else:
            tx.currency = DEFAULT_CURRENCY


# ── Normalize percentage to 0–100 ─────────────
def _pct(raw: float) -> float:
    """
    All DB values are stored as 0–100 (e.g. 60.0 for 60%).
    This function is kept for backward compatibility but now simply returns
    the raw value since the migration already standardized everything.
    """
    return raw


# ── Semester Chronology ───────────────────────
def get_semester_rank(term: str, year: int) -> int:
    """
    Ranks a semester chronologically to block future registration if on hold.
    Order: Fall < Spring < Summer.
    Example: Fall 2025 (20251) < Spring 2026 (20262) < Summer 2026 (20263)
    """
    term = term.strip().title()
    term_val = 0
    if term == "Fall":
        term_val = 1
    elif term == "Spring":
        term_val = 2
    elif term == "Summer":
        term_val = 3
    else:
        term_val = 0
    return year * 10 + term_val


# ── Active scholarships for a student/term ────
def get_student_scholarships(db, student_id, term, academic_year):
    rows = (
        db.query(StudentScholarship, ScholarshipType)
        .join(ScholarshipType)
        .filter(
            StudentScholarship.student_id   == student_id,
            StudentScholarship.term         == term,
            StudentScholarship.academic_year== academic_year,
            StudentScholarship.is_active    == True,
        )
        .all()
    )
    return [
        {"scholarship_type_id": ss.scholarship_type_id,
         "name": st_type.name,
         "percentage": _pct(ss.percentage)}
        for ss, st_type in rows
    ]


# ── Build discount transactions for a new invoice ──
def build_auto_discount_transactions(
    db, student_id, gross_amount, term, academic_year,
    entry_date, ref_start: int, batch_id=None,
    pre_fetched_scholarships=None
):
    if pre_fetched_scholarships is not None:
        scholarships = pre_fetched_scholarships
    else:
        scholarships = get_student_scholarships(db, student_id, term, academic_year)
        
    if not scholarships:
        return []

    discount_txs, accumulated_pct = [], 0.0
    counter = ref_start

    for sch in scholarships:
        requested_pct = sch["percentage"]
        if requested_pct <= 0:
            continue
        actual_pct = min(requested_pct, max(0.0, 100.0 - accumulated_pct))
        accumulated_pct += actual_pct
        credit_val = gross_amount * (actual_pct / 100.0)
        capped = actual_pct < requested_pct
        desc = (
            f"{sch['name']} ({actual_pct:.1f}%)"
            + (f" (Capped from {requested_pct:.1f}%)" if capped else "")
        )
        discount_txs.append(
            Transaction(
                reference_no        = f"SCH-{counter:06d}",
                batch_id            = batch_id,
                student_id          = student_id,
                scholarship_type_id = sch["scholarship_type_id"],
                transaction_type    = "Discount",
                description         = desc,
                hours_change        = 0.0,
                debit               = 0.0,
                credit              = credit_val,
                entry_date          = entry_date,
                term                = term,
                academic_year       = academic_year,
            )
        )
        counter += 1
        if accumulated_pct >= 100.0:
            break
    return discount_txs


# ── Retroactive scholarship adjustment ────────
def get_retroactive_scholarship_tx(
    db, student_id, term, academic_year,
    sch_type_id, sch_name, requested_pct: float,
    ref_num: int, batch_id=None, internal_note=None,
    pre_fetched_net_billed=None,
    pre_fetched_other_pct=None,
    pre_fetched_existing_disc=None,
):
    """
    Computes the delta between what was already discounted for this
    scholarship type and what *should* have been discounted, then
    returns a corrective Transaction (or None if balanced).
    `requested_pct` is always 0–100.
    """
    if pre_fetched_net_billed is not None:
        net_billed = pre_fetched_net_billed
    else:
        net_billed = (
            db.query(func.sum(Transaction.debit - Transaction.credit))
            .filter(
                Transaction.student_id    == student_id,
                Transaction.term          == term,
                Transaction.academic_year == academic_year,
                Transaction.transaction_type.in_(TUITION_TX_TYPES),
            )
            .scalar() or 0.0
        )
    net_billed = max(0.0, float(net_billed or 0.0))

    if pre_fetched_other_pct is not None:
        other_pct = pre_fetched_other_pct
    else:
        other_pct = 0.0
        other_active = (
            db.query(StudentScholarship.percentage)
            .filter(
                StudentScholarship.student_id == student_id,
                StudentScholarship.term == term,
                StudentScholarship.academic_year == academic_year,
                StudentScholarship.is_active == True,
                StudentScholarship.scholarship_type_id != sch_type_id,
            )
            .all()
        )
        for (pct,) in other_active:
            other_pct += pct

    actual_pct = min(requested_pct, max(0.0, 100.0 - other_pct))
    target     = net_billed * (actual_pct / 100.0)

    if pre_fetched_existing_disc is not None:
        existing = pre_fetched_existing_disc
    else:
        existing = (
            db.query(func.sum(Transaction.credit - Transaction.debit))
            .filter(
                Transaction.student_id       == student_id,
                Transaction.term             == term,
                Transaction.academic_year    == academic_year,
                Transaction.scholarship_type_id == sch_type_id,
                Transaction.reference_no.like("SCH-%"),
            )
            .scalar() or 0.0
        )

    diff = target - existing
    if abs(diff) <= 0.01:
        return None

    capped = actual_pct < requested_pct
    desc = (
        f"Retroactive: {sch_name} ({actual_pct:.1f}%)"
        + (f" (Capped from {requested_pct:.1f}%)" if capped else "")
    )
    return Transaction(
        reference_no        = f"SCH-{ref_num:06d}",
        batch_id            = batch_id,
        student_id          = student_id,
        scholarship_type_id = sch_type_id,
        transaction_type    = "Discount",
        description         = desc,
        internal_note       = internal_note,
        hours_change        = 0.0,
        debit               = abs(diff) if diff < 0 else 0.0,
        credit              = diff      if diff > 0 else 0.0,
        entry_date          = __import__("datetime").date.today(),
        term                = term,
        academic_year       = academic_year,
    )


# ── Cap enforcement (max 100 % per student/term) ──
def enforce_scholarship_cap(db, student_id, term, academic_year):
    active = (
        db.query(StudentScholarship, ScholarshipType)
        .join(ScholarshipType)
        .filter(
            StudentScholarship.student_id    == student_id,
            StudentScholarship.term          == term,
            StudentScholarship.academic_year == academic_year,
            StudentScholarship.is_active     == True,
        )
        .order_by(StudentScholarship.id.asc())
        .all()
    )
    if not active:
        return []

    deactivated, running = [], 0.0
    for ss, st_type in active:
        pct = _pct(ss.percentage)
        if running + pct > 100.0:
            remaining = round(100.0 - running, 4)
            if remaining > 0:
                # Cap the percentage instead of fully deactivating
                ss.percentage = remaining
                running = 100.0
            else:
                ss.is_active = False
                deactivated.append(st_type.name)
        else:
            running += pct
    return deactivated


# ── Student Master Data Normalization & College Mapping ──
STANDARD_COLLEGE_CODES = [
    "ENG",
    "BBA",
    "IT_CS",
    "BIO_TECH",
    "MOT",
    "EEE",
    "EDU",
    "EXEC",
    "UNASSIGNED",
]

COLLEGE_EXACT_MAP = {
    # Short-name / external aliases
    "itcs": "IT_CS",
    "it-cs": "IT_CS",
    "it/cs": "IT_CS",
    "it_cs": "IT_CS",
    "biotech": "BIO_TECH",
    "bio-tech": "BIO_TECH",
    "bio_tech": "BIO_TECH",
    "eee": "EEE",
    # IT_CS
    "information technology and computer scie": "IT_CS",
    "computer science": "IT_CS",
    "artificial intelligence": "IT_CS",
    "computer_science-25": "IT_CS",
    "artificial_intelligence-25": "IT_CS",
    "biomedical informatics": "IT_CS",
    "cs-cyber_security-25": "IT_CS",
    "informatics": "IT_CS",
    "information security": "IT_CS",
    "software engineering": "IT_CS",
    "biomedical_informatics-25": "IT_CS",
    "bioinformatics professional diploma": "IT_CS",
    "big data and data science professiona": "IT_CS",
    "business and big data analytics diploma": "IT_CS",
    "computational drug discovery&development": "IT_CS",
    "ph.d:informatics": "IT_CS",
    "ph.d:software engineering": "IT_CS",
    "ph.d:informationsecurity": "IT_CS",
    "information security professional diplom": "IT_CS",
    "informatics-professional master": "IT_CS",
    # ENG
    "engineering and applied sciences": "ENG",
    "electronics&computerengineering-23": "ENG",
    "mechanicalengineering-23": "ENG",
    "electronics & computer engineering-ece": "ENG",
    "meng- mechatronics": "ENG",
    "meng-mechatronics": "ENG",
    "architecture&urbandesign-23": "ENG",
    "architecture and urban design": "ENG",
    "civil & infrastructure engineering & mgt": "ENG",
    "civil&constructionengineering-23": "ENG",
    "industrialengineering-23": "ENG",
    "electronics & computer engineering-ce": "ENG",
    "industrial engineering": "ENG",
    "microelectronic system design-msc": "ENG",
    "msd master of engineering": "ENG",
    "mechatronics engineering": "ENG",
    "meng-thermal science and energy": "ENG",
    "ece-electronics&communicationengineeri23": "ENG",
    "ece-computerengineering-23": "ENG",
    "smart energy systems engineering": "ENG",
    # EEE
    "data and environmental engineering": "EEE",
    # BBA
    "business administration": "BBA",
    "bba-management&entrepreneurship20": "BBA",
    "business administration-20": "BBA",
    "exec master of business administration": "BBA",
    "fintech diploma": "BBA",
    "master of science in banking & finance": "BBA",
    "bba-integrated marketing communication20": "BBA",
    # BIO_TECH
    "biotechnology-applied": "BIO_TECH",
    "biotechnology": "BIO_TECH",
    "food safety management prof. diploma": "BIO_TECH",
    # MOT
    "management of technology": "MOT",
    "professional master in mot": "MOT",
    "management of technology diploma": "MOT",
    "mot diploma wastewater treatment tech.": "MOT",
    "management of technology-phd": "MOT",
    # EDU
    "graduate school of education": "EDU",
    # EXEC
    "executive education": "EXEC",
}


def clean_excel_str(val) -> str | None:
    """Normalize an Excel cell value to a stripped string or None."""
    if val is None:
        return None
    if isinstance(val, float):
        import math
        if math.isnan(val) or math.isinf(val):
            return None
        if val.is_integer():
            return str(int(val))
        return str(val).strip()
    s = str(val).strip()
    if not s or s.lower() == "nan":
        return None
    return s


def normalize_student_level(raw) -> str | None:
    """Normalize student academic level values like '(PG)', 'UG', 'Graduate' to 'PG' or 'UG'."""
    cleaned = clean_excel_str(raw)
    if not cleaned:
        return None
    token = cleaned.strip("()[] ").upper()
    if token in {"UG", "UNDERGRADUATE"}:
        return "UG"
    if token in {"PG", "POSTGRADUATE", "GRADUATE", "MASTER", "PHD", "PH.D", "DIPLOMA"}:
        return "PG"
    return None


_PG_TAG_RE = re.compile(r"(?:^|[\s(\[/\-])pg(?:[\s)\]/\-]|$)")
_UG_TAG_RE = re.compile(r"(?:^|[\s(\[/\-])ug(?:[\s)\]/\-]|$)")


_LEADING_LEVEL_TAG_RE = re.compile(r"^\s*[\(\[]\s*(pg|ug)\s*[\)\]]\s*", re.IGNORECASE)


def program_level_tag(program) -> str | None:
    """'PG'/'UG' from a program that starts with the Student Payments tag, e.g.
    '(PG) Graduate / Master ...'. That tag is the shared source of a student's level.
    A tag with nothing after it is ignored."""
    text = str(program or "")
    m = _LEADING_LEVEL_TAG_RE.match(text)
    # A bare "(PG)" with no programme after it is what the Payments app used to save
    # for an empty program field, so it says nothing reliable about the level.
    if not m or not text[m.end():].strip():
        return None
    return m.group(1).upper()


def with_program_level_tag(program, level) -> str | None:
    """The program with its leading '(PG)'/'(UG)' tag set to `level` (the format the
    Student Payments app uses). An empty program stays empty: the tag alone says nothing
    about the programme, and the level is then kept in A/R only."""
    lvl = normalize_student_level(level)
    body = _LEADING_LEVEL_TAG_RE.sub("", str(program or "")).strip()
    if not body:
        return None
    return f"({lvl}) {body}" if lvl else body


def infer_student_level(raw_level=None, program=None) -> str | None:
    """
    Resolve a student's academic level ('PG' or 'UG'):
      1) A leading '(PG)'/'(UG)' tag on the program (Student Payments master data, the
         shared source of truth, so both apps always agree)
      2) Explicit stored/provided `raw_level` if valid
      3) Program keywords (e.g. 'Exec Master of Business Administration', 'Ph.D:...')
    """
    tagged = program_level_tag(program)
    if tagged:
        return tagged
    explicit = normalize_student_level(raw_level)
    if explicit:
        return explicit

    cleaned = clean_excel_str(program)
    if not cleaned:
        return None

    prog = " ".join(cleaned.lower().split())
    if _PG_TAG_RE.search(prog):
        return "PG"
    if _UG_TAG_RE.search(prog):
        return "UG"
    # Check undergraduate terms BEFORE 'graduate' because 'undergraduate' contains 'graduate'
    if any(k in prog for k in ("undergraduate", "bachelor", "b.sc", "b.eng", "b.a.")):
        return "UG"
    if any(
        k in prog
        for k in (
            "postgraduate",
            "graduate",
            "master",
            "m.sc",
            "msc",
            "m.eng",
            "meng",
            "mba",
            "emba",
            "ph.d",
            "phd",
            "doctorate",
            "diploma",
        )
    ):
        return "PG"
    return None


def map_college_code(raw_college, valid_colleges=None) -> str:
    """Map raw college/major/department names to standardized NU school codes."""
    cleaned = clean_excel_str(raw_college)
    if not cleaned:
        return "UNASSIGNED"

    lowered = " ".join(cleaned.lower().split())
    if lowered in COLLEGE_EXACT_MAP:
        mapped = COLLEGE_EXACT_MAP[lowered]
        if valid_colleges:
            for vc in valid_colleges:
                if vc.upper() == mapped.upper():
                    return vc
        return mapped

    if valid_colleges:
        upper = cleaned.upper()
        for vc in valid_colleges:
            if vc.upper() == upper:
                return vc

    # Fallback keyword matching for future PowerCampus exports
    if "biotech" in lowered or "food safety" in lowered:
        return "BIO_TECH"
    if "mot" in lowered or "management of tech" in lowered:
        return "MOT"
    if any(k in lowered for k in ("computer", "informatics", "artificial intelligence", "cyber", "software", "big data", "information security", "information technology", "computational drug discovery")):
        return "IT_CS"
    if any(k in lowered for k in ("business", "bba", "mba", "banking", "fintech")):
        return "BBA"
    if "environmental engineering" in lowered and "data" in lowered:
        return "EEE"
    if any(k in lowered for k in ("engineering", "architecture", "mechatronics", "ece", "meng", "microelectronic", "msd ")):
        return "ENG"
    if "executive education" in lowered:
        return "EXEC"
    if "education" in lowered:
        return "EDU"

    return cleaned.upper()


# ── Academic Period & Yearly Tuition Price Policy Helpers ──
_AY_RE = re.compile(r"^(\d{4})/(\d{4})$")


def normalize_academic_year_label(raw: str) -> str:
    """Normalize and validate an academic year label like '2025/2026' or '2025-2026'."""
    cleaned = str(raw or "").strip().replace("-", "/")
    match = _AY_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid academic year '{raw}'. Expected format YYYY/YYYY+1 (e.g. 2025/2026).")
    start_year = int(match.group(1))
    end_year = int(match.group(2))
    if end_year != start_year + 1:
        raise ValueError(f"Invalid academic year '{raw}'. End year must equal start year + 1 (e.g. 2025/2026).")
    return f"{start_year}/{end_year}"


def academic_year_label_to_tx_year(ay_label: str, term: str) -> int:
    """
    Map an academic year label (e.g. '2025/2026') and term to the integer ledger year:
      - Fall -> start_year (2025)
      - Spring / Summer / others -> end_year (2026)
    """
    norm = normalize_academic_year_label(ay_label)
    start_str, end_str = norm.split("/")
    if (term or "").strip().title() == "Fall":
        return int(start_str)
    return int(end_str)


def tx_year_to_academic_year_label(term: str, tx_year: int) -> str:
    """Map an integer ledger year and term back to an academic year label (e.g. '2025/2026')."""
    yr = int(tx_year)
    if (term or "").strip().title() == "Fall":
        return f"{yr}/{yr + 1}"
    return f"{yr - 1}/{yr}"


def get_active_academic_period(db) -> dict:
    """Read the live active academic year and term from system_configs."""
    rows = (
        db.query(SystemConfig)
        .filter(SystemConfig.key.in_(["ACTIVE_ACADEMIC_YEAR", "ACTIVE_TERM"]))
        .all()
    )
    return active_period_from_config({r.key: r.value for r in rows})


def active_period_from_config(cfg: dict) -> dict:
    """Active period from already-loaded system_configs values (key -> value)."""
    raw_ay = cfg.get("ACTIVE_ACADEMIC_YEAR", "2025/2026")
    raw_term = str(cfg.get("ACTIVE_TERM", "Spring") or "Spring").strip()
    try:
        ay_label = normalize_academic_year_label(raw_ay)
    except ValueError:
        ay_label = "2025/2026"
    tx_year = academic_year_label_to_tx_year(ay_label, raw_term)
    return {
        "academic_year": ay_label,
        "term": raw_term,
        "tx_year": tx_year,
    }


DEFAULT_USD_TO_EGP = 50.0


def get_usd_to_egp_rate(db) -> float:
    """Return configured positive USD -> EGP conversion rate from system_configs."""
    row = db.query(SystemConfig).filter(SystemConfig.key == "USD_TO_EGP").first()
    return usd_rate_from_config_value(row.value if row else None)


def usd_rate_from_config_value(value) -> float:
    if value is not None:
        try:
            val = float(str(value).strip())
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_USD_TO_EGP


def new_batch_id(prefix: str, time_format: str = "%y%m%d-%H%M%S") -> str:
    """Batch ID like "FAWRY-SYNC-261209-190949-A3F29C".

    The timestamp keeps IDs readable and sortable; the random suffix keeps two
    postings made in the same second from sharing (and merging into) one batch."""
    import secrets
    from datetime import datetime as _dt

    return f"{prefix}-{_dt.now().strftime(time_format)}-{secrets.token_hex(3).upper()}"


def is_other_fees_mapping(mapping: str | None) -> bool:
    """Return True when a payment mapping represents Other Fees requiring an auto-offsetting fee invoice."""
    return str(mapping or "").strip().lower() in ("other fees", "other fee", "other_fees", "other_fee")


def is_egyptian_nationality(nationality: str | None) -> bool:
    """Return True when the student uses Egyptian (EGP) tuition pricing; False for Non-Egyptian (USD)."""
    raw = str(nationality or "").strip().lower()
    if not raw or raw in ("nan", "none", "null"):
        return True
    if raw in ("egyptian", "egypt", "eg", "egy", "مصري", "مصرى", "مصرية", "مصر"):
        return True
    if raw.startswith("egypt"):
        return True
    return False


def _pos_float_or_none(val) -> float | None:
    if val is None:
        return None
    f = float(val)
    return f if f > 0 else None


def infer_admit_year_from_student_id(student_id) -> int | None:
    """
    Infer 4-digit cohort admit year from a NU Student ID after skipping leading zeros:
      - '072052' / '72052'   -> 2007 (5-digit early cohorts 2006-2009 after zero-stripping)
      - '001710367'          -> '1710367' -> 2017
      - '241001111'          -> 2024
      - '26100123'           -> 2026
      - '202610012'          -> 2026
    Returns None for short (<5 digits) or synthetic non-cohort IDs (e.g. '910001').
    """
    if student_id is None:
        return None
    digits = re.sub(r"\D", "", str(student_id).strip()).lstrip("0")
    if len(digits) < 5:
        return None
    if len(digits) == 5:
        if digits[0] in ("6", "7", "8", "9"):
            return 2000 + int(digits[0])
        return None
    if len(digits) >= 8:
        yyyy = int(digits[:4])
        if 2006 <= yyyy <= 2035:
            return yyyy
    yy = int(digits[:2])
    if 6 <= yy <= 35:
        return 2000 + yy
    return None


def normalize_cohort_key(raw: str | None) -> str:
    """
    Normalize a tuition policy cohort specifier:
      - None / empty / 'all' / 'default' -> 'ALL'
      - '2026' -> '2026'
      - '<2023' / 'before 2023' / 'pre-2023' -> '<2023'
    """
    cleaned = str(raw or "").strip()
    low = cleaned.lower()
    if not low or low in ("all", "default", "*"):
        return "ALL"
    if re.fullmatch(r"\d{4}", cleaned):
        return cleaned
    m = re.fullmatch(r"(?:<|before\s+|pre[-\s]*)(\d{4})", low)
    if m:
        return f"<{m.group(1)}"
    raise ValueError(f"Invalid cohort '{raw}'. Use YYYY (e.g. 2026), <YYYY (e.g. <2023), or ALL.")


def default_cohorts_for_academic_year(ay_label: str) -> list[str]:
    """Return ordered default UG cohorts for an academic year (e.g. 2026/2027 -> 2026..2023, <2023, ALL)."""
    norm = normalize_academic_year_label(ay_label)
    start_yr = int(norm.split("/")[0])
    cutoff_yr = start_yr - 3
    return [
        str(start_yr),
        str(start_yr - 1),
        str(start_yr - 2),
        str(cutoff_yr),
        f"<{cutoff_yr}",
        "ALL",
    ]


def load_policy_map_for_year(db, ay_label: str) -> dict[tuple[str, str, str], dict[str, float | None]]:
    """Load {(COLLEGE, LEVEL, COHORT): {egp, usd, remedial_egp, remedial_usd}} for an academic year label."""
    norm_ay = normalize_academic_year_label(ay_label)
    rows = (
        db.query(TuitionPricePolicy)
        .filter(TuitionPricePolicy.academic_year == norm_ay)
        .all()
    )
    out: dict[tuple[str, str, str], dict[str, float | None]] = {}
    for p in rows:
        try:
            coh = normalize_cohort_key(getattr(p, "cohort", "ALL"))
        except ValueError:
            coh = "ALL"
        out[((p.college or "").strip().upper(), (p.level or "").strip().upper(), coh)] = {
            "egp": _pos_float_or_none(p.price_per_hr),
            "usd": _pos_float_or_none(getattr(p, "price_per_hr_usd", None)),
            "remedial_egp": _pos_float_or_none(getattr(p, "remedial_price_per_hr", None)),
            "remedial_usd": _pos_float_or_none(getattr(p, "remedial_price_per_hr_usd", None)),
        }
    return out


def _lookup_policy_entry(
    policy_map: dict,
    college_key: str,
    lookup_lvl: str,
    admit_year: int | None,
) -> tuple[dict[str, float | None], str | None]:
    # 1. Exact cohort match by admit_year
    if admit_year is not None:
        exact_key = (college_key, lookup_lvl, str(admit_year))
        if exact_key in policy_map and isinstance(policy_map[exact_key], dict):
            return policy_map[exact_key], str(admit_year)

        # 2. Tightest upper-bound '<YYYY' match (e.g. admit_year=2021 matches '<2023')
        before_matches: list[tuple[int, str, dict[str, float | None]]] = []
        for k, val in policy_map.items():
            if len(k) == 3 and k[0] == college_key and k[1] == lookup_lvl and str(k[2]).startswith("<"):
                try:
                    cutoff = int(str(k[2])[1:])
                except ValueError:
                    continue
                if admit_year < cutoff and isinstance(val, dict):
                    before_matches.append((cutoff, str(k[2]), val))
        if before_matches:
            before_matches.sort(key=lambda item: item[0])
            return before_matches[0][2], before_matches[0][1]

    # 3. Default cohort ('ALL') fallback
    all_key = (college_key, lookup_lvl, "ALL")
    if all_key in policy_map and isinstance(policy_map[all_key], dict):
        return policy_map[all_key], "ALL"

    # 4. Legacy 2-tuple caller compatibility
    legacy_key = (college_key, lookup_lvl)
    if legacy_key in policy_map:
        raw_entry = policy_map[legacy_key]
        if isinstance(raw_entry, dict):
            return raw_entry, "ALL"
        return {
            "egp": float(raw_entry) if raw_entry is not None else None,
            "usd": None,
            "remedial_egp": None,
            "remedial_usd": None,
        }, "ALL"

    return {"egp": None, "usd": None, "remedial_egp": None, "remedial_usd": None}, None


def resolve_student_tuition_rates(
    student: Student,
    ay_label: str,
    policy_map: dict,
) -> dict:
    """
    Resolve effective regular and remedial hourly tuition rates + currency (EGP or USD):
      - Egyptian students use EGP rates; non-Egyptian students use USD rates.
      - Explicit custom override on student (`use_custom_rate=True` and `price_per_hr > 0`) overrides regular rate.
      - Otherwise College + Level + Cohort (exact admit_year -> tightest <YYYY -> ALL) policy applies.
      - Legacy fallback to `student.price_per_hr > 0` applies for Egyptian students when policy is unset.
    """
    egyptian = is_egyptian_nationality(getattr(student, "nationality", None))
    currency = "EGP" if egyptian else "USD"
    stored_rate = float(getattr(student, "price_per_hr", 0.0) or 0.0)

    raw_college = getattr(student, "college", None)
    college_key = map_college_code(raw_college, STANDARD_COLLEGE_CODES).strip().upper() if raw_college else ""
    raw_lvl = getattr(student, "level", None)
    lvl = infer_student_level(raw_lvl, program=getattr(student, "program", None))
    lookup_lvl = lvl or "UG"

    raw_admit = getattr(student, "admit_year", None)
    admit_year: int | None = None
    if raw_admit is not None and str(raw_admit).strip():
        try:
            ay_int = int(float(str(raw_admit).strip()))
            if ay_int > 1900:
                admit_year = ay_int
        except (ValueError, TypeError):
            admit_year = None
    if admit_year is None:
        admit_year = infer_admit_year_from_student_id(getattr(student, "id", None))

    entry, matched_cohort = _lookup_policy_entry(policy_map, college_key, lookup_lvl, admit_year)
    policy_regular = entry["egp"] if egyptian else entry["usd"]
    policy_remedial = entry["remedial_egp"] if egyptian else entry["remedial_usd"]

    if bool(getattr(student, "use_custom_rate", False)) and stored_rate > 0:
        return {
            "regular_rate": stored_rate,
            "remedial_rate": policy_remedial,
            "currency": currency,
            "source": "student_override",
            "matched_cohort": matched_cohort,
            "resolved_level": lookup_lvl,
        }

    if policy_regular is not None:
        return {
            "regular_rate": float(policy_regular),
            "remedial_rate": policy_remedial,
            "currency": currency,
            "source": "policy" if lvl else "policy_default_ug",
            "matched_cohort": matched_cohort,
            "resolved_level": lookup_lvl,
        }

    if egyptian and stored_rate > 0:
        return {
            "regular_rate": stored_rate,
            "remedial_rate": policy_remedial,
            "currency": currency,
            "source": "student_fallback",
            "matched_cohort": matched_cohort,
            "resolved_level": lookup_lvl,
        }

    return {
        "regular_rate": None,
        "remedial_rate": policy_remedial,
        "currency": currency,
        "source": "missing" if egyptian else "missing_usd",
        "matched_cohort": matched_cohort,
        "resolved_level": lookup_lvl,
    }


def resolve_student_tuition_rate(
    student: Student,
    ay_label: str,
    policy_map: dict,
) -> tuple[float | None, str]:
    """Resolve effective regular hourly tuition rate for a student in the given academic year."""
    resolved = resolve_student_tuition_rates(student, ay_label, policy_map)
    return resolved["regular_rate"], resolved["source"]


def get_student_effective_rate(db, student: Student, ay_label: str) -> tuple[float | None, str]:
    """Single-student wrapper around load_policy_map_for_year + resolve_student_tuition_rate."""
    policy_map = load_policy_map_for_year(db, ay_label)
    return resolve_student_tuition_rate(student, ay_label, policy_map)


def build_scholarship_recalc_transactions(
    student_id: int,
    target_tuition: float,
    term: str,
    academic_year: int,
    entry_date,
    active_scholarships: list[dict],
    existing_disc_by_type: dict[int, float],
    sch_name_map: dict[int, str],
    batch_id: str | None = None,
) -> list[tuple[str, Transaction]]:
    """
    Reconcile all active scholarships (and reverse stale discounts if target_tuition == 0)
    by computing target discount = target_tuition * actual_pct / 100 and emitting delta
    Discount transactions with placeholder reference_no='' for atomic sequence assignment.
    """
    effective_tuition = max(0.0, float(target_tuition))
    accumulated_pct = 0.0
    handled_ids: set[int] = set()
    results: list[tuple[str, Transaction]] = []

    for sch in active_scholarships:
        st_id = int(sch["scholarship_type_id"])
        requested_pct = max(0.0, float(sch.get("percentage") or 0.0))
        actual_pct = min(requested_pct, max(0.0, 100.0 - accumulated_pct))
        accumulated_pct += actual_pct
        handled_ids.add(st_id)

        target_disc = round(effective_tuition * (actual_pct / 100.0), 2)
        existing_disc = round(float(existing_disc_by_type.get(st_id, 0.0)), 2)
        diff = round(target_disc - existing_disc, 2)

        if abs(diff) > 0.01:
            capped = actual_pct < requested_pct
            sch_name = sch.get("name") or sch_name_map.get(st_id, f"Scholarship #{st_id}")
            recalc_tag = " [Recalc]" if abs(existing_disc) > 0.01 else ""
            desc = (
                f"{sch_name} ({actual_pct:.1f}%)"
                + (f" (Capped from {requested_pct:.1f}%)" if capped else "")
                + recalc_tag
            )
            tx = Transaction(
                reference_no="",
                batch_id=batch_id,
                student_id=student_id,
                scholarship_type_id=st_id,
                transaction_type="Discount",
                description=desc,
                internal_note=sch.get("internal_note"),
                hours_change=0.0,
                debit=abs(diff) if diff < 0 else 0.0,
                credit=diff if diff > 0 else 0.0,
                entry_date=entry_date,
                term=term,
                academic_year=academic_year,
            )
            results.append(("SCH", tx))

    if effective_tuition <= 0.01:
        for st_id, raw_existing in existing_disc_by_type.items():
            if st_id in handled_ids:
                continue
            existing_disc = round(float(raw_existing or 0.0), 2)
            if existing_disc > 0.01:
                sch_name = sch_name_map.get(st_id, f"Scholarship #{st_id}")
                tx = Transaction(
                    reference_no="",
                    batch_id=batch_id,
                    student_id=student_id,
                    scholarship_type_id=st_id,
                    transaction_type="Discount",
                    description=f"Reversal: {sch_name} (0.0 CH billed) [Recalc]",
                    hours_change=0.0,
                    debit=existing_disc,
                    credit=0.0,
                    entry_date=entry_date,
                    term=term,
                    academic_year=academic_year,
                )
                results.append(("SCH", tx))

    return results


def bulk_insert_transactions(db, tx_objs: list[Transaction], chunk_size: int = 50) -> None:
    """
    Insert Transaction ORM instances using multi-row Core INSERT chunks.
    Keeps each statement safely under SQLite/libSQL's 999 bind-parameter limit
    (50 rows * 17 columns = 850 parameters) while avoiding per-row network round-trips.
    """
    if not tx_objs:
        return
    assign_transaction_currencies(db, tx_objs)
    rows = [
        {
            "reference_no": tx.reference_no,
            "batch_id": tx.batch_id,
            "student_id": tx.student_id,
            "scholarship_type_id": tx.scholarship_type_id,
            "transaction_type": tx.transaction_type,
            "description": tx.description,
            "internal_note": tx.internal_note,
            "pc_charge_credit_number": tx.pc_charge_credit_number,
            "pc_receipt_number": tx.pc_receipt_number,
            "hours_change": float(tx.hours_change or 0.0),
            "remedial_hours_change": float(getattr(tx, "remedial_hours_change", 0.0) or 0.0),
            "debit": float(tx.debit or 0.0),
            "credit": float(tx.credit or 0.0),
            "currency": tx.currency or DEFAULT_CURRENCY,
            "entry_date": tx.entry_date,
            "term": tx.term,
            "academic_year": tx.academic_year,
        }
        for tx in tx_objs
    ]
    for idx in range(0, len(rows), chunk_size):
        db.execute(insert(Transaction).values(rows[idx : idx + chunk_size]))


def bulk_insert_student_stubs(db, stub_rows: list[dict], chunk_size: int = 100) -> None:
    """
    Insert lightweight Student AR billing stubs using multi-row Core INSERT chunks.
    """
    if not stub_rows:
        return
    payload = [
        {
            "id": int(r["id"]),
            "level": r.get("level"),
            "price_per_hr": float(r.get("price_per_hr") or 0.0),
            "admit_year": r.get("admit_year"),
            "is_sponsored": bool(r.get("is_sponsored", False)),
            "use_custom_rate": bool(r.get("use_custom_rate", False)),
        }
        for r in stub_rows
    ]
    for idx in range(0, len(payload), chunk_size):
        db.execute(insert(Student).values(payload[idx : idx + chunk_size]))


def escape_like(value) -> str:
    """Make user text match literally inside LIKE/ILIKE (use with ESCAPE '\\'):
    a typed % or _ is a character, not a wildcard."""
    return str(value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
