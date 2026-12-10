"""Bulk Scholarships upload."""
import datetime
import logging
import pandas as pd
from fastapi import HTTPException
from sqlalchemy import func

from models import (
    StudentScholarship,
    ScholarshipType,
    Transaction,
    write_audit,
    next_ref_block,
    note_transaction_years,
)
import fawry_bridge
from helpers import bulk_insert_transactions, get_retroactive_scholarship_tx

from api.bulk_common import BulkContext, _default_term, _default_year, _safe_float

logger = logging.getLogger(__name__)


def handle_scholarships(ctx: BulkContext) -> None:
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    batch_id = ctx.batch_id
    total = ctx.total
    student_ids_in_file = ctx.student_ids_in_file
    all_students = ctx.all_students
    failed = ctx.failed
    success = ctx.success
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
    ctx.success = success
