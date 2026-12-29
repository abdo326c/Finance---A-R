from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from api.auth import get_current_user
import fawry_bridge
from concurrency import in_background
from helpers import get_usd_to_egp_rate, infer_student_level, normalize_student_level
from linked_payments import query_links, resolve_links
from models import DisputeLog, Sponsor, SponsorTransaction, StudentStatus, get_db
from security import with_db_retry

router = APIRouter()

_CURRENCY_ORDER = {"EGP": 0, "USD": 1}


def _round2(val: float) -> float:
    r = round(float(val or 0.0), 2)
    return 0.0 if r == 0 else r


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

    fx_expr = "(CASE WHEN UPPER(COALESCE(t.currency, 'EGP')) = 'USD' THEN :fx ELSE 1.0 END)"

    # Query 1: Per-student + per-currency aggregates so college/level can be resolved live
    # from Fawry student_master while preserving native currency ledgers alongside EGP totals.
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
            UNION
            SELECT DISTINCT student_id FROM payment_links WHERE student_id IS NOT NULL
        )
        SELECT a.student_id AS "student_id",
            s.name AS "local_name",
            s.college AS "local_college",
            s.level AS "local_level",
            s.nationality AS "local_nationality",
            s.is_sponsored AS "is_sponsored",
            s.sponsor_name AS "sponsor_name",
            UPPER(COALESCE(t.currency, 'EGP')) AS "currency",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)') THEN t.debit * __FX__ ELSE 0 END), 0.0) AS "Tuition_Billed",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Other Fees','Bulk Other Fees') THEN t.debit * __FX__ ELSE 0 END), 0.0) AS "Other_Fees",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN (t.credit - t.debit) * __FX__ ELSE 0 END), 0.0) AS "Discounts",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN (t.credit - t.debit) * __FX__ ELSE 0 END), 0.0) AS "Payments",
            COALESCE(SUM(t.debit * __FX__), 0.0) AS "Total_Debit",
            COALESCE(SUM(t.credit * __FX__), 0.0) AS "Total_Credit",
            COALESCE(SUM(t.debit * __FX__) - SUM(t.credit * __FX__), 0.0) AS "Net_Balance",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)') THEN t.debit ELSE 0 END), 0.0) AS "Native_Tuition",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Other Fees','Bulk Other Fees') THEN t.debit ELSE 0 END), 0.0) AS "Native_Other_Fees",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN (t.credit - t.debit) ELSE 0 END), 0.0) AS "Native_Discounts",
            COALESCE(SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN (t.credit - t.debit) ELSE 0 END), 0.0) AS "Native_Payments",
            COALESCE(SUM(t.debit), 0.0) AS "Native_Debit",
            COALESCE(SUM(t.credit), 0.0) AS "Native_Credit",
            COALESCE(SUM(t.debit) - SUM(t.credit), 0.0) AS "Native_Balance"
        FROM ar_ids a
        LEFT JOIN students s ON s.id = a.student_id
        LEFT JOIN latest_status ls ON ls.student_id = a.student_id AND ls.rn = 1
        LEFT JOIN transactions t ON a.student_id = t.student_id
            AND (:tf = 'All Terms' OR t.term = :tf)
            AND (:yf = 'All Years' OR t.academic_year = :yv)
        WHERE COALESCE(ls.status, 'Not Set') != 'Test'
        GROUP BY a.student_id, s.name, s.college, s.level, s.nationality, s.is_sponsored, s.sponsor_name, UPPER(COALESCE(t.currency, 'EGP'))
    """.replace("__FX__", fx_expr))

    scholarship_sql = text("""
        WITH latest_status AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
            FROM student_statuses
        )
        SELECT t.student_id AS "student_id",
            COALESCE(
                st.name,
                CASE
                    WHEN LOWER(COALESCE(t.description, '')) LIKE 'sponsor share%' THEN 'Sponsor Share'
                    WHEN t.transaction_type = 'Bulk Scholarships' THEN 'Bulk Scholarships'
                    ELSE 'Manual / Other Discounts'
                END
            ) AS "category",
            COALESCE(SUM((t.credit - t.debit) * __FX__), 0.0) AS "amount_egp"
        FROM transactions t
        LEFT JOIN scholarship_types st ON st.id = t.scholarship_type_id
        LEFT JOIN latest_status ls ON ls.student_id = t.student_id AND ls.rn = 1
        WHERE t.transaction_type IN ('Discount', 'Bulk Scholarships')
          AND COALESCE(ls.status, 'Not Set') != 'Test'
          AND (:tf = 'All Terms' OR t.term = :tf)
          AND (:yf = 'All Years' OR t.academic_year = :yv)
        GROUP BY t.student_id, "category"
    """.replace("__FX__", fx_expr))

    monthly_sql = text("""
        WITH latest_status AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
            FROM student_statuses
        )
        SELECT t.student_id AS "student_id",
            substr(CAST(t.entry_date AS VARCHAR), 1, 7) AS "month",
            COALESCE(SUM(CASE
                WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)','Other Fees','Bulk Other Fees') THEN t.debit * __FX__
                WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN -(t.credit - t.debit) * __FX__
                ELSE 0
            END), 0.0) AS "net_billed",
            COALESCE(SUM(CASE
                WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN (t.credit - t.debit) * __FX__
                ELSE 0
            END), 0.0) AS "collected",
            SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') AND (t.credit - t.debit) > 0 THEN 1 ELSE 0 END) AS "payment_count"
        FROM transactions t
        LEFT JOIN latest_status ls ON ls.student_id = t.student_id AND ls.rn = 1
        WHERE t.entry_date IS NOT NULL
          AND COALESCE(ls.status, 'Not Set') != 'Test'
          AND (:tf = 'All Terms' OR t.term = :tf)
          AND (:yf = 'All Years' OR t.academic_year = :yv)
        GROUP BY t.student_id, substr(CAST(t.entry_date AS VARCHAR), 1, 7)
    """.replace("__FX__", fx_expr))

    fin_hold_sql = text("""
        WITH latest_fin AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY created_at DESC, id DESC) AS rn
            FROM financial_status_history
        )
        SELECT student_id FROM latest_fin WHERE rn = 1 AND status = 'Financial Hold'
    """)

    dir_future = in_background(fawry_bridge.get_student_directory)
    links = with_db_retry(lambda: query_links(
        db,
        terms=[term] if term != "All Terms" else None,
        years=[year_val] if year_val != "All Years" else None,
    ))
    linked_future = in_background(resolve_links, links)

    usd_to_egp = with_db_retry(lambda: get_usd_to_egp_rate(db))
    params = {"tf": term, "yf": year, "yv": year_val, "fx": usd_to_egp}
    rows = with_db_retry(lambda: db.execute(per_student_sql, params).mappings().all())
    sch_rows = with_db_retry(lambda: db.execute(scholarship_sql, params).mappings().all())
    month_rows = with_db_retry(lambda: db.execute(monthly_sql, params).mappings().all())

    status_q = db.query(StudentStatus.student_id).filter(StudentStatus.status == "Active").distinct()
    if term != "All Terms":
        status_q = status_q.filter(StudentStatus.term == term)
    if year != "All Years":
        status_q = status_q.filter(StudentStatus.academic_year == year_val)
    active_ids = [int(row[0]) for row in with_db_retry(lambda: status_q.all())]

    hold_sids = {int(r[0]) for r in with_db_retry(lambda: db.execute(fin_hold_sql).fetchall()) if r[0] is not None}
    disputed_sids = {
        int(r[0])
        for r in with_db_retry(lambda: db.query(DisputeLog.student_id).filter(DisputeLog.is_disputed.is_(True)).all())
        if r[0] is not None
    }

    active_sponsors = with_db_retry(lambda: db.query(Sponsor).filter(Sponsor.is_active.is_(True)).all())
    sponsor_bal_rows = with_db_retry(lambda: (
        db.query(
            SponsorTransaction.sponsor_id,
            SponsorTransaction.currency,
            func.coalesce(func.sum(SponsorTransaction.debit - SponsorTransaction.credit), 0.0),
        )
        .group_by(SponsorTransaction.sponsor_id, SponsorTransaction.currency)
        .all()
    ))

    fawry_dir = dir_future.result()
    linked = linked_future.result()

    # Roll up per_student_sql rows by unique student_id first so multi-currency students count once.
    student_agg: dict[int, dict] = {}
    for r in rows:
        sid = int(r["student_id"])
        cur = str(r["currency"] or "EGP").upper()
        st = student_agg.get(sid)
        if st is None:
            fs = fawry_dir.get(sid)
            eff_college = (fs.college if fs and fs.college else None) or r["local_college"]
            eff_level = infer_student_level((fs.level if fs else None) or r["local_level"], program=fs.program if fs else None)
            eff_name = (fs.full_name if fs and fs.full_name else None) or r["local_name"] or f"Student {sid}"
            st = {
                "sid": sid,
                "name": eff_name,
                "college": eff_college,
                "level": eff_level,
                "is_sponsored": bool(r["is_sponsored"]),
                "sponsor_name": r["sponsor_name"],
                "tuition_billed": 0.0,
                "other_fees": 0.0,
                "discounts": 0.0,
                "ledger_payments": 0.0,
                "total_debit": 0.0,
                "total_credit": 0.0,
                "net_balance": 0.0,
                "currencies": {},
            }
            student_agg[sid] = st

        st["tuition_billed"] += float(r["Tuition_Billed"] or 0.0)
        st["other_fees"] += float(r["Other_Fees"] or 0.0)
        st["discounts"] += float(r["Discounts"] or 0.0)
        st["ledger_payments"] += float(r["Payments"] or 0.0)
        st["total_debit"] += float(r["Total_Debit"] or 0.0)
        st["total_credit"] += float(r["Total_Credit"] or 0.0)
        st["net_balance"] += float(r["Net_Balance"] or 0.0)

        nt = float(r["Native_Tuition"] or 0.0)
        no = float(r["Native_Other_Fees"] or 0.0)
        nd = float(r["Native_Discounts"] or 0.0)
        np_ = float(r["Native_Payments"] or 0.0)
        ndr = float(r["Native_Debit"] or 0.0)
        ncr = float(r["Native_Credit"] or 0.0)
        nb = float(r["Native_Balance"] or 0.0)
        if any(abs(v) > 0.005 for v in (nt, no, nd, np_, ndr, ncr, nb)):
            cb = st["currencies"].setdefault(
                cur,
                {"gross_billed": 0.0, "discounts": 0.0, "payments": 0.0, "debit": 0.0, "credit": 0.0, "net_balance": 0.0},
            )
            cb["gross_billed"] += nt + no
            cb["discounts"] += nd
            cb["payments"] += np_
            cb["debit"] += ndr
            cb["credit"] += ncr
            cb["net_balance"] += nb

    # Filter to matching college / level
    filtered_students: list[dict] = []
    student_college_map: dict[int, str | None] = {}
    student_level_map: dict[int, str | None] = {}
    for sid, st in student_agg.items():
        student_college_map[sid] = st["college"]
        student_level_map[sid] = st["level"]
        if college != "All Colleges" and st["college"] != college:
            continue
        if level != "All Levels" and st["level"] != level:
            continue
        filtered_students.append(st)

    matched_sids = {st["sid"] for st in filtered_students}

    # Fold live Fawry/BM linked payments for students in scope
    linked_egp_by_sid: dict[int, float] = {}
    fawry_channel_count = 0
    fawry_channel_egp = 0.0
    bm_channel_count = 0
    bm_channel_egp = 0.0
    bm_channel_usd = 0.0
    linked_monthly: dict[str, dict[str, float]] = {}

    for p in linked:
        if p.student_id not in matched_sids:
            continue
        cur = (p.currency or "EGP").upper()
        amt = float(p.credit or 0.0)
        fx_p = usd_to_egp if cur == "USD" else 1.0
        amt_egp = amt * fx_p
        linked_egp_by_sid[p.student_id] = linked_egp_by_sid.get(p.student_id, 0.0) + amt_egp

        st = student_agg[p.student_id]
        cb = st["currencies"].setdefault(
            cur,
            {"gross_billed": 0.0, "discounts": 0.0, "payments": 0.0, "debit": 0.0, "credit": 0.0, "net_balance": 0.0},
        )
        cb["payments"] += amt
        cb["credit"] += amt
        cb["net_balance"] -= amt

        if fawry_bridge.is_bm_ref(p.fawry_ref):
            bm_channel_count += 1
            bm_channel_egp += amt_egp
            if cur == "USD":
                bm_channel_usd += amt
        else:
            fawry_channel_count += 1
            fawry_channel_egp += amt_egp

        if p.entry_date is not None:
            mkey = p.entry_date.strftime("%Y-%m")
            mb = linked_monthly.setdefault(mkey, {"collected": 0.0, "payment_count": 0})
            mb["collected"] += amt_egp
            mb["payment_count"] += 1

    # Aggregate core KPIs, college breakdown, standing, currency summary, balance tiers, top debtors
    gross_billed = 0.0
    total_discounts = 0.0
    total_payments = 0.0
    total_debit = 0.0
    total_credit = 0.0
    ledger_payments_egp = 0.0
    total_students = 0
    ug_count = 0
    pg_count = 0
    by_college: dict[str | None, dict] = {}
    currency_acc: dict[str, dict] = {}
    standing = {
        "settled": {"count": 0, "balance_egp": 0.0, "billed_egp": 0.0, "collected_egp": 0.0},
        "partial": {"count": 0, "balance_egp": 0.0, "billed_egp": 0.0, "collected_egp": 0.0},
        "unpaid": {"count": 0, "balance_egp": 0.0, "billed_egp": 0.0, "collected_egp": 0.0},
        "credit": {"count": 0, "balance_egp": 0.0, "billed_egp": 0.0, "collected_egp": 0.0},
        "no_activity": {"count": 0, "balance_egp": 0.0, "billed_egp": 0.0, "collected_egp": 0.0},
    }
    tier_defs = [
        ("< 10K", 0.0, 10_000.0),
        ("10K – 50K", 10_000.0, 50_000.0),
        ("50K – 150K", 50_000.0, 150_000.0),
        ("150K+", 150_000.0, None),
    ]
    tiers = [{"label": lbl, "count": 0, "balance_egp": 0.0} for lbl, _, _ in tier_defs]
    debtors: list[dict] = []

    for st in filtered_students:
        sid = st["sid"]
        eff_college = st["college"]
        eff_level = st["level"]
        tuition_billed = st["tuition_billed"]
        other_fees = st["other_fees"]
        discounts = st["discounts"]
        linked_paid = linked_egp_by_sid.get(sid, 0.0)
        ledger_paid = st["ledger_payments"]
        payments = ledger_paid + linked_paid
        row_debit = st["total_debit"]
        row_credit = st["total_credit"] + linked_paid
        net_row = st["net_balance"] - linked_paid
        gross_row = tuition_billed + other_fees
        net_rec_row = max(gross_row - discounts, 0.0)

        gross_billed += gross_row
        total_discounts += discounts
        total_payments += payments
        ledger_payments_egp += ledger_paid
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
                "Students_Owing": 0,
                "UG_Count": 0,
                "PG_Count": 0,
                "Tuition_Billed": 0.0,
                "Other_Fees": 0.0,
                "Discounts": 0.0,
                "Net_Receivable": 0.0,
                "Payments": 0.0,
                "Net_Balance": 0.0,
            }
            by_college[eff_college] = bucket
        bucket["Students"] += 1
        if net_row > 1.0:
            bucket["Students_Owing"] += 1
        if eff_level == "UG":
            bucket["UG_Count"] += 1
        elif eff_level == "PG":
            bucket["PG_Count"] += 1
        bucket["Tuition_Billed"] += tuition_billed
        bucket["Other_Fees"] += other_fees
        bucket["Discounts"] += discounts
        bucket["Net_Receivable"] += gross_row - discounts
        bucket["Payments"] += payments
        bucket["Net_Balance"] += net_row

        # Standing classification
        has_activity = gross_row > 0.01 or discounts > 0.01 or payments > 0.01 or abs(net_row) > 1.0
        if not has_activity:
            skey = "no_activity"
        elif net_row > 1.0:
            skey = "partial" if payments > 0.01 else "unpaid"
        elif net_row < -1.0:
            skey = "credit"
        else:
            skey = "settled"
        sb = standing[skey]
        sb["count"] += 1
        sb["balance_egp"] += net_row
        sb["billed_egp"] += net_rec_row
        sb["collected_egp"] += payments

        if net_row > 1.0:
            for idx, (_, lo, hi) in enumerate(tier_defs):
                if net_row >= lo and (hi is None or net_row < hi):
                    tiers[idx]["count"] += 1
                    tiers[idx]["balance_egp"] += net_row
                    break

        if net_row > 0.01:
            cur_bals = {
                c: _round2(v["net_balance"])
                for c, v in sorted(st["currencies"].items(), key=lambda kv: (_CURRENCY_ORDER.get(kv[0], 99), kv[0]))
                if abs(v["net_balance"]) > 0.01
            }
            debtors.append({
                "student_id": sid,
                "name": st["name"],
                "college": eff_college,
                "level": eff_level,
                "net_billed": _round2(net_rec_row),
                "paid": _round2(payments),
                "net_balance": _round2(net_row),
                "currency_balances": cur_bals,
                "is_sponsored": st["is_sponsored"],
                "sponsor_name": st["sponsor_name"],
                "has_hold": sid in hold_sids,
                "is_disputed": sid in disputed_sids,
            })

        # Native currency aggregation
        for cur, cv in st["currencies"].items():
            if not any(abs(cv[k]) > 0.005 for k in ("gross_billed", "discounts", "payments", "net_balance")):
                continue
            ca = currency_acc.setdefault(
                cur,
                {
                    "currency": cur,
                    "students": 0,
                    "gross_billed": 0.0,
                    "discounts": 0.0,
                    "payments": 0.0,
                    "net_balance": 0.0,
                    "students_owing": 0,
                    "total_owing": 0.0,
                    "students_credit": 0,
                    "total_credit": 0.0,
                },
            )
            ca["students"] += 1
            ca["gross_billed"] += cv["gross_billed"]
            ca["discounts"] += cv["discounts"]
            ca["payments"] += cv["payments"]
            ca["net_balance"] += cv["net_balance"]
            if cv["net_balance"] > 1.0:
                ca["students_owing"] += 1
                ca["total_owing"] += cv["net_balance"]
            elif cv["net_balance"] < -1.0:
                ca["students_credit"] += 1
                ca["total_credit"] += abs(cv["net_balance"])

    # Enhance college rows with collection/discount rates
    breakdown = []
    for b in sorted(by_college.values(), key=lambda x: (x["College"] is not None, str(x["College"] or ""))):
        net_rec = max(b["Net_Receivable"], 0.0)
        gross_col = b["Tuition_Billed"] + b["Other_Fees"]
        b["Tuition_Billed"] = _round2(b["Tuition_Billed"])
        b["Other_Fees"] = _round2(b["Other_Fees"])
        b["Discounts"] = _round2(b["Discounts"])
        b["Net_Receivable"] = _round2(b["Net_Receivable"])
        b["Payments"] = _round2(b["Payments"])
        b["Net_Balance"] = _round2(b["Net_Balance"])
        b["Collection_Rate"] = round((b["Payments"] / net_rec) * 100.0, 1) if net_rec > 0 else 0.0
        b["Discount_Rate"] = round((b["Discounts"] / gross_col) * 100.0, 1) if gross_col > 0 else 0.0
        breakdown.append(b)

    debtors.sort(key=lambda d: (-d["net_balance"], d["student_id"]))
    top_debtors = debtors[:10]

    currency_summary = []
    for cur in sorted(currency_acc, key=lambda c: (_CURRENCY_ORDER.get(c, 99), c)):
        ca = currency_acc[cur]
        net_exp = max(ca["gross_billed"] - ca["discounts"], 0.0)
        currency_summary.append({
            "currency": cur,
            "students": ca["students"],
            "gross_billed": _round2(ca["gross_billed"]),
            "discounts": _round2(ca["discounts"]),
            "net_expected": _round2(net_exp),
            "payments": _round2(ca["payments"]),
            "net_balance": _round2(ca["net_balance"]),
            "collection_rate": round((ca["payments"] / net_exp) * 100.0, 1) if net_exp > 0 else 0.0,
            "students_owing": ca["students_owing"],
            "total_owing": _round2(ca["total_owing"]),
            "students_credit": ca["students_credit"],
            "total_credit": _round2(ca["total_credit"]),
        })

    for sb in standing.values():
        sb["balance_egp"] = _round2(sb["balance_egp"])
        sb["billed_egp"] = _round2(sb["billed_egp"])
        sb["collected_egp"] = _round2(sb["collected_egp"])
    for t in tiers:
        t["balance_egp"] = _round2(t["balance_egp"])

    # Controls (holds & disputes within filtered student scope)
    matched_holds = matched_sids & hold_sids
    matched_disputes = matched_sids & disputed_sids
    net_by_sid = {st["sid"]: st["net_balance"] - linked_egp_by_sid.get(st["sid"], 0.0) for st in filtered_students}
    controls = {
        "holds_count": len(matched_holds),
        "holds_balance": _round2(sum(max(net_by_sid.get(sid, 0.0), 0.0) for sid in matched_holds)),
        "disputes_count": len(matched_disputes),
        "disputes_balance": _round2(sum(max(net_by_sid.get(sid, 0.0), 0.0) for sid in matched_disputes)),
    }

    # Scholarship breakdown (within filtered student scope)
    sch_by_cat: dict[str, dict] = {}
    for r in sch_rows:
        sid = int(r["student_id"]) if r["student_id"] is not None else None
        if sid not in matched_sids:
            continue
        amt = float(r["amount_egp"] or 0.0)
        if abs(amt) <= 0.005:
            continue
        cat = str(r["category"] or "Manual / Other Discounts")
        entry = sch_by_cat.setdefault(cat, {"name": cat, "sids": set(), "amount_egp": 0.0})
        entry["sids"].add(sid)
        entry["amount_egp"] += amt

    scholarship_breakdown = []
    for entry in sorted(sch_by_cat.values(), key=lambda x: -x["amount_egp"])[:8]:
        amt = _round2(entry["amount_egp"])
        scholarship_breakdown.append({
            "name": entry["name"],
            "student_count": len(entry["sids"]),
            "amount_egp": amt,
            "share_of_discounts_pct": round((amt / total_discounts) * 100.0, 1) if total_discounts > 0 else 0.0,
            "share_of_gross_pct": round((amt / gross_billed) * 100.0, 1) if gross_billed > 0 else 0.0,
        })

    # Monthly cashflow (within filtered student scope)
    month_acc: dict[str, dict[str, float]] = {}
    for r in month_rows:
        sid = int(r["student_id"]) if r["student_id"] is not None else None
        if sid not in matched_sids:
            continue
        m = str(r["month"] or "").strip()
        if len(m) != 7:
            continue
        mb = month_acc.setdefault(m, {"net_billed": 0.0, "collected": 0.0, "payment_count": 0})
        mb["net_billed"] += float(r["net_billed"] or 0.0)
        mb["collected"] += float(r["collected"] or 0.0)
        mb["payment_count"] += int(r["payment_count"] or 0)
    for m, lv in linked_monthly.items():
        mb = month_acc.setdefault(m, {"net_billed": 0.0, "collected": 0.0, "payment_count": 0})
        mb["collected"] += lv["collected"]
        mb["payment_count"] += int(lv["payment_count"])
    monthly_cashflow = [
        {
            "month": m,
            "net_billed": _round2(month_acc[m]["net_billed"]),
            "collected": _round2(month_acc[m]["collected"]),
            "payment_count": int(month_acc[m]["payment_count"]),
        }
        for m in sorted(month_acc)[-6:]
    ]

    # Open sponsor receivables
    sp_bal_map: dict[int, dict[str, float]] = {}
    for sp_id, cur, bal in sponsor_bal_rows:
        b = _round2(float(bal or 0.0))
        if abs(b) > 0.005:
            sp_bal_map.setdefault(int(sp_id), {})[str(cur or "EGP").upper()] = b

    sp_totals_by_cur: dict[str, float] = {}
    top_sponsors = []
    for sp in active_sponsors:
        bals = sp_bal_map.get(sp.id, {})
        for cur, b in bals.items():
            if b > 0.005:
                sp_totals_by_cur[cur] = _round2(sp_totals_by_cur.get(cur, 0.0) + b)
        egp_equiv = sum(b * (usd_to_egp if c == "USD" else 1.0) for c, b in bals.items() if b > 0.005)
        if egp_equiv > 0.005:
            top_sponsors.append({
                "id": sp.id,
                "name": sp.name,
                "sponsor_type": sp.sponsor_type,
                "balances": bals,
                "_sort": egp_equiv,
            })
    top_sponsors.sort(key=lambda s: (-s["_sort"], s["name"]))
    for s in top_sponsors:
        s.pop("_sort", None)

    net_balance = total_debit - total_credit
    net_adjustments = net_balance - (gross_billed - total_discounts - total_payments)

    if college != "All Colleges" or level != "All Levels":
        active_count = sum(
            1
            for sid in active_ids
            if (
                college == "All Colleges"
                or ((fawry_dir[sid].college if sid in fawry_dir and fawry_dir[sid].college else None) or student_college_map.get(sid)) == college
            )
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
        "currency_summary": currency_summary,
        "account_standing": standing,
        "balance_tiers": tiers,
        "top_debtors": top_debtors,
        "payment_channels": {
            "fawry": {"count": fawry_channel_count, "amount_egp": _round2(fawry_channel_egp)},
            "bm": {"count": bm_channel_count, "amount_egp": _round2(bm_channel_egp), "amount_usd": _round2(bm_channel_usd)},
            "ledger": {"amount_egp": _round2(ledger_payments_egp)},
        },
        "scholarship_breakdown": scholarship_breakdown,
        "monthly_cashflow": monthly_cashflow,
        "controls": controls,
        "sponsors_summary": {
            "active_sponsors": len(active_sponsors),
            "balances_by_currency": dict(sorted(sp_totals_by_cur.items(), key=lambda kv: (_CURRENCY_ORDER.get(kv[0], 99), kv[0]))),
            "top_sponsors": top_sponsors[:5],
        },
    }
