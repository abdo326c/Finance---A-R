from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

from api.auth import get_current_user
from helpers import normalize_student_level
from models import Student, StudentStatus, get_db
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

    # Query 1: Single CTE pass returning all college breakdowns AND aggregate totals
    breakdown_sql = text("""
        WITH latest_status AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
            FROM student_statuses
        )
        SELECT s.college AS "College",
            COUNT(DISTINCT s.id) AS "Students",
            COUNT(DISTINCT CASE WHEN s.level = 'UG' THEN s.id END) AS "UG_Students",
            COUNT(DISTINCT CASE WHEN s.level = 'PG' THEN s.id END) AS "PG_Students",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)') THEN t.debit ELSE 0 END), 0.0) AS "Tuition_Billed",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Other Fees','Bulk Other Fees') THEN t.debit ELSE 0 END), 0.0) AS "Other_Fees",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN t.credit - t.debit ELSE 0 END), 0.0) AS "Discounts",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN t.credit - t.debit ELSE 0 END), 0.0) AS "Payments",
            COALESCE(SUM(t.debit), 0.0) AS "Total_Debit",
            COALESCE(SUM(t.credit), 0.0) AS "Total_Credit",
            COALESCE(SUM(t.debit) - SUM(t.credit), 0.0) AS "Net_Balance"
        FROM students s
        LEFT JOIN latest_status ls ON ls.student_id = s.id AND ls.rn = 1
        LEFT JOIN transactions t ON s.id = t.student_id
            AND (:tf = 'All Terms' OR t.term = :tf)
            AND (:yf = 'All Years' OR t.academic_year = :yv)
        WHERE (:cf = 'All Colleges' OR s.college = :cf)
            AND (:lf = 'All Levels' OR s.level = :lf)
            AND COALESCE(ls.status, 'Not Set') != 'Test'
        GROUP BY s.college
        ORDER BY s.college
    """)

    params = {"tf": term, "yf": year, "yv": year_val, "cf": college, "lf": level}
    rows = with_db_retry(lambda: db.execute(breakdown_sql, params).mappings().all())

    gross_billed = 0.0
    total_discounts = 0.0
    total_payments = 0.0
    total_debit = 0.0
    total_credit = 0.0
    total_students = 0
    ug_count = 0
    pg_count = 0
    breakdown = []

    for r in rows:
        tuition_billed = float(r["Tuition_Billed"] or 0.0)
        other_fees = float(r["Other_Fees"] or 0.0)
        discounts = float(r["Discounts"] or 0.0)
        payments = float(r["Payments"] or 0.0)
        row_debit = float(r["Total_Debit"] or 0.0)
        row_credit = float(r["Total_Credit"] or 0.0)
        net_row = float(r["Net_Balance"] or 0.0)
        stud_cnt = int(r["Students"] or 0)
        ug_cnt = int(r["UG_Students"] or 0)
        pg_cnt = int(r["PG_Students"] or 0)

        gross_billed += tuition_billed + other_fees
        total_discounts += discounts
        total_payments += payments
        total_debit += row_debit
        total_credit += row_credit
        total_students += stud_cnt
        ug_count += ug_cnt
        pg_count += pg_cnt

        breakdown.append({
            "College": r["College"],
            "Students": stud_cnt,
            "Tuition_Billed": tuition_billed,
            "Discounts": discounts,
            "Payments": payments,
            "Net_Balance": net_row,
        })

    net_balance = total_debit - total_credit
    net_adjustments = net_balance - (gross_billed - total_discounts - total_payments)

    # Query 2: Active student status count
    status_q = db.query(StudentStatus).filter(StudentStatus.status == "Active")
    if term != "All Terms":
        status_q = status_q.filter(StudentStatus.term == term)
    if year != "All Years":
        status_q = status_q.filter(StudentStatus.academic_year == year_val)
    if college != "All Colleges" or level != "All Levels":
        status_q = status_q.join(Student, StudentStatus.student_id == Student.id)
        if college != "All Colleges":
            status_q = status_q.filter(Student.college == college)
        if level != "All Levels":
            status_q = status_q.filter(Student.level == level)

    active_count = int(
        with_db_retry(lambda: status_q.with_entities(func.count(func.distinct(StudentStatus.student_id))).scalar()) or 0
    )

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
    }
