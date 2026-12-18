"""PowerCampus charge/credit import: preview a CSV export, then commit the chosen rows."""
import io
import datetime
import logging
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy import func

from models import (
    get_db,
    Student,
    StudentScholarship,
    ScholarshipType,
    ScholarshipMapping,
    Transaction,
    write_audit,
    next_ref_block,
    note_transaction_years,
)
from api.auth import require_editor
import fawry_bridge
from workspace_guard import assert_students_in_workspace
from concurrency import in_background
from helpers import (
    new_batch_id,
    bulk_insert_transactions,
    infer_student_level,
    load_policy_map_for_year,
    resolve_student_tuition_rate,
    tx_year_to_academic_year_label,
)
from security import read_upload_bounded
from api.bulk_common import _safe_float

import json
from typing import List, Optional

from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter()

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
        scholarship_names_by_id = {s.id: s.name for s in sch_type_rows}
        scholarship_mappings = {m.charge_code.strip().lower(): m.scholarship_type_id for m in db.query(ScholarshipMapping).all()}

        def _file_values(col: str) -> list[str]:
            if col not in df.columns:
                return []
            return sorted({t for t in (_cell_text(v) for v in df[col].tolist()) if t})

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
            cc_num = _cell_text(row.get("CHARGECREDITNUMBER"))
            rc_num = _cell_text(row.get("RECEIPT_NUMBER"))
            amt = _safe_float(row.get("AMOUNT", 0.0))
            c_type = _cell_text(row.get("CHARGE_CREDIT_TYPE"))
            s_type = _cell_text(row.get("SUMMARY_TYPE"))
            c_code = _cell_text(row.get("CHARGE_CREDIT_CODE"))
            desc = _cell_text(row.get("CRG_CRD_DESC"))
            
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

def _cell_text(value) -> str:
    """A spreadsheet cell as trimmed text; blank, NaN and missing cells give "".
    (str(NaN) is "nan", which used to be stored as a receipt number and then made
    every later blank receipt look like a duplicate.)"""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return "" if text.lower() in ("nan", "none", "nat", "<na>") else text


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

    # Refuse rows already in the ledger (a retried or second-tab commit of the same
    # preview), so a batch is never booked twice.
    for r in req.rows:
        r.pc_charge_credit_number = _cell_text(r.pc_charge_credit_number) or None
        r.pc_receipt_number = _cell_text(r.pc_receipt_number) or None
    for column, attr, label in (
        (Transaction.pc_charge_credit_number, "pc_charge_credit_number", "charge/credit number"),
        (Transaction.pc_receipt_number, "pc_receipt_number", "receipt number"),
    ):
        # (Rows of one file may share a receipt number; only the ledger is checked,
        # the same rule the preview uses.)
        unique = sorted({getattr(r, attr) for r in req.rows if getattr(r, attr)})
        found: set[str] = set()
        for i in range(0, len(unique), 500):
            found.update(x[0] for x in db.query(column).filter(column.in_(unique[i:i + 500])).all())
        if found:
            shown = ", ".join(sorted(found)[:5])
            raise HTTPException(
                status_code=409,
                detail=f"{len(found)} row(s) are already posted (same {label}: {shown}). "
                       "Preview the file again to import only the new rows.",
            )

    assert_students_in_workspace(db, {r.student_id for r in req.rows})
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
