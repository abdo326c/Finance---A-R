import io
import json
import logging
from typing import List

import pandas as pd
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session

from api.auth import get_current_user, require_admin
from auth_store import role_level
import fawry_bridge
from concurrency import in_background
from config import VALID_COLLEGES, VALID_LEVELS, VALID_STATUSES, VALID_TERMS, get_dynamic_configs
from helpers import (
    escape_like,
    academic_year_label_to_tx_year,
    active_period_from_config,
    get_active_academic_period,
    usd_rate_from_config_value,
    infer_student_level,
    normalize_academic_year_label,
)
from models import (
    ScholarshipMapping,
    ScholarshipType,
    Student,
    SystemConfig,
    get_configured_workspaces,
    get_current_workspace,
    get_db,
    get_engine,
    get_static_lookups,
    open_workspace_session,
    write_audit,
)
from program_catalog import college_options, program_options
from security import read_upload_bounded, with_db_retry
from workspace_guard import (
    is_strict_workspace_mode,
    master_program_level,
    other_workspace,
    workspace_expected_level,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class ConfigUpdate(BaseModel):
    values: List[str]


class ActivePeriodUpdate(BaseModel):
    academic_year: str
    term: str


class UsdRateUpdate(BaseModel):
    usd_to_egp: float


def _upsert_system_config(db: Session, key: str, value: str) -> None:
    conf = db.query(SystemConfig).filter(SystemConfig.key == key).first()
    if conf:
        conf.value = value
    else:
        db.add(SystemConfig(key=key, value=value))


def get_db_config_list(db: Session, key: str, default_list: List[str]) -> List[str]:
    conf = db.query(SystemConfig).filter(SystemConfig.key == key).first()
    if conf:
        try:
            return json.loads(conf.value)
        except Exception as e:
            logger.warning("Failed to parse config '%s' as JSON: %s", key, e)
    return default_list


@router.get("")  # also without the slash: a redirect would lose the session cookie behind the proxy
@router.get("/", include_in_schema=False)
def get_lookups(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    from read_cache import get_or_compute

    def _compute():
        sch_map, db_colleges, db_years = with_db_retry(get_static_lookups)

        # One read for every setting this page needs (was six separate round trips).
        keys = [
            "VALID_COLLEGES", "VALID_LEVELS", "VALID_TERMS", "VALID_STATUSES",
            "ACTIVE_ACADEMIC_YEAR", "ACTIVE_TERM", "USD_TO_EGP",
        ]
        cfg = {
            r.key: r.value
            for r in with_db_retry(lambda: db.query(SystemConfig).filter(SystemConfig.key.in_(keys)).all())
        }

        def _cfg_list(key: str, default_list: List[str]) -> List[str]:
            raw = cfg.get(key)
            if raw is not None:
                try:
                    return json.loads(raw)
                except Exception as e:
                    logger.warning("Failed to parse config '%s' as JSON: %s", key, e)
            return default_list

        colleges = _cfg_list("VALID_COLLEGES", VALID_COLLEGES if VALID_COLLEGES else db_colleges)
        levels = _cfg_list("VALID_LEVELS", VALID_LEVELS)
        terms = _cfg_list("VALID_TERMS", VALID_TERMS)
        statuses = _cfg_list("VALID_STATUSES", VALID_STATUSES)
        active_period = active_period_from_config(cfg)

        years_set = {int(y) for y in (db_years or []) if y is not None}
        years_set.add(int(active_period["tx_year"]))
        years = sorted(years_set, reverse=True)

        return {
            "years": years,
            "colleges": colleges,
            "college_names": {c["code"]: c["name"] for c in college_options()},
            "programs": program_options(),
            "levels": levels,
            "terms": terms,
            "statuses": statuses,
            "scholarships": sch_map,
            "active_academic_year": active_period["academic_year"],
            "active_term": active_period["term"],
            "active_tx_year": active_period["tx_year"],
            "usd_to_egp": usd_rate_from_config_value(cfg.get("USD_TO_EGP")),
        }

    return get_or_compute(get_current_workspace(), "lookups", 120.0, _compute)


@router.get("/active-period")
def get_active_period_endpoint(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    return with_db_retry(lambda: get_active_academic_period(db))


@router.put("/active-period")
def update_active_period_endpoint(
    data: ActivePeriodUpdate,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        ay_label = normalize_academic_year_label(data.academic_year)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    valid_terms = get_db_config_list(db, "VALID_TERMS", VALID_TERMS)
    term_val = (data.term or "").strip()
    if term_val not in valid_terms:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid term '{term_val}'. Must be one of: {', '.join(valid_terms)}",
        )

    tx_year = academic_year_label_to_tx_year(ay_label, term_val)
    period_pairs = (
        ("ACTIVE_ACADEMIC_YEAR", ay_label),
        ("ACTIVE_TERM", term_val),
        ("DEFAULT_YEAR", str(tx_year)),
    )
    for k, v in period_pairs:
        _upsert_system_config(db, k, v)

    write_audit(
        db,
        current_user.username,
        "SET_ACTIVE_PERIOD",
        f"{ay_label} | {term_val}",
        f"tx_year={tx_year}",
    )
    db.commit()

    # Keep active academic period synchronized across both PG and UG databases
    current_ws = get_current_workspace()
    current_bind = None
    try:
        current_bind = db.get_bind()
    except Exception:
        pass
    for other_ws in get_configured_workspaces():
        if other_ws == current_ws:
            continue
        other_eng = get_engine(other_ws)
        if other_eng is None or other_eng is current_bind:
            continue
        try:
            with open_workspace_session(other_ws) as other_db:
                for k, v in period_pairs:
                    _upsert_system_config(other_db, k, v)
                other_db.commit()
        except Exception as exc:
            logger.warning("Failed to sync active period to workspace '%s': %s", other_ws, exc)

    get_dynamic_configs.cache_clear()
    get_static_lookups.cache_clear()

    return {
        "message": f"Active period set to {ay_label} · {term_val} ({tx_year}) for both PG and UG.",
        "academic_year": ay_label,
        "term": term_val,
        "tx_year": tx_year,
    }


@router.get("/usd-rate")
def get_usd_rate_endpoint(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    return {"usd_to_egp": with_db_retry(lambda: get_usd_to_egp_rate(db))}


@router.put("/usd-rate")
def update_usd_rate_endpoint(
    data: UsdRateUpdate,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    if data.usd_to_egp is None or float(data.usd_to_egp) <= 0:
        raise HTTPException(status_code=400, detail="USD exchange rate must be greater than 0.")
    rate_val = round(float(data.usd_to_egp), 4)
    _upsert_system_config(db, "USD_TO_EGP", str(rate_val))
    write_audit(
        db,
        current_user.username,
        "SET_USD_RATE",
        "USD_TO_EGP",
        f"1 USD = {rate_val:g} EGP",
    )
    db.commit()
    get_dynamic_configs.cache_clear()
    get_static_lookups.cache_clear()
    return {
        "usd_to_egp": rate_val,
        "message": f"USD exchange rate updated to 1 USD = {rate_val:,.4g} EGP.",
    }


@router.get("/manage")
def get_manageable_lookups(current_user=Depends(require_admin), db: Session = Depends(get_db)):
    _, db_colleges, _ = get_static_lookups()
    return {
        "VALID_COLLEGES": get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES if VALID_COLLEGES else db_colleges),
        "VALID_TERMS": get_db_config_list(db, "VALID_TERMS", VALID_TERMS),
        "VALID_STATUSES": get_db_config_list(db, "VALID_STATUSES", VALID_STATUSES),
    }


@router.put("/manage/{key}")
def update_lookup(key: str, data: ConfigUpdate, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    valid_keys = ["VALID_COLLEGES", "VALID_TERMS", "VALID_STATUSES"]
    if key not in valid_keys:
        raise HTTPException(status_code=400, detail="Invalid config key")

    conf = db.query(SystemConfig).filter(SystemConfig.key == key).first()
    new_value = json.dumps(data.values)

    if conf:
        conf.value = new_value
    else:
        db.add(SystemConfig(key=key, value=new_value))

    write_audit(db, current_user.username, "UPDATE_LOOKUP", f"key={key}", f"Updated {len(data.values)} values")
    db.commit()

    get_dynamic_configs.cache_clear()
    return {"message": "Config updated successfully", "key": key, "values": data.values}


@router.get("/scholarship_types")
def get_scholarship_types(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    types = with_db_retry(lambda: db.query(ScholarshipType).all())
    return [{"id": t.id, "name": t.name} for t in types]


@router.post("/scholarship_types")
def add_scholarship_type(data: dict, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    name = str(data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    new_type = ScholarshipType(name=name)
    db.add(new_type)
    db.flush()
    write_audit(db, current_user.username, "ADD_SCHOLARSHIP_TYPE", f"name={name}", "Added scholarship type")
    db.commit()
    get_static_lookups.cache_clear()
    return {"message": "Added", "id": new_type.id, "name": new_type.name}


@router.delete("/scholarship_types/{id}")
def delete_scholarship_type(id: int, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    st = db.get(ScholarshipType, id)
    if st:
        name = st.name
        db.delete(st)
        write_audit(db, current_user.username, "DELETE_SCHOLARSHIP_TYPE", f"id={id}", f"Deleted {name}")
        db.commit()
        get_static_lookups.cache_clear()
    return {"message": "Deleted"}


@router.get("/students/search")
def search_students(q: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    needle = f"%{escape_like(q)}%"
    # The Fawry directory search runs while the A/R search below hits the other DB.
    fawry_future = in_background(fawry_bridge.search_students, q, limit=20)
    query = db.query(Student).filter(
        or_(
            cast(Student.id, String).ilike(needle, escape="\\"),
            Student.name.ilike(needle, escape="\\"),
            Student.arabic_name.ilike(needle, escape="\\"),
            Student.email.ilike(needle, escape="\\"),
            Student.personal_email.ilike(needle, escape="\\"),
        )
    )
    local_students = with_db_retry(lambda: query.limit(20).all())
    fawry_matches = fawry_future.result()
    fawry_by_id = {fs.student_id: fs for fs in fawry_matches}
    by_id: dict[int, dict] = {}

    for fs in fawry_matches:
        by_id[fs.student_id] = {
            "id": fs.student_id,
            "name": fs.full_name or f"Student {fs.student_id}",
            "level": infer_student_level(fs.level, program=fs.program),
            "college": fs.college,
            "email": fs.email or f"student{fs.student_id}@nu.edu.eg",
        }

    local_by_id = {s.id: s for s in local_students}

    missing_fawry_ids = [s.id for s in local_students if s.id not in by_id]
    extra_fawry_future = (
        in_background(fawry_bridge.get_students_by_ids, missing_fawry_ids) if missing_fawry_ids else None
    )

    missing_local_ids = [sid for sid in fawry_by_id if sid not in local_by_id]
    if missing_local_ids:
        extra_locals = with_db_retry(
            lambda: db.query(Student).filter(Student.id.in_(missing_local_ids)).all()
        )
        for ls in extra_locals:
            local_by_id[ls.id] = ls

    for sid_k, entry in by_id.items():
        local_s = local_by_id.get(sid_k)
        if local_s:
            if local_s.level:
                entry["level"] = local_s.level
            if not entry["college"] and local_s.college:
                entry["college"] = local_s.college

    extra_fawry = extra_fawry_future.result() if extra_fawry_future else {}
    for s in local_students:
        if s.id not in by_id:
            merged = fawry_bridge.merge_student_view(s.id, s, extra_fawry)
            by_id[s.id] = {
                "id": s.id,
                "name": merged["name"],
                "level": merged.get("level"),
                "college": merged["college"],
                "email": merged["email"] or f"student{s.id}@nu.edu.eg",
            }

    if not is_strict_workspace_mode():
        return list(by_id.values())[:20]

    # Annotate results for smart cross-module redirect and include matches from the other DB
    sib = other_workspace()
    sib_code = workspace_expected_level(sib)
    sib_students: dict[int, Student] = {}
    current_bind = None
    try:
        current_bind = db.get_bind()
    except Exception:
        pass
    # Only look inside the other module's database for people who work there too; for
    # everyone else the shared record's (PG)/(UG) program tag still gives the redirect hint.
    sib_role = current_user.ug_role if sib == "ug" else current_user.pg_role
    can_read_sib = getattr(current_user, "is_primary_admin", False) or role_level(sib_role) > 0
    if can_read_sib and sib in get_configured_workspaces() and get_engine(sib) is not current_bind:
        try:
            with open_workspace_session(sib) as sib_db:
                sib_q = sib_db.query(Student).filter(
                    or_(
                        cast(Student.id, String).ilike(needle, escape="\\"),
                        Student.name.ilike(needle, escape="\\"),
                        Student.arabic_name.ilike(needle, escape="\\"),
                        Student.email.ilike(needle, escape="\\"),
                        Student.personal_email.ilike(needle, escape="\\"),
                    )
                ).limit(10).all()
                for ss in sib_q:
                    sib_students[ss.id] = ss
                all_fawry_ids = list(fawry_by_id.keys())
                missing_sib_ids = [sid for sid in all_fawry_ids if sid not in sib_students]
                if missing_sib_ids:
                    for ss in sib_db.query(Student).filter(Student.id.in_(missing_sib_ids)).all():
                        sib_students[ss.id] = ss
        except Exception:
            sib_students = {}

    extra_sib_fawry = (
        fawry_bridge.get_students_by_ids([sid for sid in sib_students if sid not in by_id and sid not in fawry_by_id])
        if sib_students
        else {}
    )
    for sid_s, sib_s in sib_students.items():
        if sid_s not in by_id:
            merged_sib = fawry_bridge.merge_student_view(sid_s, sib_s, extra_sib_fawry)
            by_id[sid_s] = {
                "id": sid_s,
                "name": merged_sib["name"],
                "level": merged_sib.get("level") or sib_code,
                "college": merged_sib["college"],
                "email": merged_sib["email"] or f"student{sid_s}@nu.edu.eg",
            }

    annotated: list[dict] = []
    for sid_k, item in by_id.items():
        in_curr = sid_k in local_by_id
        in_sib = sid_k in sib_students
        fs_obj = fawry_by_id.get(sid_k) or extra_fawry.get(sid_k) or extra_sib_fawry.get(sid_k)
        prog_lvl = master_program_level(fs_obj)

        if not in_curr and (in_sib or prog_lvl == sib_code):
            item["in_current_workspace"] = False
            item["other_workspace"] = sib
        else:
            item["in_current_workspace"] = in_curr
            item["other_workspace"] = None
        annotated.append(item)

    annotated.sort(key=lambda x: (0 if x.get("in_current_workspace") else (2 if x.get("other_workspace") else 1), str(x.get("id"))))
    return annotated[:20]


@router.get("/scholarship_mappings")
def get_scholarship_mappings(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    rows = with_db_retry(
        lambda: db.query(ScholarshipMapping, ScholarshipType.name)
        .outerjoin(ScholarshipType, ScholarshipMapping.scholarship_type_id == ScholarshipType.id)
        .all()
    )
    return [
        {
            "id": m.id,
            "charge_code": m.charge_code,
            "scholarship_type_name": st_name if st_name else "Unknown",
        }
        for m, st_name in rows
    ]


class ScholarshipMappingCreate(BaseModel):
    charge_code: str
    scholarship_type_id: int


@router.post("/scholarship_mappings")
def add_scholarship_mapping(
    data: ScholarshipMappingCreate,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    charge_code = data.charge_code.strip()
    if not charge_code:
        raise HTTPException(status_code=400, detail="Charge code cannot be empty.")

    st = db.query(ScholarshipType).filter(ScholarshipType.id == data.scholarship_type_id).first()
    if not st:
        raise HTTPException(status_code=400, detail="Invalid scholarship type.")

    existing = db.query(ScholarshipMapping).filter(ScholarshipMapping.charge_code == charge_code).first()
    if existing:
        raise HTTPException(status_code=400, detail="This charge code is already mapped.")

    db.add(ScholarshipMapping(charge_code=charge_code, scholarship_type_id=st.id))
    write_audit(db, current_user.username, "ADD_SCHOLARSHIP_MAPPING", charge_code, f"Mapped to {st.name}")
    db.commit()
    return {"message": "Mapping added"}


@router.post("/scholarship_mappings/upload")
def upload_scholarship_mappings(
    file: UploadFile = File(...),
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    contents = read_upload_bounded(file, max_bytes=10 * 1024 * 1024, allowed_exts=(".xlsx", ".xls"))
    try:
        df = pd.read_excel(io.BytesIO(contents))
    except Exception:
        logger.warning("Failed to parse scholarship mappings Excel upload")
        raise HTTPException(status_code=400, detail="Failed to parse Excel file.")

    if len(df.columns) < 2:
        raise HTTPException(status_code=400, detail="Excel file must have at least 2 columns: Charge Code and Scholarship Category.")

    scholarship_types = {s.name.strip().lower(): s.id for s in db.query(ScholarshipType).all()}
    existing_map = {m.charge_code: m for m in db.query(ScholarshipMapping).all()}

    added_count = 0
    updated_count = 0
    errors = []

    for i, row in df.iterrows():
        try:
            charge_code = str(row.iloc[0]).strip()
            category_name = str(row.iloc[1]).strip()

            if not charge_code or pd.isna(row.iloc[0]) or charge_code.lower() == "nan":
                continue

            matched_id = scholarship_types.get(category_name.lower())
            if not matched_id:
                errors.append(f"Row {i + 2}: Category '{category_name}' not found in system.")
                continue

            existing = existing_map.get(charge_code)
            if existing:
                if existing.scholarship_type_id != matched_id:
                    existing.scholarship_type_id = matched_id
                    updated_count += 1
            else:
                new_map = ScholarshipMapping(charge_code=charge_code, scholarship_type_id=matched_id)
                db.add(new_map)
                existing_map[charge_code] = new_map
                added_count += 1
        except Exception:
            errors.append(f"Row {i + 2}: Invalid row data.")

    write_audit(
        db,
        current_user.username,
        "UPLOAD_SCHOLARSHIP_MAPPINGS",
        "scholarship_mappings",
        f"Added {added_count}, updated {updated_count}",
    )
    db.commit()
    return {
        "message": f"Successfully mapped {added_count} new codes and updated {updated_count} existing codes.",
        "added": added_count,
        "updated": updated_count,
        "errors": errors,
    }


@router.delete("/scholarship_mappings/{mapping_id}")
def delete_scholarship_mapping(mapping_id: int, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    mapping = db.query(ScholarshipMapping).filter(ScholarshipMapping.id == mapping_id).first()
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")

    code = mapping.charge_code
    db.delete(mapping)
    write_audit(db, current_user.username, "DELETE_SCHOLARSHIP_MAPPING", f"id={mapping_id}", f"Deleted mapping {code}")
    db.commit()
    return {"message": "Mapping deleted"}
