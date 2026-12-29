"""Bulk uploads that post ledger rows: tuition invoices, payments, other fees,
credit hour adjustments and general adjustments."""
import datetime
import logging
import pandas as pd
from fastapi import HTTPException
from sqlalchemy import func

from models import (
    StudentScholarship,
    ScholarshipType,
    Transaction,
    FinancialStatusHistory,
    write_audit,
    next_ref_block,
    note_transaction_years,
)
import fawry_bridge
from helpers import (
    DEFAULT_CURRENCY,
    TUITION_TX_TYPES,
    normalize_currency,
    build_auto_discount_transactions,
    build_scholarship_recalc_transactions,
    bulk_insert_transactions,
    get_semester_rank,
    infer_student_level,
    is_other_fees_mapping,
    load_policy_map_for_year,
    resolve_student_tuition_rate,
    resolve_student_tuition_rates,
    tx_year_to_academic_year_label,
)

from api.bulk_common import BulkContext, EXPLICIT_CURRENCY_BULK_TYPES, _safe_float

logger = logging.getLogger(__name__)


def handle_tuition_invoices(ctx: BulkContext) -> None:
    use_active_period = ctx.use_active_period
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    batch_id = ctx.batch_id
    student_ids_in_file = ctx.student_ids_in_file
    fawry_dir = ctx.fawry_dir
    student_objs = ctx.student_objs
    active_period = ctx.active_period
    failed = ctx.failed
    success = ctx.success
    extra_summary = ctx.extra_summary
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
        eff_level = infer_student_level((fs.level if fs else None) or student.level, program=eff_program)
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
    ctx.success = success
    ctx.extra_summary = extra_summary


def handle_ledger_rows(ctx: BulkContext) -> None:
    b_type = ctx.b_type
    current_user = ctx.current_user
    db = ctx.db
    df_raw = ctx.df_raw
    batch_id = ctx.batch_id
    total = ctx.total
    student_ids_in_file = ctx.student_ids_in_file
    fawry_dir = ctx.fawry_dir
    all_students = ctx.all_students
    student_objs = ctx.student_objs
    active_period = ctx.active_period
    failed = ctx.failed
    success = ctx.success
    extra_summary = ctx.extra_summary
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
            eff_level = infer_student_level((fs.level if fs else None) or st_obj.level, program=eff_program)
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
    ctx.success = success
    ctx.extra_summary = extra_summary
