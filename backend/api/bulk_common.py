"""Shared pieces of the bulk upload: types, templates and the handler context."""
import logging
from dataclasses import dataclass, field
from typing import Any
import pandas as pd
from sqlalchemy.orm import Session

from config import get_config_value


logger = logging.getLogger(__name__)

BULK_TYPES = [
    "Bulk Payments",
    "Bulk Invoices (Tuition)",
    "Bulk Other Fees",
    "Credit Hours Adjustments",
    "Update Student Rates",
    "Update Student Master Data",
    "General Adjustments",
    "Bulk Scholarships",
    "Bulk Academic Status",
    "Bulk Financial Status",
    "Bulk Siblings",
    "Bulk Sponsors",
]

# Bulk types whose upload sheet may state a Currency column (blank = EGP).
EXPLICIT_CURRENCY_BULK_TYPES = {"Bulk Payments", "Bulk Other Fees", "General Adjustments"}


def _default_year() -> int:
    """Live DEFAULT_YEAR (admin-editable), read at request time rather than import time."""
    return int(get_config_value("DEFAULT_YEAR"))


def _default_term() -> str:
    terms = get_config_value("VALID_TERMS") or ["Fall", "Spring"]
    return terms[1] if len(terms) > 1 else terms[0]


TEMPLATES = {
    "Bulk Payments":            {"ID":0,"Bank Name":"Bank","Bank Ref":"REF","Amount":0.0,"Currency":"EGP","Mapping":"Tuition","Item Name":"","Date":"2026-04-17","Term":"Spring","Year":None},
    "Bulk Invoices (Tuition)":  {"ID":0,"Hours":15.0,"Remedial_Hours":0.0,"Date":"2026-04-17","Term":"Spring","Year":None},
    "Bulk Other Fees":          {"ID":0,"Fee Amount":1500.0,"Currency":"EGP","Description":"Bus","Date":"2026-04-17","Term":"Spring","Year":None},
    "Credit Hours Adjustments": {"ID":0,"Hours_Delta":3.0,"Date":"2026-04-17","Term":"Spring","Year":None},
    "Update Student Rates":     {"ID":0,"New_Price_Per_Hr":5500.0},
    "Update Student Master Data": {
        "ID": 0,
        "Level": "PG",
        "Nationality": "Egyptian",
        "College": "BBA",
        "Mobile": "01000000000",
        "Email": "student@nu.edu.eg",
        "Personal Email": "",
        "Program": "",
        "Name": "",
        "Arabic Name": "",
        "National ID": "",
        "Admit Year": "",
        "Birth Date": "",
        "Guardian Name": "",
        "Guardian Mobile": "",
        "Price Per Hr": "",
        "Use Custom Rate": "",
        "Is Sponsored": "",
        "Sponsor Name": "",
        "Sibling ID": "",
        "General Notes": "",
    },
    "Update Student Level":     {"ID":0,"Level":"PG"},
    "General Adjustments":      {"ID":0,"Debit":0.0,"Credit":0.0,"Currency":"EGP","Date":"2026-04-17","Term":"Spring","Year":None,"Description":"note"},
    "Bulk Scholarships":        {"ID":0,"Scholarship Name":"Merit High School","Percentage":10.0,"Date":"2026-04-17","Term":"Spring","Year":None},
    "Bulk Academic Status":     {"ID":0,"Academic_Status":"Active","Term":"Spring","Year":None},
    "Bulk Financial Status":    {"ID":0,"Financial_Status":"Financial Hold","Comment":"Missing tuition","Term":"Spring","Year":None},
    "Bulk Siblings":            {"ID":0,"Sibling_ID":26100123},
    "Bulk Sponsors":            {"ID":0,"Is_Sponsored":"Yes","Sponsor_Name":"Ministry of Education"},
}

def _safe_float(val, default=0.0) -> float:
    try:
        import math
        if pd.isna(val) or val is None:
            return default
        f = float(str(val).replace(",","").strip())
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except Exception:
        return default


@dataclass
class BulkContext:
    """What every bulk upload handler gets: the parsed sheet and the request.

    Handlers append failed rows to ``failed`` and set ``success`` (and
    ``extra_summary`` when they report more) for the response."""
    b_type: str
    use_active_period: bool
    current_user: Any
    db: Session
    df_raw: pd.DataFrame
    batch_id: str
    total: int
    student_ids_in_file: list
    fawry_dir: dict
    all_students: dict
    student_objs: dict
    active_period: dict
    failed: list = field(default_factory=list)
    success: int = 0
    extra_summary: dict = field(default_factory=dict)
