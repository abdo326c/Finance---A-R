from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from api.auth import get_current_user
import fawry_bridge
from linked_payments import query_links, resolve_links
from concurrency import in_background
from helpers import get_usd_to_egp_rate, infer_student_level, normalize_student_level
from models import StudentStatus, get_db
from security import with_db_retry

router = APIRouter()


@router.get("/metrics")
def get_dashboard_data(
    term: str = "All Terms",
    year: str = "All Years",
    college: str = "All Colleges",
    level: str = "All Levels",
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if year != "All Years":
        try:
            year_val = int(year)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid year filter")
    else:
        year_val = 0

    if level != "All Levels":
        norm_level = normalize_student_level(level)
        if not norm_level:
            raise HTTPException(status_code=400, detail="Invalid level filter")
        level = norm_level

    # Query 1: Per-student aggregates so college can be resolved live from Fawry student_master
    per_student_sql = text("""
        WITH latest_status AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
            FROM student_statuses
        ),
        ar_ids AS (
            SELECT id AS student_id FROM students
            UNION
            SELECT DISTINCT student_id FROM transactions WHERE student_id IS NOT NULL
            UNION
            SELECT DISTINCT student_id FROM student_statuses WHERE student_id IS NOT NULL
        )
        SELECT a.student_id AS "student_id",
            s.college AS "local_college",
            s.level AS "local_level",
            s.nationality AS "local_nationality",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)') THEN t.debit * __FX__ ELSE 0 END), 0.0) AS "Tuition_Billed",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Other Fees','Bulk Other Fees') THEN t.debit * __FX__ ELSE 0 END), 0.0) AS "Other_Fees",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN (t.credit - t.debit) * __FX__ ELSE 0 END), 0.0) AS "Discounts",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN (t.credit - t.debit) * __FX__ ELSE 0 END), 0.0) AS "Payments",
            COALESCE(SUM(t.debit * __FX__), 0.0) AS "Total_Debit",
            COALESCE(SUM(t.credit * __FX__), 0.0) AS "Total_Credit",
            COALESCE(SUM(t.debit * __FX__) - SUM(t.credit * __FX__), 0.0) AS "Net_Balance"
        FROM ar_ids a
        LEFT JOIN students s ON s.id = a.student_id
        LEFT JOIN latest_status ls ON ls.student_id = a.student_id AND ls.rn = 1
        LEFT JOIN transactions t ON a.student_id = t.student_id
            AND (:tf = 'All Terms' OR t.term = :tf)
            AND (:yf = 'All Years' OR t.academic_year = :yv)
        WHERE COALESCE(ls.status, 'Not Set') != 'Test'
        GROUP BY a.student_id, s.college, s.level, s.nationality
    """.replace("__FX__", "(CASE WHEN UPPER(COALESCE(t.currency, 'EGP')) = 'USD' THEN :fx ELSE 1.0 END)"))

    # Every amount is converted to EGP by its OWN transaction currency (USD tuition and
    # scholarships at the configured rate; EGP fees/payments untouched).
    # The Fawry reads (student directory, linked payment amounts) run on worker
    # threads while the A/R queries below run on this one.
    dir_future = in_background(fawry_bridge.get_student_directory)
    links = with_db_retry(lambda: query_links(
        db,
        terms=[term] if term != "All Terms" else None,
        years=[year_val] if year != "All Years" else None,
    ))
    linked_future = in_background(resolve_links, links)

    usd_to_egp = with_db_retry(lambda: get_usd_to_egp_rate(db))
    params = {"tf": term, "yf": year, "yv": year_val, "fx": usd_to_egp}
    rows = with_db_retry(lambda: db.execute(per_student_sql, params).mappings().all())

    # Active student status count (A/R), read before waiting on Fawry.
    status_q = db.query(StudentStatus.student_id).filter(StudentStatus.status == "Active").distinct()
    if term != "All Terms":
        status_q = status_q.filter(StudentStatus.term == term)
    if year != "All Years":
        status_q = status_q.filter(StudentStatus.academic_year == year_val)
    active_ids = [int(row[0]) for row in with_db_retry(lambda: status_q.all())]

    fawry_dir = dir_future.result()
    # Fawry payments are linked, not copied: add their live amounts (in EGP).
    linked = linked_future.result()
    linked_egp_by_sid: dict[int, float] = {}
    for p in linked:
        fx_p = usd_to_egp if p.currency == "USD" else 1.0
        linked_egp_by_sid[p.student_id] = linked_egp_by_sid.get(p.student_id, 0.0) + p.credit * fx_p

    gross_billed = 0.0
    total_discounts = 0.0
    total_payments = 0.0
    total_debit = 0.0
    total_credit = 0.0
    total_students = 0
    ug_count = 0
    pg_count = 0
    by_college: dict[str | None, dict] = {}
    student_college_map: dict[int, str | None] = {}
    student_level_map: dict[int, str | None] = {}

    for r in rows:
        sid = int(r["student_id"])
        fs = fawry_dir.get(sid)
        eff_college = (fs.college if fs and fs.college else None) or r["local_college"]
        eff_level = infer_student_level(r["local_level"], program=fs.program if fs else None)
        student_college_map[sid] = eff_college
        student_level_map[sid] = eff_level
        if college != "All Colleges" and eff_college != college:
            continue
        if level != "All Levels" and eff_level != level:
            continue

        fx = 1.0  # already converted per transaction in SQL

        tuition_billed = float(r["Tuition_Billed"] or 0.0) * fx
        other_fees = float(r["Other_Fees"] or 0.0) * fx
        discounts = float(r["Discounts"] or 0.0) * fx
        linked_paid = linked_egp_by_sid.get(sid, 0.0)
        payments = float(r["Payments"] or 0.0) * fx + linked_paid
        row_debit = float(r["Total_Debit"] or 0.0) * fx
        row_credit = float(r["Total_Credit"] or 0.0) * fx + linked_paid
        net_row = float(r["Net_Balance"] or 0.0) * fx - linked_paid

        gross_billed += tuition_billed + other_fees
        total_discounts += discounts
        total_payments += payments
        total_debit += row_debit
        total_credit += row_credit
        total_students += 1
        if eff_level == "UG":
            ug_count += 1
        elif eff_level == "PG":
            pg_count += 1

        bucket = by_college.get(eff_college)
        if bucket is None:
            bucket = {
                "College": eff_college,
                "Students": 0,
                "Tuition_Billed": 0.0,
                "Discounts": 0.0,
                "Payments": 0.0,
                "Net_Balance": 0.0,
            }
            by_college[eff_college] = bucket
        bucket["Students"] += 1
        bucket["Tuition_Billed"] += tuition_billed
        bucket["Discounts"] += discounts
        bucket["Payments"] += payments
        bucket["Net_Balance"] += net_row

    breakdown = sorted(by_college.values(), key=lambda x: (x["College"] is not None, str(x["College"] or "")))

    net_balance = total_debit - total_credit
    net_adjustments = net_balance - (gross_billed - total_discounts - total_payments)

    if college != "All Colleges" or level != "All Levels":
        active_count = sum(
            1
            for sid in active_ids
            if (college == "All Colleges" or ((fawry_dir[sid].college if sid in fawry_dir and fawry_dir[sid].college else None) or student_college_map.get(sid)) == college)
            and (level == "All Levels" or student_level_map.get(sid) == level)
        )
    else:
        active_count = len(active_ids)

    metrics = {
        "gross_billed": gross_billed,
        "total_discounts": total_discounts,
        "total_payments": total_payments,
        "net_balance": net_balance,
        "net_adjustments": net_adjustments,
        "total_students": total_students,
        "ug_count": ug_count,
        "pg_count": pg_count,
        "active_count": active_count,
    }

    return {
        "metrics": metrics,
        "breakdown": breakdown,
        "usd_to_egp": usd_to_egp,
    }
