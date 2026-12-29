"""Bulk uploads that change student records: rates, master data, level,
academic and financial status, siblings and sponsors."""
import logging
import pandas as pd

from models import Student, StudentStatus, FinancialStatusHistory, write_audit, get_static_lookups
from api.lookups import get_db_config_list
import fawry_bridge
from config import VALID_COLLEGES
from helpers import clean_excel_str, map_college_code, normalize_student_level
from program_catalog import known_program_level, recognize_program

from api.bulk_common import BulkContext, _default_term, _default_year, _safe_float

logger = logging.getLogger(__name__)


def handle_update_student_rates(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    student_ids_in_file = ctx.student_ids_in_file
    failed = ctx.failed
    success = ctx.success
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
    ctx.success = success


def handle_update_student_master_data(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    batch_id = ctx.batch_id
    all_students = ctx.all_students
    failed = ctx.failed
    success = ctx.success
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
                if has_master:
                    master_fields["arabic_name"] = raw_arabic

            raw_personal_email = clean_excel_str(_get_cell(row, ("personal_email",)))
            if raw_personal_email is not None:
                local_fields["personal_email"] = raw_personal_email
                if has_master:
                    master_fields["personal_email"] = raw_personal_email

            raw_guardian = clean_excel_str(_get_cell(row, ("guardian_name",)))
            if raw_guardian is not None:
                local_fields["guardian_name"] = raw_guardian
                if has_master:
                    master_fields["guardian_name"] = raw_guardian

            raw_guardian_mob = _clean_mobile(_get_cell(row, ("guardian_mobile",)))
            if raw_guardian_mob is not None:
                local_fields["guardian_mobile"] = raw_guardian_mob
                if has_master:
                    master_fields["guardian_mobile"] = raw_guardian_mob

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
                    if local_fields.get("level"):
                        master_fields["level"] = local_fields["level"]
                else:
                    local_fields["program"] = recognize_program(raw_program).program
                decided = known_program_level(raw_program)
                if decided:
                    local_fields["level"] = decided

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
    ctx.success = success


def handle_academic_status(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    all_students = ctx.all_students
    failed = ctx.failed
    success = ctx.success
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
    ctx.success = success


def handle_financial_status(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    all_students = ctx.all_students
    failed = ctx.failed
    success = ctx.success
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
    ctx.success = success


def handle_siblings(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    batch_id = ctx.batch_id
    student_ids_in_file = ctx.student_ids_in_file
    fawry_dir = ctx.fawry_dir
    failed = ctx.failed
    success = ctx.success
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
    ctx.success = success


def handle_sponsors(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    batch_id = ctx.batch_id
    student_ids_in_file = ctx.student_ids_in_file
    failed = ctx.failed
    success = ctx.success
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
    ctx.success = success
