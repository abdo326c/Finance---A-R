from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from api.auth import get_current_user
import fawry_bridge
from concurrency import in_background
from helpers import get_usd_to_egp_rate, infer_student_level, normalize_student_level
from linked_payments import query_links, resolve_links
from models import (
    DisputeLog,
    FinancialStatusHistory,
    PaymentLink,
    ScholarshipType,
    Sponsor,
    SponsorTransaction,
    Student,
    StudentStatus,
    Transaction,
    get_current_workspace,
    get_db,
)
from read_cache import get_or_compute
from security import with_db_retry

router = APIRouter()

_CURRENCY_ORDER = {"EGP": 0, "USD": 1}
_TUITION_TYPES = {"Invoice", "Bulk Invoices (Tuition)"}
_OTHER_FEE_TYPES = {"Other Fees", "Bulk Other Fees"}
_DISCOUNT_TYPES = {"Discount", "Bulk Scholarships"}
_PAYMENT_TYPES = {"Payment Receipt", "Bulk Payments"}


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

    ws = get_current_workspace()
    cache_key = f"dash:{term}:{year}:{college}:{level}"

    return get_or_compute(
        ws,
        cache_key,
        120.0,
        lambda: _compute_dashboard_data(db, term, year, year_val, college, level),
    )


def _compute_dashboard_data(
    db: Session,
    term: str,
    year: str,
    year_val: int,
    college: str,
    level: str,
):
    links = with_db_retry(lambda: query_links(
        db,
        terms=[term] if term != "All Terms" else None,
        years=[year_val] if year != "All Years" else None,
    ))
    linked_future = in_background(resolve_links, links)

    usd_to_egp = with_db_retry(lambda: get_usd_to_egp_rate(db))

    # Single-pass reads per table (replaces 3 heavy CTE/ROW_NUMBER full scans = ~86k rows_read).
    local_students = with_db_retry(lambda: (
        db.query(
            Student.id,
            Student.name,
            Student.college,
            Student.level,
            Student.is_sponsored,
            Student.sponsor_name,
        ).all()
    ))
    status_rows = with_db_retry(lambda: (
        db.query(
            StudentStatus.id,
            StudentStatus.student_id,
            StudentStatus.term,
            StudentStatus.academic_year,
            StudentStatus.status,
        ).all()
    ))
    sch_types = {
        int(st_id): name
        for st_id, name in with_db_retry(lambda: db.query(ScholarshipType.id, ScholarshipType.name).all())
    }

    tx_q = db.query(
        Transaction.student_id,
        Transaction.currency,
        Transaction.transaction_type,
        Transaction.debit,
        Transaction.credit,
        Transaction.entry_date,
        Transaction.scholarship_type_id,
        Transaction.description,
    )
    if term != "All Terms":
        tx_q = tx_q.filter(Transaction.term == term)
    if year != "All Years":
        tx_q = tx_q.filter(Transaction.academic_year == year_val)
    tx_rows = with_db_retry(lambda: tx_q.all())

    # Preserve exact ar_ids semantics (all students ever present in A/R tables)
    ar_ids: set[int] = {int(s[0]) for s in local_students if s[0] is not None}
    local_by_id = {int(s[0]): s for s in local_students if s[0] is not None}
    ar_ids.update(int(r[0]) for r in tx_rows if r[0] is not None)
    ar_ids.update(int(r[1]) for r in status_rows if r[1] is not None)
    ar_ids.update(int(lnk.student_id) for lnk in links if getattr(lnk, "student_id", None) is not None)
    if term != "All Terms" or year != "All Years":
        all_tx_sids = with_db_retry(lambda: (
            db.query(Transaction.student_id).filter(Transaction.student_id.isnot(None)).distinct().all()
        ))
        ar_ids.update(int(r[0]) for r in all_tx_sids if r[0] is not None)
        all_link_sids = with_db_retry(lambda: (
            db.query(PaymentLink.student_id).filter(PaymentLink.student_id.isnot(None)).distinct().all()
        ))
        ar_ids.update(int(r[0]) for r in all_link_sids if r[0] is not None)

    # Fetch only A/R students from Fawry student_master (instead of all 22k+ rows)
    dir_future = in_background(fawry_bridge.get_students_by_ids, sorted(ar_ids)) if ar_ids else None

    # Latest student status & active IDs from single status_rows scan
    latest_status_by_sid: dict[int, tuple[int, str]] = {}
    active_ids_set: set[int] = set()
    for st_row_id, sid_raw, st_term, st_year, st_status in status_rows:
        if sid_raw is None:
            continue
        sid = int(sid_raw)
        row_id = int(st_row_id or 0)
        prev = latest_status_by_sid.get(sid)
        if prev is None or row_id > prev[0]:
            latest_status_by_sid[sid] = (row_id, str(st_status or "Not Set"))
        if st_status == "Active":
            if (term == "All Terms" or st_term == term) and (year == "All Years" or st_year == year_val):
                active_ids_set.add(sid)
    latest_status = {sid: val[1] for sid, val in latest_status_by_sid.items()}
    active_ids = list(active_ids_set)

    # Latest financial hold status per student
    fin_rows = with_db_retry(lambda: (
        db.query(
            FinancialStatusHistory.id,
            FinancialStatusHistory.student_id,
            FinancialStatusHistory.created_at,
            FinancialStatusHistory.status,
        ).all()
    ))
    latest_fin_by_sid: dict[int, tuple[tuple[str, int], str]] = {}
    for fh_id, sid_raw, created_at, fh_status in fin_rows:
        if sid_raw is None:
            continue
        sid = int(sid_raw)
        sort_key = (str(created_at or ""), int(fh_id or 0))
        prev = latest_fin_by_sid.get(sid)
        if prev is None or sort_key > prev[0]:
            latest_fin_by_sid[sid] = (sort_key, str(fh_status or ""))
    hold_sids = {sid for sid, (_, st) in latest_fin_by_sid.items() if st == "Financial Hold"}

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

    fawry_dir = dir_future.result() if dir_future else {}
    linked = linked_future.result()

    # Initialize student_agg for every non-Test student in ar_ids
    student_agg: dict[int, dict] = {}
    for sid in ar_ids:
        if latest_status.get(sid, "Not Set") == "Test":
            continue
        ls_row = local_by_id.get(sid)
        fs = fawry_dir.get(sid)
        local_name = ls_row[1] if ls_row else None
        local_college = ls_row[2] if ls_row else None
        local_level = ls_row[3] if ls_row else None
        is_sponsored = bool(ls_row[4]) if ls_row else False
        sponsor_name = ls_row[5] if ls_row else None
        eff_college = (fs.college if fs and fs.college else None) or local_college
        eff_level = infer_student_level((fs.level if fs else None) or local_level, program=fs.program if fs else None)
        eff_name = (fs.full_name if fs and fs.full_name else None) or local_name or f"Student {sid}"
        student_agg[sid] = {
            "sid": sid,
            "name": eff_name,
            "college": eff_college,
            "level": eff_level,
            "is_sponsored": is_sponsored,
            "sponsor_name": sponsor_name,
            "tuition_billed": 0.0,
            "other_fees": 0.0,
            "discounts": 0.0,
            "ledger_payments": 0.0,
            "total_debit": 0.0,
            "total_credit": 0.0,
            "net_balance": 0.0,
            "currencies": {},
        }

    # Single Python pass over tx_rows builds student aggregates, scholarships, and monthly cashflow
    sch_by_sid_cat: dict[tuple[int, str], float] = {}
    month_by_sid_m: dict[tuple[int, str], list] = {}

    for sid_raw, cur_raw, tx_type, debit_raw, credit_raw, entry_date, sch_type_id, description in tx_rows:
        if sid_raw is None:
            continue
        sid = int(sid_raw)
        st = student_agg.get(sid)
        if st is None:
            continue  # Test student

        cur = str(cur_raw or "EGP").upper()
        fx = usd_to_egp if cur == "USD" else 1.0
        dr = float(debit_raw or 0.0)
        cr = float(credit_raw or 0.0)
        dr_egp = dr * fx
        cr_egp = cr * fx

        st["total_debit"] += dr_egp
        st["total_credit"] += cr_egp
        st["net_balance"] += dr_egp - cr_egp

        cb = st["currencies"].setdefault(
            cur,
            {"gross_billed": 0.0, "discounts": 0.0, "payments": 0.0, "debit": 0.0, "credit": 0.0, "net_balance": 0.0},
        )
        cb["debit"] += dr
        cb["credit"] += cr
        cb["net_balance"] += dr - cr

        if tx_type in _TUITION_TYPES:
            st["tuition_billed"] += dr_egp
            cb["gross_billed"] += dr
        elif tx_type in _OTHER_FEE_TYPES:
            st["other_fees"] += dr_egp
            cb["gross_billed"] += dr
        elif tx_type in _DISCOUNT_TYPES:
            net_disc = cr - dr
            net_disc_egp = net_disc * fx
            st["discounts"] += net_disc_egp
            cb["discounts"] += net_disc
            cat = sch_types.get(int(sch_type_id)) if sch_type_id is not None else None
            if not cat:
                if str(description or "").lower().startswith("sponsor share"):
                    cat = "Sponsor Share"
                elif tx_type == "Bulk Scholarships":
                    cat = "Bulk Scholarships"
                else:
                    cat = "Manual / Other Discounts"
            skey = (sid, cat)
            sch_by_sid_cat[skey] = sch_by_sid_cat.get(skey, 0.0) + net_disc_egp
        elif tx_type in _PAYMENT_TYPES:
            net_pay = cr - dr
            st["ledger_payments"] += net_pay * fx
            cb["payments"] += net_pay

        if entry_date is not None:
            m = str(entry_date)[:7]
            if len(m) == 7:
                mkey = (sid, m)
                mb = month_by_sid_m.get(mkey)
                if mb is None:
                    mb = [0.0, 0.0, 0]
                    month_by_sid_m[mkey] = mb
                if tx_type in _TUITION_TYPES or tx_type in _OTHER_FEE_TYPES:
                    mb[0] += dr_egp
                elif tx_type in _DISCOUNT_TYPES:
                    mb[0] -= (cr - dr) * fx
                elif tx_type in _PAYMENT_TYPES:
                    mb[1] += (cr - dr) * fx
                    if (cr - dr) > 0:
                        mb[2] += 1

    # Drop empty currency buckets (matches old `any(abs(v) > 0.005 ...)` check)
    for st in student_agg.values():
        st["currencies"] = {
            cur: cb
            for cur, cb in st["currencies"].items()
            if any(abs(v) > 0.005 for v in cb.values())
        }

    sch_rows = [
        {"student_id": sid, "category": cat, "amount_egp": amt}
        for (sid, cat), amt in sch_by_sid_cat.items()
    ]
    month_rows = [
        {"student_id": sid, "month": m, "net_billed": mb[0], "collected": mb[1], "payment_count": mb[2]}
        for (sid, m), mb in month_by_sid_m.items()
    ]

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
