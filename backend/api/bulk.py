import io
import datetime
import logging
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import Response
from sqlalchemy.orm import Session
from sqlalchemy import func

from models import get_db, Student, StudentStatus, StudentScholarship, ScholarshipType, ScholarshipMapping, Transaction, FinancialStatusHistory, write_audit, next_ref_block, get_static_lookups, note_transaction_years
from api.auth import get_current_user, require_editor
from api.lookups import get_db_config_list
import fawry_bridge
from concurrency import in_background
from config import VALID_COLLEGES, MAX_BULK_ROWS, get_config_value
from helpers import (
    new_batch_id,
    DEFAULT_CURRENCY,
    TUITION_TX_TYPES,
    normalize_currency,
    build_auto_discount_transactions,
    build_scholarship_recalc_transactions,
    bulk_insert_student_stubs,
    bulk_insert_transactions,
    clean_excel_str,
    get_active_academic_period,
    get_retroactive_scholarship_tx,
    get_semester_rank,
    infer_admit_year_from_student_id,
    infer_student_level,
    is_other_fees_mapping,
    load_policy_map_for_year,
    map_college_code,
    normalize_student_level,
    resolve_student_tuition_rate,
    resolve_student_tuition_rates,
    tx_year_to_academic_year_label,
)
from export_utils import dataframe_to_compressed_excel
from security import read_upload_bounded, safe_filename

logger = logging.getLogger(__name__)

router = APIRouter()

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

@router.get("/template/{b_type}")
def get_template(b_type: str, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if b_type not in TEMPLATES:
        raise HTTPException(status_code=400, detail="Invalid template type.")
    active_period = get_active_academic_period(db)
    row = dict(TEMPLATES[b_type])
    if "Date" in row:
        row["Date"] = datetime.date.today().isoformat()
    if "Term" in row:
        row["Term"] = active_period["term"]
    if "Year" in row:
        row["Year"] = active_period["tx_year"]

    df = pd.DataFrame([row])
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Template")
    tpl_fname = safe_filename(f"Tpl_{b_type}.xlsx", "Template.xlsx")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{tpl_fname}"'}
    )

@router.post("/upload")
def process_bulk_upload(
    b_type: str = Form(...),
    file: UploadFile = File(...),
    use_active_period: bool = Form(True),
    current_user = Depends(require_editor),
    db: Session = Depends(get_db)
):
    if b_type not in TEMPLATES:
        raise HTTPException(status_code=400, detail="Invalid bulk type.")

    contents = read_upload_bounded(file, max_bytes=25 * 1024 * 1024, allowed_exts=(".xlsx", ".xls"))
    try:
        # Cap reading at MAX_BULK_ROWS + 1 to prevent 7-minute hangs on 1M-row formatted Excel files
        df_raw = pd.read_excel(
            io.BytesIO(contents),
            nrows=MAX_BULK_ROWS + 1,
            dtype={
                "Mobile": str,
                "mobile": str,
                "Phone": str,
                "phone": str,
                "Guardian Mobile": str,
                "Guardian_Mobile": str,
                "guardian_mobile": str,
                "National ID": str,
                "National_ID": str,
                "national_id": str,
            },
        )
        # Drop completely empty rows caused by Excel formatting
        df_raw.dropna(how='all', inplace=True)
    except Exception:
        logger.warning("Failed to read Excel upload for bulk type %s", b_type)
        raise HTTPException(status_code=400, detail="Failed to read Excel file.")
        
    df_raw.columns = [str(c).strip() for c in df_raw.columns]
    
    for col in ["Amount","Hours","Billing Hours","Credit Hours","CH","Total Hours","Remedial_Hours","Remedial Hours","Remedial CH","Remedial","Hours_Delta","Fee Amount","Debit","Credit","New_Price_Per_Hr"]:
        if col in df_raw.columns:
            df_raw[col] = pd.to_numeric(
                df_raw[col].astype(str).str.replace(",","").str.strip(), errors="coerce"
            ).fillna(0.0)
            
    if len(df_raw) > MAX_BULK_ROWS:
        raise HTTPException(status_code=400, detail=f"File has {len(df_raw)} rows — limit is {MAX_BULK_ROWS}. Split the file.")
        
    batch_id = new_batch_id("BCH")
    total = len(df_raw)
    
    student_ids_in_file = []
    for col in ["ID", "id", "Student ID", "student id"]:
        if col in df_raw.columns:
            student_ids_in_file = df_raw[col].dropna().astype(int).unique().tolist()
            break
            
    fawry_dir = fawry_bridge.get_student_directory()
    if student_ids_in_file:
        # Chunk the IN clause (500 per batch for SQLite/Turso bind-limit safety)
        all_students = {}
        student_objs = {}
        chunk_size = 500
        for i in range(0, len(student_ids_in_file), chunk_size):
            chunk = student_ids_in_file[i:i+chunk_size]
            for s in db.query(Student).filter(Student.id.in_(chunk)).all():
                all_students[s.id] = s.price_per_hr
                student_objs[s.id] = s
        missing_fawry_stub_rows = [
            {
                "id": int(sid),
                "level": infer_student_level(None, program=fawry_dir[int(sid)].program),
                "price_per_hr": 0.0,
                "admit_year": infer_admit_year_from_student_id(int(sid)),
            }
            for sid in student_ids_in_file
            if int(sid) not in all_students and int(sid) in fawry_dir
        ]
        if missing_fawry_stub_rows:
            bulk_insert_student_stubs(db, missing_fawry_stub_rows)
            for row_d in missing_fawry_stub_rows:
                all_students[row_d["id"]] = 0.0
                student_objs[row_d["id"]] = Student(
                    id=row_d["id"],
                    level=row_d["level"],
                    price_per_hr=0.0,
                    admit_year=row_d["admit_year"],
                )
    else:
        all_students = {}
        student_objs = {}
    active_period = get_active_academic_period(db)
    failed = []
    success = 0
    extra_summary = {}
    
    if b_type == "Update Student Rates":
        # Only the students in the file (stubs inserted above are already visible here).
        full_students = {}
        rate_ids = [int(x) for x in student_ids_in_file]
        for i in range(0, len(rate_ids), 500):
            full_students.update({s.id: s for s in db.query(Student).filter(Student.id.in_(rate_ids[i:i + 500])).all()})
        for i, row in df_raw.iterrows():
            rid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            if rid <= 0 or rid not in full_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
            else:
                try:
                    new_rate = _safe_float(row.get("New_Price_Per_Hr"))
                    if full_students[rid].price_per_hr != new_rate:
                        full_students[rid].price_per_hr = new_rate
                        success += 1
                except Exception as e:
                    orig["Error Reason"] = str(e)
                    failed.append(orig)
                    
        if success > 0:
            write_audit(db, current_user.username, "BULK_RATE_UPDATE", "batch", f"{success} students updated")
            db.commit()

    elif b_type in ("Update Student Master Data", "Update Student Level"):
        valid_colleges = get_db_config_list(db, "VALID_COLLEGES", VALID_COLLEGES)
        has_master = fawry_bridge.has_student_master_table()

        def _norm_hdr(col_name: object) -> str:
            return "_".join(str(col_name).strip().lower().replace("-", "_").replace("/", " ").split())

        hdr_lookup = {_norm_hdr(c): c for c in df_raw.columns}

        def _get_cell(row_obj, aliases: tuple[str, ...]):
            for alias in aliases:
                orig_col = hdr_lookup.get(alias)
                if orig_col is not None:
                    val = row_obj.get(orig_col)
                    if val is not None and not pd.isna(val):
                        return val
            return None

        def _parse_bool_cell(val) -> bool:
            s = str(val).strip().lower()
            if s in {"true", "yes", "1", "y"}:
                return True
            if s in {"false", "no", "0", "n"}:
                return False
            raise ValueError(f"Invalid boolean '{val}' (expected Yes/No or True/False)")

        def _clean_mobile(val) -> str | None:
            s = clean_excel_str(val)
            if not s:
                return None
            if len(s) == 10 and s.isdigit() and s[:2] in {"10", "11", "12", "15"}:
                return f"0{s}"
            return s

        local_by_id: dict[int, dict] = {}
        master_by_id: dict[int, dict] = {}
        updated_field_names: set[str] = set()

        for _, row in df_raw.iterrows():
            raw_id = _get_cell(row, ("id", "student_id"))
            try:
                rid = int(float(str(raw_id).strip())) if raw_id is not None and str(raw_id).strip() != "" else 0
            except (ValueError, TypeError):
                rid = 0
            orig = row.to_dict()
            if rid <= 0 or rid not in all_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
                continue

            local_fields: dict = {}
            master_fields: dict = {}
            try:
                raw_lvl = clean_excel_str(_get_cell(row, ("level", "academic_level")))
                if raw_lvl is not None:
                    norm_lvl = normalize_student_level(raw_lvl)
                    if not norm_lvl:
                        raise ValueError(f"Invalid level '{raw_lvl}' (expected PG or UG)")
                    local_fields["level"] = norm_lvl

                raw_nat = clean_excel_str(_get_cell(row, ("nationality",)))
                if raw_nat is not None:
                    local_fields["nationality"] = raw_nat

                raw_arabic = clean_excel_str(_get_cell(row, ("arabic_name",)))
                if raw_arabic is not None:
                    local_fields["arabic_name"] = raw_arabic

                raw_personal_email = clean_excel_str(_get_cell(row, ("personal_email",)))
                if raw_personal_email is not None:
                    local_fields["personal_email"] = raw_personal_email

                raw_guardian = clean_excel_str(_get_cell(row, ("guardian_name",)))
                if raw_guardian is not None:
                    local_fields["guardian_name"] = raw_guardian

                raw_guardian_mob = _clean_mobile(_get_cell(row, ("guardian_mobile",)))
                if raw_guardian_mob is not None:
                    local_fields["guardian_mobile"] = raw_guardian_mob

                raw_admit = clean_excel_str(_get_cell(row, ("admit_year",)))
                if raw_admit is not None:
                    try:
                        admit_val = int(float(raw_admit))
                    except (ValueError, TypeError) as exc:
                        raise ValueError(f"Invalid Admit Year '{raw_admit}'") from exc
                    if admit_val <= 1900:
                        raise ValueError(f"Invalid Admit Year '{raw_admit}'")
                    local_fields["admit_year"] = admit_val

                raw_bd = _get_cell(row, ("birth_date",))
                if raw_bd is not None and str(raw_bd).strip() != "":
                    bd_parsed = pd.to_datetime(raw_bd, errors="coerce")
                    if pd.isna(bd_parsed):
                        raise ValueError(f"Invalid Birth Date '{raw_bd}'")
                    local_fields["birth_date"] = bd_parsed.date()

                raw_price = _get_cell(row, ("price_per_hr", "new_price_per_hr", "custom_price_per_hr"))
                if raw_price is not None and str(raw_price).strip() != "":
                    try:
                        p_val = float(str(raw_price).replace(",", "").strip())
                    except (ValueError, TypeError) as exc:
                        raise ValueError(f"Invalid Price Per Hr '{raw_price}'") from exc
                    if p_val < 0:
                        raise ValueError("Price Per Hr cannot be negative")
                    local_fields["price_per_hr"] = p_val

                raw_custom = clean_excel_str(_get_cell(row, ("use_custom_rate",)))
                if raw_custom is not None:
                    local_fields["use_custom_rate"] = _parse_bool_cell(raw_custom)

                raw_sp_flag = clean_excel_str(_get_cell(row, ("is_sponsored",)))
                if raw_sp_flag is not None:
                    is_sp_val = _parse_bool_cell(raw_sp_flag)
                    local_fields["is_sponsored"] = is_sp_val
                    if not is_sp_val:
                        local_fields["sponsor_name"] = None

                raw_sp_name = clean_excel_str(_get_cell(row, ("sponsor_name",)))
                if raw_sp_name is not None:
                    local_fields["sponsor_name"] = raw_sp_name

                raw_sib = clean_excel_str(_get_cell(row, ("sibling_id",)))
                if raw_sib is not None:
                    try:
                        sib_val = int(float(raw_sib))
                    except (ValueError, TypeError) as exc:
                        raise ValueError(f"Invalid Sibling ID '{raw_sib}'") from exc
                    if sib_val == rid:
                        raise ValueError("Student cannot be their own sibling")
                    if sib_val > 0:
                        local_fields["sibling_id"] = sib_val

                raw_notes = clean_excel_str(_get_cell(row, ("general_notes",)))
                if raw_notes is not None:
                    local_fields["general_notes"] = raw_notes

                # Identity fields (routed to student_master when connected, else local Student table)
                raw_name = clean_excel_str(_get_cell(row, ("name", "full_name")))
                if raw_name is not None:
                    if has_master:
                        master_fields["full_name"] = raw_name
                    else:
                        local_fields["name"] = raw_name

                raw_college = clean_excel_str(_get_cell(row, ("college", "department")))
                if raw_college is not None:
                    mapped_college = map_college_code(raw_college, valid_colleges)
                    if mapped_college not in valid_colleges:
                        raise ValueError(f"Invalid college '{raw_college}' -> '{mapped_college}'")
                    if has_master:
                        master_fields["college"] = mapped_college
                    else:
                        local_fields["college"] = mapped_college

                raw_program = clean_excel_str(_get_cell(row, ("program",)))
                if raw_program is not None:
                    if has_master:
                        master_fields["program"] = raw_program
                    else:
                        local_fields["program"] = raw_program

                raw_email = clean_excel_str(_get_cell(row, ("email", "university_email")))
                if raw_email is not None:
                    if has_master:
                        master_fields["email"] = raw_email
                    else:
                        local_fields["email"] = raw_email

                raw_mobile = _clean_mobile(_get_cell(row, ("mobile", "phone")))
                if raw_mobile is not None:
                    if has_master:
                        master_fields["mobile"] = raw_mobile
                    else:
                        local_fields["mobile"] = raw_mobile

                raw_nid = clean_excel_str(_get_cell(row, ("national_id",)))
                if raw_nid is not None:
                    if has_master:
                        master_fields["national_id"] = raw_nid
                    else:
                        local_fields["national_id"] = raw_nid

                if not local_fields and not master_fields:
                    raise ValueError("No updatable fields provided in row")
            except ValueError as exc:
                orig["Error Reason"] = str(exc)
                failed.append(orig)
                continue

            if local_fields:
                local_by_id.setdefault(rid, {}).update(local_fields)
                updated_field_names.update(local_fields.keys())
            if master_fields:
                master_entry = master_by_id.setdefault(rid, {"student_id": rid})
                master_entry.update(master_fields)
                updated_field_names.update(master_fields.keys())
            success += 1

        if success > 0:
            if local_by_id:
                col_attr_map = {col_name: getattr(Student, col_name) for col_name in {
                    k for vals in local_by_id.values() for k in vals
                }}
                grouped_updates: dict[tuple, list[int]] = {}
                for sid_k, vals_dict in local_by_id.items():
                    sig = tuple(sorted(vals_dict.items()))
                    grouped_updates.setdefault(sig, []).append(sid_k)
                for sig, sid_list in grouped_updates.items():
                    update_payload = {col_attr_map[k]: v for k, v in sig}
                    for i in range(0, len(sid_list), 500):
                        chunk = sid_list[i:i + 500]
                        db.query(Student).filter(Student.id.in_(chunk)).update(
                            update_payload,
                            synchronize_session=False,
                        )
            if master_by_id:
                fawry_bridge.bulk_update_student_master(list(master_by_id.values()))
            write_audit(
                db,
                current_user.username,
                "BULK_MASTER_DATA_UPDATE",
                batch_id,
                f"{success} row(s) updated; fields={','.join(sorted(updated_field_names))}",
            )
            db.commit()
            get_static_lookups.cache_clear()

    elif b_type == "Bulk Academic Status":
        histories = []
        
        # Pre-group by term and year to execute bulk deletes and prevent N+1 performance issues
        to_delete = {}
        for i, row in df_raw.iterrows():
            rid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            if rid > 0 and rid in all_students:
                term_v = str(row.get("Term", _default_term()))
                year_v = int(row.get("Year")) if pd.notnull(row.get("Year")) else _default_year()
                key = (term_v, year_v)
                if key not in to_delete: to_delete[key] = set()
                to_delete[key].add(rid)

        for (t, y), sids in to_delete.items():
            sid_list = list(sids)
            for chunk_idx in range(0, len(sid_list), 1000):
                chunk = sid_list[chunk_idx:chunk_idx+1000]
                db.query(StudentStatus).filter(
                    StudentStatus.term == t,
                    StudentStatus.academic_year == y,
                    StudentStatus.student_id.in_(chunk)
                ).delete(synchronize_session=False)
        
        for i, row in df_raw.iterrows():
            rid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            if rid <= 0 or rid not in all_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
            else:
                try:
                    term_v = str(row.get("Term", _default_term()))
                    year_v = int(row.get("Year")) if pd.notnull(row.get("Year")) else _default_year()
                    status_v = str(row.get("Academic_Status", "Active")).strip()
                    
                    history = StudentStatus(
                        student_id=rid,
                        status=status_v,
                        term=term_v,
                        academic_year=year_v,
                    )
                    histories.append(history)
                    success += 1
                except Exception as e:
                    orig["Error Reason"] = str(e)
                    failed.append(orig)
        
        if success > 0:
            db.add_all(histories)
            write_audit(db, current_user.username, "BULK_STATUS_UPDATE", "batch", f"{success} statuses updated")
            db.commit()

    elif b_type == "Bulk Financial Status":
        histories = []
        for i, row in df_raw.iterrows():
            rid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            if rid <= 0 or rid not in all_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
            else:
                try:
                    term_v = str(row.get("Term", _default_term()))
                    year_v = int(row.get("Year")) if pd.notnull(row.get("Year")) else _default_year()
                    status_v = str(row.get("Financial_Status", "Good Standing")).strip()
                    comment_v = str(row.get("Comment", "")).strip()
                    
                    history = FinancialStatusHistory(
                        student_id=rid,
                        status=status_v,
                        comment=comment_v,
                        term=term_v,
                        academic_year=year_v,
                        created_by=current_user.username
                    )
                    histories.append(history)
                    success += 1
                except Exception as e:
                    orig["Error Reason"] = str(e)
                    failed.append(orig)
        
        if success > 0:
            db.add_all(histories)
            write_audit(db, current_user.username, "BULK_FIN_STATUS_UPDATE", "batch", f"{success} financial statuses updated")
            db.commit()

    elif b_type == "Bulk Siblings":
        full_students = {}
        for i in range(0, len(student_ids_in_file), 500):
            chunk = student_ids_in_file[i:i + 500]
            for s in db.query(Student).filter(Student.id.in_(chunk)).all():
                full_students[s.id] = s

        sib_col = "Sibling_ID" if "Sibling_ID" in df_raw.columns else ("Sibling ID" if "Sibling ID" in df_raw.columns else None)
        raw_sib_ids = set()
        if sib_col:
            for val in df_raw[sib_col].dropna().tolist():
                try:
                    sv = int(float(str(val).strip()))
                    if sv > 0:
                        raw_sib_ids.add(sv)
                except (ValueError, TypeError):
                    pass
        valid_sib_ids = set(fawry_dir.keys())
        sib_id_list = list(raw_sib_ids)
        for i in range(0, len(sib_id_list), 500):
            chunk = sib_id_list[i:i + 500]
            for (sid_found,) in db.query(Student.id).filter(Student.id.in_(chunk)).all():
                valid_sib_ids.add(sid_found)

        for i, row in df_raw.iterrows():
            rid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            if rid <= 0 or rid not in full_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
                continue

            raw_sib = row.get(sib_col) if sib_col else None
            if pd.isna(raw_sib) or str(raw_sib).strip() in ("", "0", "0.0", "None"):
                new_sib = None
            else:
                try:
                    new_sib = int(float(str(raw_sib).strip()))
                except (ValueError, TypeError):
                    orig["Error Reason"] = f"Invalid Sibling_ID: {raw_sib}"
                    failed.append(orig)
                    continue
                if new_sib == rid:
                    orig["Error Reason"] = "Student cannot be their own sibling"
                    failed.append(orig)
                    continue
                if new_sib not in valid_sib_ids:
                    orig["Error Reason"] = f"Sibling ID {new_sib} not found in database"
                    failed.append(orig)
                    continue

            full_students[rid].sibling_id = new_sib
            success += 1

        if success > 0:
            write_audit(db, current_user.username, "BULK_SIBLINGS_UPDATE", batch_id, f"{success} sibling links updated")
            db.commit()

    elif b_type == "Bulk Sponsors":
        full_students = {}
        for i in range(0, len(student_ids_in_file), 500):
            chunk = student_ids_in_file[i:i + 500]
            for s in db.query(Student).filter(Student.id.in_(chunk)).all():
                full_students[s.id] = s

        for i, row in df_raw.iterrows():
            rid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            if rid <= 0 or rid not in full_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
                continue

            raw_flag = row.get("Is_Sponsored", row.get("Is Sponsored", False))
            is_sp = str(raw_flag).strip().lower() in ("true", "yes", "1", "y") if pd.notna(raw_flag) else False
            raw_name = row.get("Sponsor_Name", row.get("Sponsor Name", None))
            sp_name = str(raw_name).strip() if pd.notna(raw_name) and str(raw_name).strip() not in ("", "nan", "None") else None

            full_students[rid].is_sponsored = is_sp
            full_students[rid].sponsor_name = sp_name if is_sp else None
            success += 1

        if success > 0:
            write_audit(db, current_user.username, "BULK_SPONSORS_UPDATE", batch_id, f"{success} sponsors updated")
            db.commit()

    elif b_type == "Bulk Scholarships":
        types = db.query(ScholarshipType).all()
        sch_map = {str(t.name).lower().strip(): t.id for t in types}
        
        new_schs = []
        txns = []
        
        start = next_ref_block(db, total * 2 + 100)
        ctr = start
        
        # Pre-fetch existing scholarships, billed tuition, and SCH-% discounts in chunks of 500 (zero N+1 queries)
        all_schs = []
        net_billed_map = {}
        existing_disc_map = {}
        if student_ids_in_file:
            for i in range(0, len(student_ids_in_file), 500):
                chunk = student_ids_in_file[i:i+500]
                all_schs.extend(
                    db.query(StudentScholarship).filter(StudentScholarship.student_id.in_(chunk)).all()
                )
                tuition_rows = (
                    db.query(
                        Transaction.student_id, Transaction.term, Transaction.academic_year,
                        func.sum(Transaction.debit - Transaction.credit)
                    )
                    .filter(
                        Transaction.student_id.in_(chunk),
                        Transaction.transaction_type.in_([
                            "Invoice", "Bulk Invoices (Tuition)",
                            "Credit Hours Adjustment", "Credit Hours Adjustments",
                        ]),
                    )
                    .group_by(Transaction.student_id, Transaction.term, Transaction.academic_year)
                    .all()
                )
                for sid_r, t_r, y_r, val_r in tuition_rows:
                    net_billed_map[(sid_r, str(t_r), int(y_r))] = float(val_r or 0.0)

                disc_rows = (
                    db.query(
                        Transaction.student_id, Transaction.term, Transaction.academic_year,
                        Transaction.scholarship_type_id,
                        func.sum(Transaction.credit - Transaction.debit)
                    )
                    .filter(
                        Transaction.student_id.in_(chunk),
                        Transaction.reference_no.like("SCH-%"),
                        Transaction.scholarship_type_id.isnot(None),
                    )
                    .group_by(
                        Transaction.student_id, Transaction.term,
                        Transaction.academic_year, Transaction.scholarship_type_id
                    )
                    .all()
                )
                for sid_r, t_r, y_r, st_r, val_r in disc_rows:
                    existing_disc_map[(sid_r, str(t_r), int(y_r), st_r)] = float(val_r or 0.0)
                
        existing_schs = {(s.student_id, s.scholarship_type_id, str(s.term), int(s.academic_year)): s for s in all_schs}
        active_pcts_by_term = {}
        for s in all_schs:
            if s.is_active:
                tkey = (s.student_id, str(s.term), int(s.academic_year))
                active_pcts_by_term.setdefault(tkey, {})[s.scholarship_type_id] = float(s.percentage or 0.0)

        for i, row in df_raw.iterrows():
            sid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            if sid <= 0 or sid not in all_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
                continue
                
            s_n = str(row.get("Scholarship Name", "")).strip()
            s_id = sch_map.get(s_n.lower())
            pct = _safe_float(row.get("Percentage"))
            
            if not s_id:
                orig["Error Reason"] = f"Unknown Scholarship Name: {s_n}"
                failed.append(orig)
                continue
                
            term_v = str(row.get("Term", _default_term())).strip()
            year_v = int(row.get("Year")) if pd.notnull(row.get("Year")) else _default_year()
            tkey = (sid, term_v, year_v)
            
            try:
                term_pcts = active_pcts_by_term.setdefault(tkey, {})
                other_pct = sum(p for st_id, p in term_pcts.items() if st_id != s_id)
                capped_pct = min(max(pct, 0.0), max(0.0, 100.0 - other_pct))
                is_sch_active = capped_pct > 0.0

                existing = existing_schs.get((sid, s_id, term_v, year_v))
                if existing:
                    existing.percentage = capped_pct if is_sch_active else pct
                    existing.is_active = is_sch_active
                    existing.internal_note = f"Imported from {batch_id}"
                else:
                    new_sch = StudentScholarship(
                        student_id=sid,
                        scholarship_type_id=s_id,
                        percentage=capped_pct if is_sch_active else pct,
                        term=term_v,
                        academic_year=year_v,
                        is_active=is_sch_active,
                        internal_note=f"Imported from {batch_id}"
                    )
                    new_schs.append(new_sch)
                    existing_schs[(sid, s_id, term_v, year_v)] = new_sch

                if is_sch_active:
                    term_pcts[s_id] = capped_pct
                else:
                    term_pcts.pop(s_id, None)

                tx = get_retroactive_scholarship_tx(
                    db, sid, term_v, year_v,
                    s_id, s_n, capped_pct if is_sch_active else 0.0, ctr,
                    batch_id=batch_id,
                    pre_fetched_net_billed=net_billed_map.get(tkey, 0.0),
                    pre_fetched_other_pct=other_pct,
                    pre_fetched_existing_disc=existing_disc_map.get((sid, term_v, year_v, s_id), 0.0),
                )
                if tx:
                    txns.append(tx)
                    existing_disc_map[(sid, term_v, year_v, s_id)] = (
                        existing_disc_map.get((sid, term_v, year_v, s_id), 0.0) + (tx.credit - tx.debit)
                    )
                    ctr += 1
                elif not existing:
                    txns.append(Transaction(
                        student_id=sid,
                        reference_no=f"SCH-ASSIGN-{ctr:06d}",
                        batch_id=batch_id,
                        scholarship_type_id=s_id,
                        transaction_type="Bulk Scholarships",
                        description=f"Assigned {s_n} ({capped_pct:.1f}%) - No Retroactive Invoice",
                        term=term_v,
                        academic_year=year_v,
                        entry_date=datetime.date.today()
                    ))
                    ctr += 1
                success += 1
            except Exception as e:
                orig["Error Reason"] = str(e)
                failed.append(orig)
                
        if success > 0:
            if txns:
                fawry_bridge.assert_periods_unlocked([tx.entry_date for tx in txns])
            try:
                if new_schs:
                    db.add_all(new_schs)
                if txns:
                    bulk_insert_transactions(db, txns)
                write_audit(db, current_user.username, "BULK_SCHOLARSHIP_ASSIGN", batch_id, f"{success} scholarships assigned")
                db.commit()
                note_transaction_years(txns)
            except Exception:
                db.rollback()
                logger.exception("Database error during bulk scholarship save (batch=%s)", batch_id)
                raise HTTPException(status_code=500, detail="Database error during bulk save.")

    elif b_type == "Bulk Invoices (Tuition)":
        hours_col = next(
            (c for c in ["Hours", "Billing Hours", "Credit Hours", "CH", "Total Hours"] if c in df_raw.columns),
            "Hours",
        )
        remedial_col = next(
            (c for c in ["Remedial_Hours", "Remedial Hours", "Remedial CH", "Remedial"] if c in df_raw.columns),
            None,
        )
        policy_maps_cache = {}
        latest_holds = {}
        existing_tuition_map = {}
        pre_fetched_schs = {}
        existing_disc_map = {}

        if student_ids_in_file:
            for i in range(0, len(student_ids_in_file), 500):
                chunk = student_ids_in_file[i:i + 500]
                subq = db.query(
                    FinancialStatusHistory.student_id,
                    func.max(FinancialStatusHistory.created_at).label("max_date"),
                ).filter(
                    FinancialStatusHistory.student_id.in_(chunk)
                ).group_by(FinancialStatusHistory.student_id).subquery()

                holds = db.query(FinancialStatusHistory).join(
                    subq,
                    (FinancialStatusHistory.student_id == subq.c.student_id)
                    & (FinancialStatusHistory.created_at == subq.c.max_date),
                ).all()
                for h in holds:
                    latest_holds[h.student_id] = h

                tuition_rows = (
                    db.query(
                        Transaction.student_id,
                        Transaction.term,
                        Transaction.academic_year,
                        func.coalesce(func.sum(Transaction.hours_change), 0.0),
                        func.coalesce(func.sum(Transaction.remedial_hours_change), 0.0),
                        func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0),
                        func.count(Transaction.id),
                    )
                    .filter(
                        Transaction.student_id.in_(chunk),
                        Transaction.transaction_type.in_(TUITION_TX_TYPES),
                    )
                    .group_by(Transaction.student_id, Transaction.term, Transaction.academic_year)
                    .all()
                )
                for sid_r, t_r, y_r, hrs_r, rem_hrs_r, billed_r, cnt_r in tuition_rows:
                    existing_tuition_map[(int(sid_r), str(t_r), int(y_r))] = (
                        float(hrs_r or 0.0),
                        float(rem_hrs_r or 0.0),
                        float(billed_r or 0.0),
                        int(cnt_r or 0),
                    )

                sch_rows = (
                    db.query(StudentScholarship, ScholarshipType)
                    .join(ScholarshipType)
                    .filter(
                        StudentScholarship.student_id.in_(chunk),
                        StudentScholarship.is_active == True,
                    )
                    .order_by(StudentScholarship.id.asc())
                    .all()
                )
                for ss, st_type in sch_rows:
                    key = (ss.student_id, str(ss.term), int(ss.academic_year))
                    pre_fetched_schs.setdefault(key, []).append({
                        "scholarship_type_id": ss.scholarship_type_id,
                        "name": st_type.name,
                        "percentage": float(ss.percentage or 0.0),
                        "internal_note": ss.internal_note,
                    })

                disc_rows = (
                    db.query(
                        Transaction.student_id,
                        Transaction.term,
                        Transaction.academic_year,
                        Transaction.scholarship_type_id,
                        func.coalesce(func.sum(Transaction.credit - Transaction.debit), 0.0),
                    )
                    .filter(
                        Transaction.student_id.in_(chunk),
                        Transaction.reference_no.like("SCH-%"),
                        Transaction.scholarship_type_id.isnot(None),
                    )
                    .group_by(
                        Transaction.student_id,
                        Transaction.term,
                        Transaction.academic_year,
                        Transaction.scholarship_type_id,
                    )
                    .all()
                )
                for sid_r, t_r, y_r, st_r, val_r in disc_rows:
                    existing_disc_map.setdefault((int(sid_r), str(t_r), int(y_r)), {})[int(st_r)] = float(val_r or 0.0)

        sch_name_map = {s.id: s.name for s in db.query(ScholarshipType).all()}
        pending_txs = []
        seen_student_terms = set()
        invoiced_count = 0
        recalculated_count = 0
        unchanged_count = 0
        scholarship_adjustments_count = 0

        for i, row in df_raw.iterrows():
            sid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()

            if sid <= 0 or sid not in student_objs:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
                continue

            student = student_objs[sid]
            regular_hours = _safe_float(row.get(hours_col), default=0.0)
            remedial_hours = _safe_float(row.get(remedial_col), default=0.0) if remedial_col else 0.0
            if regular_hours < 0 or remedial_hours < 0:
                orig["Error Reason"] = "Billing hours and remedial hours cannot be negative"
                failed.append(orig)
                continue
            total_uploaded_hours = round(regular_hours + remedial_hours, 4)

            if use_active_period:
                term_v = active_period["term"]
                year_v = int(active_period["tx_year"])
                ay_label = active_period["academic_year"]
            else:
                raw_term = row.get("Term")
                raw_year = row.get("Year")
                term_v = (
                    str(raw_term).strip()
                    if pd.notna(raw_term) and str(raw_term).strip() not in ("", "nan", "None")
                    else active_period["term"]
                )
                if pd.notna(raw_year) and str(raw_year).strip() not in ("", "nan", "None"):
                    try:
                        year_v = int(float(str(raw_year).strip()))
                    except ValueError:
                        year_v = int(active_period["tx_year"])
                else:
                    year_v = int(active_period["tx_year"])
                ay_label = tx_year_to_academic_year_label(term_v, year_v)

            st_term_key = (sid, term_v, year_v)
            if st_term_key in seen_student_terms:
                orig["Error Reason"] = f"Duplicate row for student {sid} in {term_v} {year_v}"
                failed.append(orig)
                continue
            seen_student_terms.add(st_term_key)

            existing_total_hours, existing_remedial_hours, existing_tuition, tx_count = existing_tuition_map.get(
                st_term_key, (0.0, 0.0, 0.0, 0)
            )

            if tx_count == 0:
                latest_status = latest_holds.get(sid)
                if latest_status and latest_status.status == "Financial Hold":
                    hold_rank = get_semester_rank(latest_status.term, latest_status.academic_year)
                    inv_rank = get_semester_rank(term_v, year_v)
                    if inv_rank > hold_rank:
                        orig["Error Reason"] = f"Financial Hold from {latest_status.term} {latest_status.academic_year}"
                        failed.append(orig)
                        continue

            if ay_label not in policy_maps_cache:
                policy_maps_cache[ay_label] = load_policy_map_for_year(db, ay_label)

            fs = fawry_dir.get(sid)
            eff_college = student.college or (fs.college if fs else None)
            eff_program = student.program or (fs.program if fs else None)
            eff_level = infer_student_level(student.level, program=eff_program)
            eff_nationality = student.nationality or (getattr(fs, "nationality", None) if fs else None)
            rate_target = student
            if (
                eff_college != student.college
                or eff_level != student.level
                or eff_program != student.program
                or eff_nationality != student.nationality
            ):
                from types import SimpleNamespace
                rate_target = SimpleNamespace(
                    id=sid,
                    college=eff_college,
                    level=eff_level,
                    program=eff_program,
                    nationality=eff_nationality,
                    admit_year=student.admit_year,
                    price_per_hr=student.price_per_hr,
                    use_custom_rate=bool(getattr(student, "use_custom_rate", False)),
                )
            rates = resolve_student_tuition_rates(rate_target, ay_label, policy_maps_cache[ay_label])
            regular_rate = rates["regular_rate"]
            remedial_rate = rates["remedial_rate"]
            currency = rates["currency"]

            if regular_hours > 0 and regular_rate is None:
                orig["Error Reason"] = (
                    f"Missing {currency} tuition rate for college '{eff_college}' "
                    f"level '{eff_level or 'UNSET'}' cohort '{student.admit_year or 'UNSET'}' in {ay_label}"
                )
                failed.append(orig)
                continue
            if remedial_hours > 0 and remedial_rate is None:
                orig["Error Reason"] = (
                    f"Missing {currency} remedial tuition rate for college '{eff_college}' "
                    f"level '{eff_level or 'UNSET'}' in {ay_label}"
                )
                failed.append(orig)
                continue

            entry_date = pd.to_datetime(row.get("Date", datetime.datetime.now()), errors="coerce")
            entry_date = entry_date.date() if pd.notna(entry_date) else datetime.date.today()

            target_tuition = round(
                regular_hours * float(regular_rate or 0.0)
                + remedial_hours * float(remedial_rate or 0.0),
                2,
            )
            hours_delta = round(total_uploaded_hours - existing_total_hours, 4)
            remedial_delta = round(remedial_hours - existing_remedial_hours, 4)
            tuition_delta = round(target_tuition - existing_tuition, 2)

            if remedial_hours > 0:
                rate_summary = (
                    f"{regular_hours:g} CH @ {float(regular_rate or 0.0):,.2f} {currency} + "
                    f"{remedial_hours:g} Remedial CH @ {float(remedial_rate or 0.0):,.2f} {currency}"
                )
            else:
                rate_summary = f"{regular_hours:g} CH @ {float(regular_rate or 0.0):,.2f} {currency}"

            if tx_count == 0:
                if total_uploaded_hours > 0:
                    pending_txs.append((
                        "INV",
                        Transaction(
                            reference_no="",
                            batch_id=batch_id,
                            student_id=sid,
                            scholarship_type_id=None,
                            transaction_type="Bulk Invoices (Tuition)",
                            description=f"Tuition Invoice ({rate_summary} | {ay_label})",
                            debit=target_tuition,
                            credit=0.0,
                            currency=currency,
                            hours_change=total_uploaded_hours,
                            remedial_hours_change=remedial_hours,
                            entry_date=entry_date,
                            term=term_v,
                            academic_year=year_v,
                        ),
                    ))
                    invoiced_count += 1
                else:
                    unchanged_count += 1
            else:
                if abs(tuition_delta) > 0.01 or abs(hours_delta) > 0.001 or abs(remedial_delta) > 0.001:
                    if abs(hours_delta) > 0.001 or abs(remedial_delta) > 0.001:
                        adj_desc = (
                            f"Billing Hours Recalc ({existing_total_hours:g} -> {total_uploaded_hours:g} CH: "
                            f"{rate_summary} | {ay_label})"
                        )
                    else:
                        adj_desc = f"Tuition Policy Rate Recalc ({rate_summary} | {ay_label})"
                    pending_txs.append((
                        "ADJ",
                        Transaction(
                            reference_no="",
                            batch_id=batch_id,
                            student_id=sid,
                            scholarship_type_id=None,
                            transaction_type="Credit Hours Adjustments",
                            description=adj_desc,
                            debit=tuition_delta if tuition_delta > 0 else 0.0,
                            credit=abs(tuition_delta) if tuition_delta < 0 else 0.0,
                            currency=currency,
                            hours_change=hours_delta,
                            remedial_hours_change=remedial_delta,
                            entry_date=entry_date,
                            term=term_v,
                            academic_year=year_v,
                        ),
                    ))
                    recalculated_count += 1
                else:
                    unchanged_count += 1

            sch_txs = build_scholarship_recalc_transactions(
                student_id=sid,
                target_tuition=target_tuition,
                term=term_v,
                academic_year=year_v,
                entry_date=entry_date,
                active_scholarships=pre_fetched_schs.get(st_term_key, []),
                existing_disc_by_type=existing_disc_map.get(st_term_key, {}),
                sch_name_map=sch_name_map,
                batch_id=batch_id,
            )
            if sch_txs:
                for _pfx, sch_tx in sch_txs:
                    sch_tx.currency = currency
                pending_txs.extend(sch_txs)
                scholarship_adjustments_count += len(sch_txs)

            success += 1

        if pending_txs:
            fawry_bridge.assert_periods_unlocked([tx.entry_date for _, tx in pending_txs])
            try:
                start = next_ref_block(db, len(pending_txs))
                objs = []
                for idx, (pfx, tx) in enumerate(pending_txs):
                    tx.reference_no = f"{pfx}-{(start + idx):06d}"
                    objs.append(tx)
                bulk_insert_transactions(db, objs)
                write_audit(
                    db,
                    current_user.username,
                    "BULK_BILLING_HOURS",
                    batch_id,
                    (
                        f"{active_period['academic_year']} {active_period['term']} | "
                        f"invoiced={invoiced_count}, recalc={recalculated_count}, "
                        f"unchanged={unchanged_count}, sch_adj={scholarship_adjustments_count}"
                    ),
                )
                db.commit()
                note_transaction_years(objs)
            except Exception:
                db.rollback()
                logger.exception("Database error during bulk billing hours save (batch=%s)", batch_id)
                raise HTTPException(status_code=500, detail="Database error during bulk save.")

        extra_summary = {
            "invoiced_count": invoiced_count,
            "recalculated_count": recalculated_count,
            "unchanged_count": unchanged_count,
            "scholarship_adjustments_count": scholarship_adjustments_count,
            "active_period": active_period,
        }

    else:
        max_schs = db.query(func.count(StudentScholarship.id)).filter(
            StudentScholarship.is_active == True
        ).group_by(StudentScholarship.student_id).order_by(
            func.count(StudentScholarship.id).desc()
        ).limit(1).scalar() or 1
        
        start = next_ref_block(db, total * max(2, 1 + max_schs) + 100)
        ctr = start
        txns = []
        auto_other_fees_count = 0
        
        # Pre-fetch latest financial holds in chunks of 500
        latest_holds = {}
        if b_type == "Bulk Invoices (Tuition)" and student_ids_in_file:
            chunk_size = 500
            for i in range(0, len(student_ids_in_file), chunk_size):
                chunk = student_ids_in_file[i:i+chunk_size]
                subq = db.query(
                    FinancialStatusHistory.student_id,
                    func.max(FinancialStatusHistory.created_at).label("max_date")
                ).filter(
                    FinancialStatusHistory.student_id.in_(chunk)
                ).group_by(FinancialStatusHistory.student_id).subquery()
                
                holds = db.query(FinancialStatusHistory).join(
                    subq,
                    (FinancialStatusHistory.student_id == subq.c.student_id) & 
                    (FinancialStatusHistory.created_at == subq.c.max_date)
                ).all()
                for h in holds:
                    latest_holds[h.student_id] = h
            
        # Pre-fetch all active scholarships for students in this file in chunks of 500
        pre_fetched_schs = {}
        if b_type in ("Bulk Invoices (Tuition)", "Credit Hours Adjustments") and student_ids_in_file:
            chunk_size = 500
            for i in range(0, len(student_ids_in_file), chunk_size):
                chunk = student_ids_in_file[i:i+chunk_size]
                rows = db.query(StudentScholarship, ScholarshipType).join(ScholarshipType).filter(
                    StudentScholarship.student_id.in_(chunk),
                    StudentScholarship.is_active == True
                ).all()
                for ss, st_type in rows:
                    key = (ss.student_id, str(ss.term), int(ss.academic_year))
                    if key not in pre_fetched_schs:
                        pre_fetched_schs[key] = []
                    pre_fetched_schs[key].append({
                        "scholarship_type_id": ss.scholarship_type_id,
                        "name": st_type.name,
                        "percentage": ss.percentage
                    })
            
        policy_maps_cache = {}
        for i, row in df_raw.iterrows():
            sid = int(row.get("ID", 0)) if pd.notnull(row.get("ID")) else 0
            orig = row.to_dict()
            
            if sid <= 0 or sid not in all_students:
                orig["Error Reason"] = "Invalid or unregistered ID"
                failed.append(orig)
                continue
                
            rt = all_students[sid]
            dr = cr = h_change = 0.0
            s_id = None
            term_v = str(row.get("Term", active_period["term"]))
            year_v = int(row.get("Year", active_period["tx_year"])) if pd.notnull(row.get("Year")) else active_period["tx_year"]
            raw_desc = str(row.get("Description", "")).strip()
            dsc = b_type if not raw_desc or raw_desc in ("0", "0.0", "nan") else raw_desc

            if b_type == "Credit Hours Adjustments":
                ay_label = tx_year_to_academic_year_label(term_v, year_v)
                if ay_label not in policy_maps_cache:
                    policy_maps_cache[ay_label] = load_policy_map_for_year(db, ay_label)
                st_obj = student_objs[sid]
                fs = fawry_dir.get(sid)
                eff_college = st_obj.college or (fs.college if fs else None)
                eff_program = st_obj.program or (fs.program if fs else None)
                eff_level = infer_student_level(st_obj.level, program=eff_program)
                rate_target = st_obj
                if eff_college != st_obj.college or eff_level != st_obj.level or eff_program != st_obj.program:
                    from types import SimpleNamespace
                    rate_target = SimpleNamespace(
                        id=sid,
                        college=eff_college,
                        level=eff_level,
                        program=eff_program,
                        nationality=st_obj.nationality,
                        admit_year=st_obj.admit_year,
                        price_per_hr=st_obj.price_per_hr,
                        use_custom_rate=bool(getattr(st_obj, "use_custom_rate", False)),
                    )
                rt, _ = resolve_student_tuition_rate(rate_target, ay_label, policy_maps_cache[ay_label])
                if rt is None:
                    orig["Error Reason"] = (
                        f"Missing tuition rate for college '{eff_college}' "
                        f"level '{eff_level or 'UNSET'}' in {ay_label}"
                    )
                    failed.append(orig)
                    continue
            
            if b_type == "Bulk Invoices (Tuition)":
                latest_status = latest_holds.get(sid)
                if latest_status and latest_status.status == "Financial Hold":
                    hold_rank = get_semester_rank(latest_status.term, latest_status.academic_year)
                    inv_rank = get_semester_rank(term_v, year_v)
                    if inv_rank > hold_rank:
                        orig["Error Reason"] = f"Financial Hold from {latest_status.term} {latest_status.academic_year}"
                        failed.append(orig)
                        continue
                        
            if b_type == "Bulk Payments":
                pfx = "PAY"
                cr = _safe_float(row.get("Amount"))
                raw_map = next(
                    (row.get(c) for c in ("Mapping", "Category", "Fee Type") if pd.notnull(row.get(c))),
                    "",
                )
                mapping_val = str(raw_map).strip()
                raw_item = next(
                    (row.get(c) for c in ("Item Name", "Fee Name", "Description", "Item") if pd.notnull(row.get(c))),
                    "",
                )
                item_name = str(raw_item).strip()
                if item_name.lower() in ("nan", "none", "0", "0.0"):
                    item_name = ""
                dsc = f"Bank: {row.get('Bank Name', '')} | Ref: {row.get('Bank Ref', '')}" + (
                    f" | {item_name}" if item_name else ""
                )
                auto_fee_item = item_name or "Other Fees" if (is_other_fees_mapping(mapping_val) and cr > 0) else None
            elif b_type == "Bulk Invoices (Tuition)":
                auto_fee_item = None
                pfx = "INV"
                h_change = _safe_float(row.get("Hours", 15.0))
                dr = h_change * rt
                dsc = f"Tuition Invoice ({h_change} CH)"
            elif b_type == "Bulk Other Fees":
                auto_fee_item = None
                pfx = "FEE"
                dr = _safe_float(row.get("Fee Amount"))
                dsc = raw_desc or "Other Fee"
            elif b_type == "Credit Hours Adjustments":
                auto_fee_item = None
                pfx = "ADJ"
                h_change = _safe_float(row.get("Hours_Delta"))
                v = abs(h_change * rt)
                dr, cr = (v, 0.0) if h_change > 0 else (0.0, v)
                dsc = f"Adj {h_change} CH"
            elif b_type == "General Adjustments":
                auto_fee_item = None
                pfx = "TXN"
                dr = _safe_float(row.get("Debit"))
                cr = _safe_float(row.get("Credit"))
            else:
                auto_fee_item = None
                
            entry_date = pd.to_datetime(row.get("Date", datetime.datetime.now()), errors="coerce")
            entry_date = entry_date.date() if pd.notna(entry_date) else datetime.datetime.now().date()
            
            try:
                # Payments, other fees and general adjustments carry their own currency
                # (blank = EGP). Tuition-derived rows follow the student's tuition currency.
                row_currency = (
                    normalize_currency(row.get("Currency"), default=DEFAULT_CURRENCY)
                    if b_type in EXPLICIT_CURRENCY_BULK_TYPES
                    else None
                )
                if auto_fee_item is not None:
                    fee_tx = Transaction(
                        reference_no=f"FEE-{ctr:06d}",
                        batch_id=batch_id,
                        student_id=sid,
                        scholarship_type_id=None,
                        transaction_type="Bulk Other Fees",
                        description=auto_fee_item,
                        debit=cr,
                        credit=0.0,
                        currency=row_currency,
                        hours_change=0.0,
                        entry_date=entry_date,
                        term=term_v,
                        academic_year=year_v,
                    )
                    txns.append(fee_tx)
                    ctr += 1
                    auto_other_fees_count += 1

                main_tx = Transaction(
                    reference_no=f"{pfx}-{ctr:06d}",
                    batch_id=batch_id,
                    student_id=sid,
                    scholarship_type_id=s_id,
                    transaction_type=b_type,
                    description=dsc,
                    debit=dr, credit=cr,
                    currency=row_currency,
                    hours_change=h_change,
                    entry_date=entry_date,
                    term=term_v,
                    academic_year=year_v,
                )
                txns.append(main_tx)
                ctr += 1
                success += 1
                
                if b_type in ("Bulk Invoices (Tuition)", "Credit Hours Adjustments"):
                    inv_amt = dr if b_type == "Bulk Invoices (Tuition)" else abs(h_change * rt)
                    
                    student_schs = pre_fetched_schs.get((sid, term_v, year_v), [])
                    
                    discounts = build_auto_discount_transactions(
                        db, sid, inv_amt, term_v, year_v, entry_date,
                        ref_start=ctr, batch_id=batch_id,
                        pre_fetched_scholarships=student_schs
                    )
                    if b_type == "Credit Hours Adjustments" and h_change < 0:
                        for t in discounts:
                            t.debit, t.credit = t.credit, t.debit
                    txns.extend(discounts)
                    ctr += len(discounts)
            except Exception as e:
                orig["Error Reason"] = str(e)
                failed.append(orig)
                
        if txns:
            fawry_bridge.assert_periods_unlocked([tx.entry_date for tx in txns])
            try:
                bulk_insert_transactions(db, txns)
                write_audit(db, current_user.username, "BULK_TX", batch_id, f"{b_type} | {success} rows | batch={batch_id}")
                db.commit()
                note_transaction_years(txns)
            except Exception:
                db.rollback()
                logger.exception("Database error during bulk transaction save (batch=%s)", batch_id)
                raise HTTPException(status_code=500, detail="Database error during bulk save.")

        if b_type == "Bulk Payments":
            extra_summary = {"auto_other_fees_count": auto_other_fees_count}
                
    safe_failed = []
    for r in failed:
        safe_row = {}
        for k, v in r.items():
            if pd.isna(v):
                safe_row[k] = None
            elif hasattr(v, "isoformat"):
                safe_row[k] = v.isoformat()
            elif hasattr(v, "item"):
                try:
                    safe_row[k] = v.item()
                except:
                    safe_row[k] = str(v)
            else:
                safe_row[k] = v
        safe_failed.append(safe_row)

    return {
        "success_count": success,
        "failed_count": len(safe_failed),
        "failed_rows": safe_failed,
        "batch_id": batch_id,
        **extra_summary,
    }


import json

@router.post("/power-campus/preview")
def preview_power_campus(
    file: UploadFile = File(...),
    filters: str = Form(...),
    current_user = Depends(require_editor),
    db: Session = Depends(get_db)
):
    try:
        filter_data = json.loads(filters)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid filters JSON")

    contents = read_upload_bounded(file, max_bytes=25 * 1024 * 1024, allowed_exts=(".csv",))
    try:
        try:
            df = pd.read_csv(io.BytesIO(contents), encoding='utf-8')
        except Exception:
            df = pd.read_csv(io.BytesIO(contents), encoding='cp1252', encoding_errors='replace')
            
        # Format dates to YYYY-MM-DD standard before JSON serialization
        if "ENTRY_DATE" in df.columns:
            df["ENTRY_DATE"] = pd.to_datetime(df["ENTRY_DATE"], errors="coerce").dt.strftime('%Y-%m-%d')
            
        # VERY IMPORTANT: JSON does not support NaN. Replace all NaNs with None so FastAPI doesn't crash on serialization.
        df = df.where(pd.notnull(df), None)
    except Exception:
        logger.warning("Failed to parse PowerCampus CSV upload")
        raise HTTPException(status_code=400, detail="Failed to parse CSV file.")

    # Ensure required columns exist
    required_cols = ["PEOPLE_ORG_ID", "AMOUNT", "SUMMARY_TYPE", "CHARGE_CREDIT_TYPE", "VOID_FLAG", "CRG_CRD_DESC", "CHARGE_CREDIT_CODE"]
    missing = [c for c in required_cols if c not in df.columns]
    if missing:
        raise HTTPException(status_code=400, detail=f"CSV missing required columns: {', '.join(missing)}")

    # Apply VOID_FLAG filter unconditionally
    df = df[df["VOID_FLAG"] != "Y"]

    try:
        # Pre-calculate TUIT sum per student in the CSV BEFORE applying user filters
        df["_amount_clean"] = pd.to_numeric(df["AMOUNT"].astype(str).str.replace(',', ''), errors='coerce').fillna(0.0)
        tuit_df = df[df["SUMMARY_TYPE"].astype(str).str.strip() == "TUIT"]
        raw_sums = tuit_df.groupby("PEOPLE_ORG_ID")["_amount_clean"].sum().to_dict()
        student_tuit_sums = {}
        for k, v in raw_sums.items():
            if pd.notna(k) and str(k).strip() != '':
                try:
                    student_tuit_sums[int(float(k))] = v
                except ValueError:
                    pass
        # Apply user filters
        if filter_data.get("term"):
            df = df[df["ACADEMIC_TERM"].astype(str).str.strip() == str(filter_data["term"]).strip()]
        if filter_data.get("year"):
            df = df[df["ACADEMIC_YEAR"].astype(str).str.strip() == str(filter_data["year"]).strip()]
        if filter_data.get("chargeType"):
            df = df[df["CHARGE_CREDIT_TYPE"].astype(str).str.strip() == str(filter_data["chargeType"]).strip()]
        if filter_data.get("summaryType"):
            df = df[df["SUMMARY_TYPE"].astype(str).str.strip() == str(filter_data["summaryType"]).strip()]
        if filter_data.get("chargeCode"):
            df = df[df["CHARGE_CREDIT_CODE"].astype(str).str.strip() == str(filter_data["chargeCode"]).strip()]

        if filter_data.get("startDate") and filter_data.get("endDate"):
            try:
                sd = pd.to_datetime(filter_data["startDate"]).date()
                ed = pd.to_datetime(filter_data["endDate"]).date()
                df["_parsed_date"] = pd.to_datetime(df["ENTRY_DATE"], errors="coerce").dt.date
                df = df[(df["_parsed_date"] >= sd) & (df["_parsed_date"] <= ed)]
            except Exception:
                pass

        # Only the students, charge numbers and receipt numbers in THIS file are read
        # (not whole tables); the Fawry lookup runs while the A/R reads below run.
        file_sids = sorted({
            int(float(v)) for v in df["PEOPLE_ORG_ID"].tolist()
            if v is not None and str(v).strip() not in ("", "nan") and str(v).replace(".", "", 1).isdigit()
        })
        fawry_future = in_background(fawry_bridge.get_students_by_ids, file_sids)
        students = {}
        for i in range(0, len(file_sids), 500):
            students.update({s.id: s for s in db.query(Student).filter(Student.id.in_(file_sids[i:i + 500])).all()})
        sch_type_rows = db.query(ScholarshipType).all()
        scholarship_types = {s.name.strip().lower(): s.id for s in sch_type_rows}
        scholarship_names_by_id = {s.id: s.name for s in sch_type_rows}
        scholarship_mappings = {m.charge_code.strip().lower(): m.scholarship_type_id for m in db.query(ScholarshipMapping).all()}

        def _file_values(col: str) -> list[str]:
            if col not in df.columns:
                return []
            return sorted({str(v).strip() for v in df[col].tolist() if v is not None and str(v).strip()})

        def _existing(column, values: list[str]) -> set[str]:
            found: set[str] = set()
            for i in range(0, len(values), 500):
                found.update(r[0] for r in db.query(column).filter(column.in_(values[i:i + 500])).all())
            return found

        # CHARGECREDITNUMBERs and RECEIPT_NUMBERs from this file already in the DB (duplicates)
        existing_ccs = _existing(Transaction.pc_charge_credit_number, _file_values("CHARGECREDITNUMBER"))
        existing_rcs = _existing(Transaction.pc_receipt_number, _file_values("RECEIPT_NUMBER"))

        # Tuition already invoiced in A/R per (student, term, year), for scholarship rows
        # whose tuition isn't in the file (one query instead of one per row).
        sch_sids = sorted({
            int(float(r["PEOPLE_ORG_ID"])) for _, r in df.iterrows()
            if str(r.get("SUMMARY_TYPE") or "").strip() in ("SCHL", "SCHOLA", "SCHOLARSHIP")
            and str(r.get("PEOPLE_ORG_ID") or "").replace(".", "", 1).isdigit()
        })
        db_tuition_rows: dict[int, list[tuple[str, int, float]]] = {}
        for i in range(0, len(sch_sids), 500):
            for t_sid, t_term, t_year, t_sum in (
                db.query(Transaction.student_id, Transaction.term, Transaction.academic_year, func.sum(Transaction.debit))
                .filter(Transaction.student_id.in_(sch_sids[i:i + 500]), Transaction.transaction_type.ilike("%Invoice%"))
                .group_by(Transaction.student_id, Transaction.term, Transaction.academic_year)
                .all()
            ):
                db_tuition_rows.setdefault(int(t_sid), []).append((str(t_term or "").lower(), int(t_year or 0), float(t_sum or 0.0)))

        def _db_tuition(t_sid: int, term_text: str, year: int) -> float:
            needle = term_text.strip().lower()
            return sum(v for t, y, v in db_tuition_rows.get(t_sid, []) if y == year and needle in t)

        fawry_dir = fawry_future.result()

    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error in pre-processing rows: {str(e)}")

    valid_rows = []
    skipped_rows = []
    summary_counts = {}
    pc_policy_maps = {}

    for i, row in df.iterrows():
        try:
            # Cast all values to string to prevent numpy int64/float64 JSON serialization crashes
            orig = {str(k): (str(v) if pd.notna(v) else None) for k, v in row.items()}
            sid = int(row.get("PEOPLE_ORG_ID", 0)) if pd.notna(row.get("PEOPLE_ORG_ID")) else 0
            cc_num = str(row.get("CHARGECREDITNUMBER")).strip() if row.get("CHARGECREDITNUMBER") else ""
            rc_num = str(row.get("RECEIPT_NUMBER")).strip() if row.get("RECEIPT_NUMBER") else ""
            amt = _safe_float(row.get("AMOUNT", 0.0))
            c_type = str(row.get("CHARGE_CREDIT_TYPE")).strip() if row.get("CHARGE_CREDIT_TYPE") else ""
            s_type = str(row.get("SUMMARY_TYPE")).strip() if row.get("SUMMARY_TYPE") else ""
            c_code = str(row.get("CHARGE_CREDIT_CODE")).strip() if row.get("CHARGE_CREDIT_CODE") else ""
            desc = str(row.get("CRG_CRD_DESC")).strip() if row.get("CRG_CRD_DESC") else ""
            
            # Increment summary count
            if s_type not in summary_counts:
                summary_counts[s_type] = {"count": 0, "amount": 0.0}
            summary_counts[s_type]["count"] += 1
            summary_counts[s_type]["amount"] += float(amt)

            if cc_num and cc_num in existing_ccs:
                orig["Error Reason"] = "Duplicate: CHARGECREDITNUMBER already exists in DB"
                skipped_rows.append(orig)
                continue
            if rc_num and rc_num in existing_rcs:
                orig["Error Reason"] = "Duplicate: RECEIPT_NUMBER already exists in DB"
                skipped_rows.append(orig)
                continue
                
            if sid not in students and sid not in fawry_dir:
                orig["Error Reason"] = f"Student ID {sid} not found in database"
                skipped_rows.append(orig)
                continue

            student = students.get(sid)
            merged_student = fawry_bridge.merge_student_view(sid, student, fawry_dir)
            student_rate = float(merged_student["price_per_hr"] or 0.0)
            
            # Map Power Campus term shorthands to System standard terms
            raw_term = str(row.get("ACADEMIC_TERM")).strip().upper() if pd.notna(row.get("ACADEMIC_TERM")) else ""
            if "SPR" in raw_term: mapped_term = "Spring"
            elif "FALL" in raw_term: mapped_term = "Fall"
            elif "SUM" in raw_term or "SMM" in raw_term: mapped_term = "Summer"
            elif "WIN" in raw_term or "WNT" in raw_term: mapped_term = "Winter"
            else: mapped_term = raw_term

            # Prepare valid row payload
            valid_row = {
                "csv_row_index": int(i),
                "student_id": sid,
                "student_name": merged_student["name"],
                "pc_charge_credit_number": cc_num if cc_num else None,
                "pc_receipt_number": rc_num if rc_num else None,
                "entry_date": str(row.get("ENTRY_DATE")) if row.get("ENTRY_DATE") else "",
                "term": mapped_term,
                "academic_year": int(row.get("ACADEMIC_YEAR", 0)) if pd.notna(row.get("ACADEMIC_YEAR")) else 0,
                "summary_type": s_type,
                "charge_credit_type": c_type,
                "amount": amt,
                "raw_desc": desc,
                "charge_code": c_code,
                "scholarship_type_id": None,
                "scholarship_percentage": None
            }

            # TUIT Logic
            if s_type == "TUIT":
                ay_int = int(valid_row["academic_year"])
                pc_ay_label = tx_year_to_academic_year_label(mapped_term or "Spring", ay_int)
                if pc_ay_label not in pc_policy_maps:
                    pc_policy_maps[pc_ay_label] = load_policy_map_for_year(db, pc_ay_label)
                from types import SimpleNamespace
                rate_target = SimpleNamespace(
                    id=sid,
                    college=merged_student["college"],
                    level=infer_student_level(student.level if student else None, program=merged_student.get("program")),
                    program=merged_student.get("program"),
                    nationality=student.nationality if student else None,
                    admit_year=merged_student.get("admit_year"),
                    price_per_hr=student_rate,
                    use_custom_rate=bool(getattr(student, "use_custom_rate", False)) if student else False,
                )
                eff_rate, _ = resolve_student_tuition_rate(rate_target, pc_ay_label, pc_policy_maps[pc_ay_label])
                if not eff_rate or eff_rate <= 0:
                    orig["Error Reason"] = f"Missing tuition rate for college '{merged_student['college']}' in {pc_ay_label}"
                    skipped_rows.append(orig)
                    continue
                ch = round(amt / eff_rate, 2)
                valid_row["computed_desc"] = f"Tuition: {ch} CH @ {eff_rate}"
                valid_row["hours_change"] = ch
                valid_row["transaction_type"] = "Invoice"

            # BANK / Payment Logic
            elif s_type == "BANK" or c_type == "R":
                valid_row["computed_desc"] = f"Bank: {c_code} | Ref: {desc}"
                valid_row["hours_change"] = 0.0
                valid_row["transaction_type"] = "Payment Receipt"

            # SCHL Logic
            elif s_type in ["SCHL", "SCHOLA", "SCHOLARSHIP"]:
                # Map by matching charge code using the strict ScholarshipMapping UI config
                matched_id = scholarship_mappings.get(c_code.lower())
                if not matched_id:
                    # Provide a generic fallback or skip. We will skip for safety.
                    orig["Error Reason"] = f"Unmapped Scholarship Code: '{c_code}'. Please add it in System Admin -> Mappings."
                    skipped_rows.append(orig)
                    continue
                
                valid_row["scholarship_type_id"] = matched_id
                
                # Calculate Percentage
                csv_tuition = student_tuit_sums.get(sid, 0.0)
                if csv_tuition > 0:
                    pct = float(round((amt / csv_tuition) * 100, 2))
                else:
                    # Fallback to DB tuition (requires calculating from existing DB transactions for this term/year)
                    db_tuition = _db_tuition(sid, valid_row["term"], int(valid_row["academic_year"]))
                    
                    if db_tuition > 0:
                        pct = float(round((amt / db_tuition) * 100, 2))
                    else:
                        orig["Error Reason"] = f"No tuition found in DB for sid={sid}, term='{valid_row['term']}', year={valid_row['academic_year']}"
                        skipped_rows.append(orig)
                        continue

                valid_row["scholarship_percentage"] = float(min(pct, 100.0))
                
                sch_sys_name = scholarship_names_by_id.get(matched_id, desc)
                valid_row["computed_desc"] = f"{sch_sys_name} ({valid_row['scholarship_percentage']}%)"
                valid_row["hours_change"] = 0.0
                valid_row["transaction_type"] = "Discount"

            # General/Other Logic
            else:
                valid_row["computed_desc"] = desc
                valid_row["hours_change"] = 0.0
                valid_row["transaction_type"] = "Invoice" if c_type == "C" else "General Adjustment"

            valid_rows.append(valid_row)
        except Exception as e:
            orig = {str(k): (str(v) if pd.notna(v) else None) for k, v in row.items()}
            orig["Error Reason"] = f"Internal Error: {str(e)}"
            skipped_rows.append(orig)

    return {
        "valid_rows": valid_rows,
        "skipped_rows": skipped_rows,
        "summary_counts": summary_counts
    }


from pydantic import BaseModel
from typing import List, Optional

class PCCommitRow(BaseModel):
    student_id: int
    pc_charge_credit_number: Optional[str]
    pc_receipt_number: Optional[str]
    entry_date: str
    term: str
    academic_year: int
    charge_credit_type: str
    amount: float
    computed_desc: str
    hours_change: float
    transaction_type: str
    summary_type: str
    scholarship_type_id: Optional[int]
    scholarship_percentage: Optional[float]

class PCCommitRequest(BaseModel):
    rows: List[PCCommitRow]

@router.post("/power-campus/commit")
def commit_power_campus(
    req: PCCommitRequest,
    current_user = Depends(require_editor),
    db: Session = Depends(get_db)
):
    if not req.rows:
        raise HTTPException(status_code=400, detail="No rows to commit")

    row_dates = [
        pd.to_datetime(r.entry_date, errors="coerce").date() if r.entry_date else datetime.datetime.now().date()
        for r in req.rows
    ]
    fawry_bridge.assert_periods_unlocked(row_dates)

    fawry_bridge.ensure_ar_student_stubs(db, {r.student_id for r in req.rows})

    batch_id = new_batch_id("PC-BULK", "%Y%m%d%H%M%S")
    
    # Reserve a block of reference numbers atomically to prevent duplicates
    start_ref = next_ref_block(db, len(req.rows))
    
    txns = []
    scholarships_to_add = []
    
    # Pre-fetch existing scholarships in chunks of 500 to prevent N+1 & bind-limit issues
    pc_student_ids = list({r.student_id for r in req.rows})
    all_schs = []
    for i in range(0, len(pc_student_ids), 500):
        chunk = pc_student_ids[i:i + 500]
        all_schs.extend(
            db.query(StudentScholarship).filter(StudentScholarship.student_id.in_(chunk)).all()
        )
    existing_schs = {(s.student_id, s.scholarship_type_id, s.term, s.academic_year): s for s in all_schs}
    
    for i, row in enumerate(req.rows):
        # Determine PFX based on transaction type
        if row.transaction_type == "Invoice": pfx = "INV"
        elif row.transaction_type == "Payment Receipt": pfx = "PAY"
        elif row.transaction_type == "Discount": pfx = "SCH"
        else: pfx = "TXN"
        
        dr = row.amount if row.charge_credit_type == "C" else 0.0
        cr = row.amount if row.charge_credit_type in ["R", "D"] else 0.0
        
        entry_dt = pd.to_datetime(row.entry_date, errors="coerce").date() if row.entry_date else datetime.datetime.now().date()
        
        txn = Transaction(
            reference_no=f"{pfx}-{(start_ref + i):06d}",
            batch_id=batch_id,
            student_id=row.student_id,
            scholarship_type_id=row.scholarship_type_id,
            transaction_type=row.transaction_type,
            description=row.computed_desc,
            hours_change=row.hours_change,
            debit=dr,
            credit=cr,
            entry_date=entry_dt,
            term=row.term,
            academic_year=row.academic_year,
            pc_charge_credit_number=row.pc_charge_credit_number,
            pc_receipt_number=row.pc_receipt_number
        )
        txns.append(txn)
        
        if row.summary_type in ["SCHL", "SCHOLA", "SCHOLARSHIP"] and row.scholarship_type_id and row.scholarship_percentage:
            # Check if student already has this scholarship active
            existing_sch = existing_schs.get((row.student_id, row.scholarship_type_id, row.term, row.academic_year))
            
            if existing_sch:
                existing_sch.is_active = True
                existing_sch.percentage = row.scholarship_percentage
            else:
                scholarships_to_add.append(
                    StudentScholarship(
                        student_id=row.student_id,
                        scholarship_type_id=row.scholarship_type_id,
                        percentage=row.scholarship_percentage,
                        term=row.term,
                        academic_year=row.academic_year,
                        is_active=True,
                        internal_note=f"Imported from {batch_id}"
                    )
                )

    try:
        bulk_insert_transactions(db, txns)
        if scholarships_to_add:
            for idx_c in range(0, len(scholarships_to_add), 500):
                db.bulk_save_objects(scholarships_to_add[idx_c:idx_c + 500])
            
        write_audit(db, current_user.username, "BULK_PC_SYNC", batch_id, f"Synced {len(txns)} transactions")
        db.commit()
        note_transaction_years(txns)
    except Exception:
        db.rollback()
        logger.exception("PowerCampus commit failed (batch=%s)", batch_id)
        raise HTTPException(status_code=500, detail="Commit failed.")

    return {"message": "Success", "batch_id": batch_id, "imported_count": len(txns)}
