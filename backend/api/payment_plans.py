import io
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

import fawry_bridge
from api.auth import get_current_user, require_accountant, require_admin
from helpers import (
    TUITION_TX_TYPES,
    academic_year_label_to_tx_year,
    bulk_insert_transactions,
    get_semester_rank,
    get_tuition_currency_map,
    new_batch_id,
    normalize_academic_year_label,
)
from linked_payments import query_links, resolve_links
from models import (
    FinancialStatusHistory,
    PaymentPlan,
    PaymentPlanFeeLog,
    PaymentPlanInstallment,
    PowerCampusHoldState,
    Student,
    StudentPaymentOverride,
    Transaction,
    get_db,
    next_ref_block,
    note_transaction_years,
    round_money,
    write_audit,
)
from security import safe_filename, sanitize_dataframe_for_excel, with_db_retry

logger = logging.getLogger(__name__)

router = APIRouter()

DISCOUNT_TX_TYPES = ("Discount", "Bulk Scholarships", "Scholarship", "Scholarship Adjustment")
OTHER_FEE_TX_TYPES = ("Other Fees", "Bulk Other Fees")
PAYMENT_TX_TYPES = ("Payment Receipt", "Bulk Payments")
_TUITION_SQL_SET = ", ".join(f"'{t}'" for t in TUITION_TX_TYPES)
_DISCOUNT_SQL_SET = ", ".join(f"'{t}'" for t in DISCOUNT_TX_TYPES)
_OTHER_FEE_SQL_SET = ", ".join(f"'{t}'" for t in OTHER_FEE_TX_TYPES)
_PAYMENT_SQL_SET = ", ".join(f"'{t}'" for t in PAYMENT_TX_TYPES)


# ─────────────────────────────────────────────────────────────────────────────
# Pydantic Schemas
# ─────────────────────────────────────────────────────────────────────────────

class InstallmentItemIn(BaseModel):
    seq: int = Field(ge=1)
    label: str = Field(min_length=1, max_length=80)
    percentage: float = Field(gt=0.0, le=100.0)
    due_date: date
    grace_days: int = Field(default=0, ge=0, le=365)


class PaymentPlanPayload(BaseModel):
    name: str = Field(min_length=1, max_length=140)
    term: str = Field(min_length=1, max_length=40)
    academic_year: str = Field(min_length=4, max_length=20)
    is_active: bool = True
    tolerance_egp: float = Field(default=50.0, ge=0.0)
    tolerance_usd: float = Field(default=5.0, ge=0.0)
    late_fee_enabled: bool = False
    late_fee_type: str = Field(default="fixed")
    late_fee_amount_egp: float = Field(default=0.0, ge=0.0)
    late_fee_amount_usd: float = Field(default=0.0, ge=0.0)
    late_fee_percent: float = Field(default=0.0, ge=0.0, le=100.0)
    hold_enabled: bool = False
    hold_fee_enabled: bool = False
    hold_fee_amount_egp: float = Field(default=0.0, ge=0.0)
    hold_fee_amount_usd: float = Field(default=0.0, ge=0.0)
    exclude_sponsored: bool = True
    include_prior_arrears: bool = True
    notes: Optional[str] = None
    installments: list[InstallmentItemIn] = Field(min_length=1)


class StudentOverrideIn(BaseModel):
    installment_seq: Optional[int] = Field(default=None, ge=1)
    custom_due_date: Optional[date] = None
    exempt_late_fee: bool = False
    exempt_hold: bool = False
    custom_schedule: Optional[list[InstallmentItemIn]] = None
    notes: Optional[str] = None


class PowerCampusConfirmIn(BaseModel):
    action: str  # "apply_hold" | "remove_hold"
    student_ids: list[int] = Field(min_length=1)
    note: Optional[str] = None


class ApplyFeesIn(BaseModel):
    student_ids: Optional[list[int]] = None
    include_late_fees: bool = True
    include_hold_fees: bool = True
    entry_date: Optional[date] = None
    as_of_date: Optional[date] = None


# ─────────────────────────────────────────────────────────────────────────────
# Validation & Serialization Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _validate_installments(items: list[InstallmentItemIn]) -> list[InstallmentItemIn]:
    if not items:
        raise HTTPException(status_code=400, detail="At least one installment is required.")
    ordered = sorted(items, key=lambda x: x.seq)
    total_pct = round(sum(float(i.percentage) for i in ordered), 4)
    if abs(total_pct - 100.0) > 0.05:
        raise HTTPException(
            status_code=400,
            detail=f"Installment percentages must sum to 100% (currently {total_pct:.2f}%).",
        )
    return ordered


def _normalize_ay_or_400(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if cleaned.isdigit() and len(cleaned) == 4:
        cleaned = f"{cleaned}/{int(cleaned) + 1}"
    try:
        return normalize_academic_year_label(cleaned)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_plan_payload(payload: PaymentPlanPayload) -> tuple[str, str, list[InstallmentItemIn]]:
    term = payload.term.strip().title()
    ay_label = _normalize_ay_or_400(payload.academic_year)
    try:
        tx_yr = academic_year_label_to_tx_year(ay_label, term)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if tx_yr is None:
        raise HTTPException(status_code=400, detail="Invalid academic year format (expected e.g. 2026/2027).")
    if payload.late_fee_type not in ("fixed", "percent"):
        raise HTTPException(status_code=400, detail="late_fee_type must be 'fixed' or 'percent'.")
    if not payload.hold_enabled and payload.hold_fee_enabled:
        payload.hold_fee_enabled = False
    ordered = _validate_installments(payload.installments)
    return term, ay_label, ordered


def _plan_rank(term: str, academic_year_raw: Any) -> int:
    try:
        tx_yr = academic_year_label_to_tx_year(str(academic_year_raw or ""), str(term or ""))
    except ValueError:
        try:
            tx_yr = int(academic_year_raw)
        except (TypeError, ValueError):
            tx_yr = 0
    return get_semester_rank(str(term or ""), int(tx_yr))


def _serialize_installment(inst: PaymentPlanInstallment) -> dict[str, Any]:
    return {
        "id": inst.id,
        "seq": inst.seq,
        "label": inst.label,
        "percentage": float(inst.percentage),
        "due_date": inst.due_date.isoformat(),
        "grace_days": int(inst.grace_days or 0),
    }


def _serialize_plan(plan: PaymentPlan, installments: list[PaymentPlanInstallment]) -> dict[str, Any]:
    return {
        "id": plan.id,
        "name": plan.name,
        "term": plan.term,
        "academic_year": plan.academic_year,
        "is_active": bool(plan.is_active),
        "tolerance_egp": round_money(plan.tolerance_egp),
        "tolerance_usd": round_money(plan.tolerance_usd),
        "late_fee_enabled": bool(plan.late_fee_enabled),
        "late_fee_type": plan.late_fee_type,
        "late_fee_amount_egp": round_money(plan.late_fee_amount_egp),
        "late_fee_amount_usd": round_money(plan.late_fee_amount_usd),
        "late_fee_percent": float(plan.late_fee_percent or 0.0),
        "hold_enabled": bool(plan.hold_enabled),
        "hold_fee_enabled": bool(plan.hold_fee_enabled),
        "hold_fee_amount_egp": round_money(plan.hold_fee_amount_egp),
        "hold_fee_amount_usd": round_money(plan.hold_fee_amount_usd),
        "exclude_sponsored": bool(plan.exclude_sponsored),
        "include_prior_arrears": bool(plan.include_prior_arrears),
        "notes": plan.notes,
        "created_by": plan.created_by,
        "created_at": plan.created_at.isoformat() if plan.created_at else None,
        "updated_by": plan.updated_by,
        "updated_at": plan.updated_at.isoformat() if plan.updated_at else None,
        "installments": [_serialize_installment(i) for i in sorted(installments, key=lambda x: x.seq)],
    }


def _get_plan_or_404(db: Session, plan_id: int) -> PaymentPlan:
    plan = db.get(PaymentPlan, plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Payment plan not found.")
    return plan


# ─────────────────────────────────────────────────────────────────────────────
# Evaluation Engine
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_linked_payments_safe(db: Session, terms: list[str] | None = None, years: list[int] | None = None):
    links = query_links(db, terms=terms, years=years)
    if not links:
        return []
    try:
        return resolve_links(links)
    except Exception as exc:
        logger.warning("Linked payments lookup skipped in Payment Plans: %s", exc)
        return []


def _load_semester_aggregates(db: Session, term: str, tx_year: int) -> dict[tuple[int, str], dict[str, Any]]:
    sql = text(f"""
        SELECT
            t.student_id,
            UPPER(COALESCE(NULLIF(TRIM(t.currency), ''), 'EGP')) AS cur,
            COALESCE(SUM(CASE WHEN t.transaction_type IN ({_TUITION_SQL_SET}) THEN t.debit - t.credit ELSE 0 END), 0.0) AS gross_tuition,
            COALESCE(SUM(CASE WHEN t.transaction_type IN ({_DISCOUNT_SQL_SET}) THEN t.credit - t.debit ELSE 0 END), 0.0) AS discounts,
            COALESCE(SUM(CASE WHEN t.transaction_type IN ({_OTHER_FEE_SQL_SET}) AND (t.batch_id IS NULL OR t.batch_id NOT LIKE 'PP-FEE-%') THEN t.debit - t.credit ELSE 0 END), 0.0) AS other_fees,
            COALESCE(SUM(CASE WHEN t.transaction_type IN ({_PAYMENT_SQL_SET}) THEN t.credit - t.debit ELSE 0 END), 0.0) AS ledger_payments,
            MAX(CASE WHEN t.transaction_type IN ({_PAYMENT_SQL_SET}) AND (t.credit - t.debit) > 0 THEN t.entry_date ELSE NULL END) AS last_payment_date
        FROM transactions t
        WHERE t.term = :term AND t.academic_year = :tx_year
        GROUP BY t.student_id, UPPER(COALESCE(NULLIF(TRIM(t.currency), ''), 'EGP'))
    """)
    rows = with_db_retry(lambda: db.execute(sql, {"term": term, "tx_year": tx_year}).mappings().all())
    out: dict[tuple[int, str], dict[str, Any]] = {}
    for r in rows:
        sid = int(r["student_id"])
        cur = str(r["cur"] or "EGP").upper()
        last_dt = r["last_payment_date"]
        out[(sid, cur)] = {
            "gross_tuition": float(r["gross_tuition"] or 0.0),
            "discounts": float(r["discounts"] or 0.0),
            "other_fees": float(r["other_fees"] or 0.0),
            "ledger_payments": float(r["ledger_payments"] or 0.0),
            "linked_payments": 0.0,
            "last_payment_date": str(last_dt)[:10] if last_dt else None,
        }

    for lp in _resolve_linked_payments_safe(db, terms=[term], years=[tx_year]):
        sid = int(lp.student_id)
        cur = str(lp.currency or "EGP").upper()
        amt = float(lp.credit or 0.0) - float(lp.debit or 0.0)
        entry = out.setdefault(
            (sid, cur),
            {
                "gross_tuition": 0.0,
                "discounts": 0.0,
                "other_fees": 0.0,
                "ledger_payments": 0.0,
                "linked_payments": 0.0,
                "last_payment_date": None,
            },
        )
        entry["linked_payments"] += amt
        if lp.entry_date and amt > 0:
            ds = lp.entry_date.isoformat() if isinstance(lp.entry_date, date) else str(lp.entry_date)[:10]
            if not entry["last_payment_date"] or ds > entry["last_payment_date"]:
                entry["last_payment_date"] = ds
    return out


def _load_prior_arrears(db: Session, plan_term: str, plan_tx_year: int) -> dict[tuple[int, str], float]:
    plan_rank = get_semester_rank(plan_term, plan_tx_year)
    sql = text("""
        SELECT
            t.student_id,
            t.term,
            t.academic_year,
            UPPER(COALESCE(NULLIF(TRIM(t.currency), ''), 'EGP')) AS cur,
            COALESCE(SUM(t.debit - t.credit), 0.0) AS net_bal
        FROM transactions t
        GROUP BY t.student_id, t.term, t.academic_year, UPPER(COALESCE(NULLIF(TRIM(t.currency), ''), 'EGP'))
    """)
    rows = with_db_retry(lambda: db.execute(sql).mappings().all())
    prior: dict[tuple[int, str], float] = {}
    for r in rows:
        if get_semester_rank(str(r["term"] or ""), int(r["academic_year"] or 0)) < plan_rank:
            key = (int(r["student_id"]), str(r["cur"] or "EGP").upper())
            prior[key] = prior.get(key, 0.0) + float(r["net_bal"] or 0.0)

    # Subtract live linked payments belonging to prior semesters
    for lp in _resolve_linked_payments_safe(db):
        if get_semester_rank(str(lp.term or ""), int(lp.academic_year or 0)) < plan_rank:
            key = (int(lp.student_id), str(lp.currency or "EGP").upper())
            amt = float(lp.credit or 0.0) - float(lp.debit or 0.0)
            prior[key] = prior.get(key, 0.0) - amt
    return {k: round_money(max(0.0, v)) for k, v in prior.items() if v > 0.01}


def _fetch_student_meta(db: Session, sids: list[int]) -> dict[int, dict[str, Any]]:
    if not sids:
        return {}
    sql = text("""
        WITH latest_status AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
            FROM student_statuses
        )
        SELECT s.id AS sid, s.name, s.college, s.level, s.nationality,
               s.email, s.is_sponsored, s.sponsor_name,
               COALESCE(ls.status, 'Not Set') AS status
        FROM students s
        LEFT JOIN latest_status ls ON ls.student_id = s.id AND ls.rn = 1
        WHERE s.id IN :ids
    """).bindparams(bindparam("ids", expanding=True))
    meta: dict[int, dict[str, Any]] = {}
    for i in range(0, len(sids), 500):
        chunk = sids[i:i + 500]
        for r in db.execute(sql, {"ids": chunk}).mappings().all():
            meta[int(r["sid"])] = dict(r)

    try:
        fawry_map = fawry_bridge.get_students_by_ids(sids)
    except Exception:
        fawry_map = {}

    for sid in sids:
        fs = fawry_map.get(sid)
        m = meta.setdefault(
            sid,
            {
                "sid": sid,
                "name": None,
                "college": None,
                "level": None,
                "nationality": None,
                "email": None,
                "is_sponsored": False,
                "sponsor_name": None,
                "status": "Not Set",
            },
        )
        if fs:
            m["name"] = getattr(fs, "name", None) or m["name"]
            m["college"] = getattr(fs, "college", None) or m["college"]
            m["level"] = getattr(fs, "level", None) or m["level"]
            m["nationality"] = getattr(fs, "nationality", None) or m["nationality"]
            m["email"] = getattr(fs, "email", None) or m["email"]
    return meta


def _parse_override_schedule(
    base_insts: list[PaymentPlanInstallment],
    override: Optional[StudentPaymentOverride],
) -> list[dict[str, Any]]:
    if override and override.custom_schedule_json:
        try:
            raw = json.loads(override.custom_schedule_json)
            if isinstance(raw, list) and raw:
                sched = []
                for idx, item in enumerate(sorted(raw, key=lambda x: int(x.get("seq", 999))), start=1):
                    dd = item["due_date"]
                    if isinstance(dd, str):
                        dd = date.fromisoformat(dd[:10])
                    sched.append({
                        "seq": int(item.get("seq") or idx),
                        "label": str(item.get("label") or f"Installment {idx}"),
                        "percentage": float(item["percentage"]),
                        "due_date": dd,
                        "grace_days": int(item.get("grace_days") or 0),
                    })
                return sched
        except Exception as exc:
            logger.warning("Ignoring invalid custom_schedule_json for override %s: %s", override.id, exc)

    sched = [
        {
            "seq": int(i.seq),
            "label": i.label,
            "percentage": float(i.percentage),
            "due_date": i.due_date,
            "grace_days": int(i.grace_days or 0),
        }
        for i in sorted(base_insts, key=lambda x: x.seq)
    ]
    if override and override.custom_due_date:
        for item in sched:
            if override.installment_seq is not None:
                if item["seq"] == override.installment_seq:
                    item["due_date"] = override.custom_due_date
            elif item["due_date"] < override.custom_due_date:
                item["due_date"] = override.custom_due_date
    return sched


def _evaluate_plan(
    db: Session,
    plan: PaymentPlan,
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    eval_date = as_of or date.today()
    try:
        tx_year = academic_year_label_to_tx_year(plan.academic_year, plan.term)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid academic year '{plan.academic_year}' on plan.") from exc

    base_insts = (
        db.query(PaymentPlanInstallment)
        .filter(PaymentPlanInstallment.plan_id == plan.id)
        .order_by(PaymentPlanInstallment.seq.asc())
        .all()
    )

    sem_agg = _load_semester_aggregates(db, plan.term, tx_year)
    prior_map = _load_prior_arrears(db, plan.term, tx_year) if plan.include_prior_arrears else {}

    overrides = {
        int(ov.student_id): ov
        for ov in db.query(StudentPaymentOverride).filter(StudentPaymentOverride.plan_id == plan.id).all()
    }
    hold_states = {
        int(hs.student_id): hs
        for hs in db.query(PowerCampusHoldState).all()
    }
    applied_fees: dict[tuple[int, int, str], PaymentPlanFeeLog] = {
        (int(fl.student_id), int(fl.installment_seq), str(fl.fee_kind)): fl
        for fl in db.query(PaymentPlanFeeLog).filter(PaymentPlanFeeLog.plan_id == plan.id).all()
    }

    candidate_sids = sorted({sid for (sid, _c) in sem_agg.keys()} | {sid for sid, hs in hold_states.items() if hs.is_held})
    if not candidate_sids:
        return {
            "plan": _serialize_plan(plan, base_insts),
            "as_of_date": eval_date.isoformat(),
            "kpis": {
                "total_students": 0,
                "paid_count": 0,
                "grace_count": 0,
                "overdue_count": 0,
                "partial_count": 0,
                "upcoming_count": 0,
                "apply_hold_count": 0,
                "remove_hold_count": 0,
                "held_count": 0,
                "eligible_fees_count": 0,
                "net_tuition_egp": 0.0,
                "net_tuition_usd": 0.0,
                "collected_egp": 0.0,
                "collected_usd": 0.0,
                "overdue_egp": 0.0,
                "overdue_usd": 0.0,
            },
            "students": [],
            "powercampus_queue": [],
            "fee_candidates": [],
        }

    meta_map = _fetch_student_meta(db, candidate_sids)
    cur_map = get_tuition_currency_map(db, candidate_sids)

    rows: list[dict[str, Any]] = []
    queue: list[dict[str, Any]] = []
    fee_candidates: list[dict[str, Any]] = []

    kpis = {
        "total_students": 0,
        "paid_count": 0,
        "grace_count": 0,
        "overdue_count": 0,
        "partial_count": 0,
        "upcoming_count": 0,
        "apply_hold_count": 0,
        "remove_hold_count": 0,
        "held_count": 0,
        "eligible_fees_count": 0,
        "net_tuition_egp": 0.0,
        "net_tuition_usd": 0.0,
        "collected_egp": 0.0,
        "collected_usd": 0.0,
        "overdue_egp": 0.0,
        "overdue_usd": 0.0,
    }

    for sid in candidate_sids:
        meta = meta_map.get(sid, {})
        if str(meta.get("status") or "").strip().lower() == "test":
            continue

        cur = cur_map.get(sid, "EGP")
        agg = sem_agg.get((sid, cur), {})
        gross_tuition = round_money(agg.get("gross_tuition", 0.0))
        discounts = round_money(agg.get("discounts", 0.0))
        net_tuition = round_money(max(0.0, gross_tuition - discounts))
        other_fees = round_money(agg.get("other_fees", 0.0))
        total_payments = round_money(agg.get("ledger_payments", 0.0) + agg.get("linked_payments", 0.0))
        tuition_payments = round_money(max(0.0, total_payments - max(0.0, other_fees)))

        pc_state = hold_states.get(sid)
        pc_held = bool(pc_state.is_held) if pc_state else False
        pc_for_this_plan = pc_state is None or pc_state.last_plan_id in (None, plan.id)

        # Students with zero net tuition are skipped unless PowerCampus currently shows them held under this plan
        if net_tuition <= 0.01 and not (pc_held and pc_for_this_plan):
            continue

        override = overrides.get(sid)
        schedule = _parse_override_schedule(base_insts, override)
        tol = float(plan.tolerance_usd if cur == "USD" else plan.tolerance_egp)

        # Allocate installment targets so sum(targets) == net_tuition exactly
        alloc_pool = 0.0
        inst_results: list[dict[str, Any]] = []
        pay_pool = tuition_payments
        overdue_amt = 0.0
        grace_amt = 0.0
        due_to_date = 0.0

        for idx, item in enumerate(schedule):
            if net_tuition <= 0.01:
                target = 0.0
            elif idx == len(schedule) - 1:
                target = round_money(max(0.0, net_tuition - alloc_pool))
            else:
                target = round_money(net_tuition * (float(item["percentage"]) / 100.0))
                alloc_pool = round_money(alloc_pool + target)

            paid_amt = round_money(min(pay_pool, target))
            pay_pool = round_money(max(0.0, pay_pool - paid_amt))
            remaining_amt = round_money(max(0.0, target - paid_amt))
            eff_deadline = item["due_date"] + timedelta(days=int(item["grace_days"]))

            if target <= 0.01 or remaining_amt <= tol:
                inst_status = "paid"
            elif eval_date <= item["due_date"]:
                inst_status = "partial" if paid_amt > 0.01 else "upcoming"
            elif eval_date <= eff_deadline:
                inst_status = "grace"
            else:
                inst_status = "overdue"

            if eval_date > eff_deadline:
                due_to_date = round_money(due_to_date + target)
            if inst_status == "overdue":
                overdue_amt = round_money(overdue_amt + remaining_amt)
            elif inst_status == "grace":
                grace_amt = round_money(grace_amt + remaining_amt)

            inst_results.append({
                "seq": int(item["seq"]),
                "label": item["label"],
                "percentage": float(item["percentage"]),
                "due_date": item["due_date"].isoformat(),
                "effective_deadline": eff_deadline.isoformat(),
                "grace_days": int(item["grace_days"]),
                "target": target,
                "paid": paid_amt,
                "remaining": remaining_amt,
                "status": inst_status,
            })

            # Fee candidates for overdue installments (if not sponsored/exempt and not yet logged)
            is_sponsored_exempt = bool(plan.exclude_sponsored and meta.get("is_sponsored"))
            exempt_late = bool(override and override.exempt_late_fee)
            exempt_hold = bool(override and override.exempt_hold)

            if inst_status == "overdue" and not is_sponsored_exempt:
                if plan.late_fee_enabled and not exempt_late and (sid, int(item["seq"]), "late_fee") not in applied_fees:
                    if plan.late_fee_type == "percent":
                        lf_amt = round_money(remaining_amt * (float(plan.late_fee_percent or 0.0) / 100.0))
                    else:
                        lf_amt = round_money(plan.late_fee_amount_usd if cur == "USD" else plan.late_fee_amount_egp)
                    if lf_amt > 0:
                        fee_candidates.append({
                            "student_id": sid,
                            "student_name": meta.get("name") or f"Student {sid}",
                            "college": meta.get("college") or "-",
                            "installment_seq": int(item["seq"]),
                            "installment_label": item["label"],
                            "fee_kind": "late_fee",
                            "amount": lf_amt,
                            "currency": cur,
                            "overdue_amount": remaining_amt,
                            "due_date": item["due_date"].isoformat(),
                        })

                if plan.hold_enabled and plan.hold_fee_enabled and not exempt_hold and (sid, int(item["seq"]), "hold_fee") not in applied_fees:
                    hf_amt = round_money(plan.hold_fee_amount_usd if cur == "USD" else plan.hold_fee_amount_egp)
                    if hf_amt > 0:
                        fee_candidates.append({
                            "student_id": sid,
                            "student_name": meta.get("name") or f"Student {sid}",
                            "college": meta.get("college") or "-",
                            "installment_seq": int(item["seq"]),
                            "installment_label": item["label"],
                            "fee_kind": "hold_fee",
                            "amount": hf_amt,
                            "currency": cur,
                            "overdue_amount": remaining_amt,
                            "due_date": item["due_date"].isoformat(),
                        })

        prior_arrears = round_money(prior_map.get((sid, cur), 0.0))
        has_prior_arrears = bool(plan.include_prior_arrears and prior_arrears > tol)
        total_remaining = round_money(max(0.0, net_tuition - tuition_payments))
        is_sponsored_exempt = bool(plan.exclude_sponsored and meta.get("is_sponsored"))
        exempt_hold = bool(override and override.exempt_hold)

        should_hold = bool(
            plan.hold_enabled
            and not is_sponsored_exempt
            and not exempt_hold
            and ((overdue_amt > tol) or has_prior_arrears)
        )

        if should_hold and not pc_held:
            pc_action = "apply_hold"
            kpis["apply_hold_count"] += 1
        elif pc_held and not should_hold and pc_for_this_plan:
            pc_action = "remove_hold"
            kpis["remove_hold_count"] += 1
        elif pc_held:
            pc_action = "held"
            kpis["held_count"] += 1
        else:
            pc_action = "clear"

        if total_remaining <= tol and not has_prior_arrears:
            overall_status = "paid"
            kpis["paid_count"] += 1
        elif overdue_amt > tol:
            overall_status = "overdue"
            kpis["overdue_count"] += 1
        elif grace_amt > tol:
            overall_status = "grace"
            kpis["grace_count"] += 1
        elif tuition_payments > 0.01:
            overall_status = "partial"
            kpis["partial_count"] += 1
        else:
            overall_status = "upcoming"
            kpis["upcoming_count"] += 1

        kpis["total_students"] += 1
        cur_suffix = "usd" if cur == "USD" else "egp"
        kpis[f"net_tuition_{cur_suffix}"] = round_money(kpis[f"net_tuition_{cur_suffix}"] + net_tuition)
        kpis[f"collected_{cur_suffix}"] = round_money(kpis[f"collected_{cur_suffix}"] + min(tuition_payments, net_tuition))
        kpis[f"overdue_{cur_suffix}"] = round_money(kpis[f"overdue_{cur_suffix}"] + overdue_amt)

        row = {
            "student_id": sid,
            "name": meta.get("name") or f"Student {sid}",
            "college": meta.get("college") or "-",
            "level": meta.get("level") or "-",
            "email": meta.get("email") or "",
            "is_sponsored": bool(meta.get("is_sponsored")),
            "sponsor_name": meta.get("sponsor_name") or "",
            "currency": cur,
            "gross_tuition": gross_tuition,
            "discounts": discounts,
            "net_tuition": net_tuition,
            "other_fees": other_fees,
            "tuition_payments": tuition_payments,
            "last_payment_date": agg.get("last_payment_date"),
            "due_to_date": due_to_date,
            "overdue_amount": overdue_amt,
            "grace_amount": grace_amt,
            "prior_arrears": prior_arrears,
            "total_remaining": total_remaining,
            "overall_status": overall_status,
            "pc_held": pc_held,
            "pc_hold_reason": pc_state.hold_reason if pc_state else None,
            "pc_confirmed_at": pc_state.confirmed_at.isoformat() if pc_state and pc_state.confirmed_at else None,
            "powercampus_action": pc_action,
            "override": {
                "installment_seq": override.installment_seq,
                "custom_due_date": override.custom_due_date.isoformat() if override.custom_due_date else None,
                "exempt_late_fee": bool(override.exempt_late_fee),
                "exempt_hold": bool(override.exempt_hold),
                "has_custom_schedule": bool(override.custom_schedule_json),
                "custom_schedule": json.loads(override.custom_schedule_json) if override.custom_schedule_json else None,
                "notes": override.notes,
            } if override else None,
            "installments": inst_results,
        }
        rows.append(row)

        if pc_action in ("apply_hold", "remove_hold", "held"):
            queue.append(row)

    kpis["eligible_fees_count"] = len(fee_candidates)
    rows.sort(key=lambda r: (0 if r["overall_status"] == "overdue" else 1, -r["overdue_amount"], r["student_id"]))
    queue.sort(key=lambda r: (
        0 if r["powercampus_action"] == "remove_hold" else (1 if r["powercampus_action"] == "apply_hold" else 2),
        -r["overdue_amount"],
        r["student_id"],
    ))

    return {
        "plan": _serialize_plan(plan, base_insts),
        "as_of_date": eval_date.isoformat(),
        "kpis": kpis,
        "students": rows,
        "powercampus_queue": queue,
        "fee_candidates": fee_candidates,
    }


def _compute_alarm_summary(db: Session) -> dict[str, Any]:
    active_plans = (
        db.query(PaymentPlan)
        .filter(PaymentPlan.is_active == True)
        .order_by(PaymentPlan.id.desc())
        .all()
    )
    active_plans.sort(key=lambda p: _plan_rank(p.term, p.academic_year), reverse=True)

    apply_sids: set[int] = set()
    remove_sids: set[int] = set()
    held_sids: set[int] = set()
    overdue_sids: set[int] = set()
    per_plan: list[dict[str, Any]] = []

    for plan in active_plans:
        ev = _evaluate_plan(db, plan)
        k = ev["kpis"]
        for r in ev["students"]:
            sid = int(r["student_id"])
            if r["overall_status"] == "overdue":
                overdue_sids.add(sid)
            if r["powercampus_action"] == "apply_hold":
                apply_sids.add(sid)
            elif r["powercampus_action"] == "remove_hold":
                remove_sids.add(sid)
            elif r["powercampus_action"] == "held":
                held_sids.add(sid)
        per_plan.append({
            "plan_id": plan.id,
            "name": plan.name,
            "term": plan.term,
            "academic_year": plan.academic_year,
            "apply_hold_count": k["apply_hold_count"],
            "remove_hold_count": k["remove_hold_count"],
            "held_count": k["held_count"],
            "overdue_count": k["overdue_count"],
        })

    # Never surface a global release alarm for a student who is overdue/held in another active plan
    remove_sids -= (apply_sids | held_sids)

    return {
        "apply_hold_count": len(apply_sids),
        "remove_hold_count": len(remove_sids),
        "held_count": len(held_sids),
        "overdue_count": len(overdue_sids),
        "pending_actions": len(apply_sids) + len(remove_sids),
        "plans": per_plan,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Plan CRUD Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.get("")
def list_payment_plans(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    plans = db.query(PaymentPlan).order_by(PaymentPlan.id.desc()).all()
    plans.sort(key=lambda p: _plan_rank(p.term, p.academic_year), reverse=True)
    plan_ids = [p.id for p in plans]
    inst_by_plan: dict[int, list[PaymentPlanInstallment]] = {}
    if plan_ids:
        for inst in db.query(PaymentPlanInstallment).filter(PaymentPlanInstallment.plan_id.in_(plan_ids)).all():
            inst_by_plan.setdefault(inst.plan_id, []).append(inst)
    return [_serialize_plan(p, inst_by_plan.get(p.id, [])) for p in plans]


@router.get("/alarms/summary")
def get_alarms_summary(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    from models import get_current_workspace
    from read_cache import get_or_compute
    return get_or_compute(get_current_workspace(), "pp_alarms", 120.0, lambda: _compute_alarm_summary(db))


@router.get("/{plan_id}")
def get_payment_plan(plan_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    plan = _get_plan_or_404(db, plan_id)
    insts = (
        db.query(PaymentPlanInstallment)
        .filter(PaymentPlanInstallment.plan_id == plan.id)
        .order_by(PaymentPlanInstallment.seq.asc())
        .all()
    )
    return _serialize_plan(plan, insts)


@router.post("")
def create_payment_plan(
    payload: PaymentPlanPayload,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    term, ay_label, ordered = _validate_plan_payload(payload)
    existing = (
        db.query(PaymentPlan)
        .filter(PaymentPlan.term == term, PaymentPlan.academic_year == ay_label)
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail=f"A payment plan already exists for {term} {ay_label}.")

    plan = PaymentPlan(
        name=payload.name.strip(),
        term=term,
        academic_year=ay_label,
        is_active=payload.is_active,
        tolerance_egp=round_money(payload.tolerance_egp),
        tolerance_usd=round_money(payload.tolerance_usd),
        late_fee_enabled=payload.late_fee_enabled,
        late_fee_type=payload.late_fee_type,
        late_fee_amount_egp=round_money(payload.late_fee_amount_egp),
        late_fee_amount_usd=round_money(payload.late_fee_amount_usd),
        late_fee_percent=float(payload.late_fee_percent),
        hold_enabled=payload.hold_enabled,
        hold_fee_enabled=payload.hold_fee_enabled,
        hold_fee_amount_egp=round_money(payload.hold_fee_amount_egp),
        hold_fee_amount_usd=round_money(payload.hold_fee_amount_usd),
        exclude_sponsored=payload.exclude_sponsored,
        include_prior_arrears=payload.include_prior_arrears,
        notes=payload.notes,
        created_by=current_user.username,
        updated_by=current_user.username,
    )
    db.add(plan)
    db.flush()

    inst_objs = []
    for idx, item in enumerate(ordered, start=1):
        inst = PaymentPlanInstallment(
            plan_id=plan.id,
            seq=idx,
            label=item.label.strip(),
            percentage=float(item.percentage),
            due_date=item.due_date,
            grace_days=int(item.grace_days),
        )
        db.add(inst)
        inst_objs.append(inst)

    write_audit(db, current_user.username, "CREATE_PAYMENT_PLAN", f"plan_id={plan.id}", f"{term} {ay_label} ({len(inst_objs)} installments)")
    db.commit()
    db.refresh(plan)
    return _serialize_plan(plan, inst_objs)


@router.put("/{plan_id}")
def update_payment_plan(
    plan_id: int,
    payload: PaymentPlanPayload,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    term, ay_label, ordered = _validate_plan_payload(payload)
    clash = (
        db.query(PaymentPlan)
        .filter(PaymentPlan.term == term, PaymentPlan.academic_year == ay_label, PaymentPlan.id != plan.id)
        .first()
    )
    if clash:
        raise HTTPException(status_code=409, detail=f"Another payment plan already exists for {term} {ay_label}.")

    plan.name = payload.name.strip()
    plan.term = term
    plan.academic_year = ay_label
    plan.is_active = payload.is_active
    plan.tolerance_egp = round_money(payload.tolerance_egp)
    plan.tolerance_usd = round_money(payload.tolerance_usd)
    plan.late_fee_enabled = payload.late_fee_enabled
    plan.late_fee_type = payload.late_fee_type
    plan.late_fee_amount_egp = round_money(payload.late_fee_amount_egp)
    plan.late_fee_amount_usd = round_money(payload.late_fee_amount_usd)
    plan.late_fee_percent = float(payload.late_fee_percent)
    plan.hold_enabled = payload.hold_enabled
    plan.hold_fee_enabled = payload.hold_fee_enabled
    plan.hold_fee_amount_egp = round_money(payload.hold_fee_amount_egp)
    plan.hold_fee_amount_usd = round_money(payload.hold_fee_amount_usd)
    plan.exclude_sponsored = payload.exclude_sponsored
    plan.include_prior_arrears = payload.include_prior_arrears
    plan.notes = payload.notes
    plan.updated_by = current_user.username

    db.query(PaymentPlanInstallment).filter(PaymentPlanInstallment.plan_id == plan.id).delete()
    inst_objs = []
    for idx, item in enumerate(ordered, start=1):
        inst = PaymentPlanInstallment(
            plan_id=plan.id,
            seq=idx,
            label=item.label.strip(),
            percentage=float(item.percentage),
            due_date=item.due_date,
            grace_days=int(item.grace_days),
        )
        db.add(inst)
        inst_objs.append(inst)

    write_audit(db, current_user.username, "UPDATE_PAYMENT_PLAN", f"plan_id={plan.id}", f"{term} {ay_label}")
    db.commit()
    db.refresh(plan)
    return _serialize_plan(plan, inst_objs)


@router.delete("/{plan_id}")
def delete_payment_plan(
    plan_id: int,
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    label = f"{plan.term} {plan.academic_year}"
    db.query(PaymentPlanInstallment).filter(PaymentPlanInstallment.plan_id == plan.id).delete()
    db.query(StudentPaymentOverride).filter(StudentPaymentOverride.plan_id == plan.id).delete()
    db.query(PaymentPlanFeeLog).filter(PaymentPlanFeeLog.plan_id == plan.id).delete()
    db.delete(plan)
    write_audit(db, current_user.username, "DELETE_PAYMENT_PLAN", f"plan_id={plan_id}", label)
    db.commit()
    return {"status": "deleted", "plan_id": plan_id}


# ─────────────────────────────────────────────────────────────────────────────
# Tracker & Export
# ─────────────────────────────────────────────────────────────────────────────

def _filter_evaluated_rows(
    students: list[dict[str, Any]],
    search: Optional[str],
    status: Optional[str],
    hold_action: Optional[str],
    college: Optional[str],
    level: Optional[str],
    currency: Optional[str],
) -> list[dict[str, Any]]:
    out = students
    if search and search.strip():
        q = search.strip().lower()
        out = [
            r for r in out
            if q in str(r["student_id"]).lower()
            or q in str(r["name"] or "").lower()
            or q in str(r["college"] or "").lower()
        ]
    if status and status != "ALL":
        out = [r for r in out if r["overall_status"] == status]
    if hold_action and hold_action != "ALL":
        out = [r for r in out if r["powercampus_action"] == hold_action]
    if college and college != "ALL":
        out = [r for r in out if r["college"] == college]
    if level and level != "ALL":
        out = [r for r in out if r["level"] == level]
    if currency and currency != "ALL":
        out = [r for r in out if r["currency"] == currency]
    return out


@router.get("/{plan_id}/tracker")
def get_plan_tracker(
    plan_id: int,
    search: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    hold_action: Optional[str] = Query(default=None),
    college: Optional[str] = Query(default=None),
    level: Optional[str] = Query(default=None),
    currency: Optional[str] = Query(default=None),
    as_of_date: Optional[date] = Query(default=None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    ev = _evaluate_plan(db, plan, as_of=as_of_date)
    filtered = _filter_evaluated_rows(ev["students"], search, status, hold_action, college, level, currency)
    return {
        "plan": ev["plan"],
        "as_of_date": ev["as_of_date"],
        "kpis": ev["kpis"],
        "students": filtered,
        "powercampus_queue": ev["powercampus_queue"],
        "total_matched": len(filtered),
    }


@router.get("/{plan_id}/export")
def export_plan_excel(
    plan_id: int,
    search: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    hold_action: Optional[str] = Query(default=None),
    college: Optional[str] = Query(default=None),
    level: Optional[str] = Query(default=None),
    currency: Optional[str] = Query(default=None),
    as_of_date: Optional[date] = Query(default=None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    ev = _evaluate_plan(db, plan, as_of=as_of_date)
    filtered = _filter_evaluated_rows(ev["students"], search, status, hold_action, college, level, currency)

    tracker_rows = []
    inst_detail_rows = []
    pc_rows = []
    for r in filtered:
        row_obj: dict[str, Any] = {
            "Student ID": r["student_id"],
            "Name": r["name"],
            "College": r["college"],
            "Level": r["level"],
            "Sponsored": "Yes" if r["is_sponsored"] else "No",
            "Currency": r["currency"],
            "Gross Tuition": r["gross_tuition"],
            "Scholarships": r["discounts"],
            "Net Tuition": r["net_tuition"],
            "Other Fees": r["other_fees"],
            "Tuition Paid": r["tuition_payments"],
            "Last Payment Date": r["last_payment_date"] or "",
            "Due To Date": r["due_to_date"],
            "Overdue Amount": r["overdue_amount"],
            "Grace Amount": r["grace_amount"],
            "Prior Arrears": r["prior_arrears"],
            "Total Remaining": r["total_remaining"],
            "Status": r["overall_status"].upper(),
            "PowerCampus Action": r["powercampus_action"].replace("_", " ").upper(),
            "PowerCampus Held": "Yes" if r["pc_held"] else "No",
        }
        for ir in r["installments"]:
            row_obj[f"{ir['label']} Due"] = ir["target"]
            row_obj[f"{ir['label']} Paid"] = ir["paid"]
            row_obj[f"{ir['label']} Status"] = ir["status"].upper()
            inst_detail_rows.append({
                "Student ID": r["student_id"],
                "Name": r["name"],
                "Currency": r["currency"],
                "Installment #": ir["seq"],
                "Installment": ir["label"],
                "Split %": ir["percentage"],
                "Due Date": ir["due_date"],
                "Effective Deadline": ir["effective_deadline"],
                "Required": ir["target"],
                "Paid": ir["paid"],
                "Remaining": ir["remaining"],
                "Status": ir["status"].upper(),
            })
        tracker_rows.append(row_obj)

        if r["powercampus_action"] in ("apply_hold", "remove_hold"):
            pc_rows.append({
                "Action Required": "APPLY FINANCIAL HOLD" if r["powercampus_action"] == "apply_hold" else "REMOVE FINANCIAL HOLD",
                "Student ID": r["student_id"],
                "Name": r["name"],
                "College": r["college"],
                "Currency": r["currency"],
                "Overdue Amount": r["overdue_amount"],
                "Prior Arrears": r["prior_arrears"],
                "Last Payment Date": r["last_payment_date"] or "",
            })

    summary_df = sanitize_dataframe_for_excel(pd.DataFrame([
        {"Metric": k.replace("_", " ").title(), "Value": v} for k, v in ev["kpis"].items()
    ]))
    tracker_df = sanitize_dataframe_for_excel(pd.DataFrame(tracker_rows or [{"Info": "No students matched filter"}]))
    inst_df = sanitize_dataframe_for_excel(pd.DataFrame(inst_detail_rows or [{"Info": "No installment rows"}]))
    pc_df = sanitize_dataframe_for_excel(pd.DataFrame(pc_rows or [{"Info": "No pending PowerCampus hold/release alarms"}]))

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        summary_df.to_excel(xw, sheet_name="Summary", index=False)
        tracker_df.to_excel(xw, sheet_name="Student Tracker", index=False)
        inst_df.to_excel(xw, sheet_name="Installments", index=False)
        pc_df.to_excel(xw, sheet_name="PowerCampus Queue", index=False)

    fname = safe_filename(f"PaymentPlan_{plan.term}_{plan.academic_year.replace('/', '-')}.xlsx", "PaymentPlan.xlsx")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ─────────────────────────────────────────────────────────────────────────────
# Per-Student Overrides / Extensions
# ─────────────────────────────────────────────────────────────────────────────

@router.put("/{plan_id}/overrides/{student_id}")
def upsert_student_override(
    plan_id: int,
    student_id: int,
    payload: StudentOverrideIn,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    custom_json = None
    if payload.custom_schedule:
        ordered = _validate_installments(payload.custom_schedule)
        custom_json = json.dumps([
            {
                "seq": idx,
                "label": i.label.strip(),
                "percentage": float(i.percentage),
                "due_date": i.due_date.isoformat(),
                "grace_days": int(i.grace_days),
            }
            for idx, i in enumerate(ordered, start=1)
        ])

    ov = (
        db.query(StudentPaymentOverride)
        .filter(
            StudentPaymentOverride.plan_id == plan.id,
            StudentPaymentOverride.student_id == student_id,
        )
        .first()
    )
    if ov:
        ov.installment_seq = payload.installment_seq
        ov.custom_due_date = payload.custom_due_date
        ov.exempt_late_fee = payload.exempt_late_fee
        ov.exempt_hold = payload.exempt_hold
        ov.custom_schedule_json = custom_json
        ov.notes = payload.notes
        ov.updated_by = current_user.username
    else:
        ov = StudentPaymentOverride(
            plan_id=plan.id,
            student_id=student_id,
            installment_seq=payload.installment_seq,
            custom_due_date=payload.custom_due_date,
            exempt_late_fee=payload.exempt_late_fee,
            exempt_hold=payload.exempt_hold,
            custom_schedule_json=custom_json,
            notes=payload.notes,
            created_by=current_user.username,
            updated_by=current_user.username,
        )
        db.add(ov)

    write_audit(db, current_user.username, "UPSERT_PP_OVERRIDE", f"plan={plan.id},sid={student_id}", payload.notes or "updated")
    db.commit()
    return {"status": "saved", "plan_id": plan.id, "student_id": student_id}


@router.delete("/{plan_id}/overrides/{student_id}")
def delete_student_override(
    plan_id: int,
    student_id: int,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    _get_plan_or_404(db, plan_id)
    deleted = (
        db.query(StudentPaymentOverride)
        .filter(
            StudentPaymentOverride.plan_id == plan_id,
            StudentPaymentOverride.student_id == student_id,
        )
        .delete()
    )
    if deleted:
        write_audit(db, current_user.username, "DELETE_PP_OVERRIDE", f"plan={plan_id},sid={student_id}", "removed override")
    db.commit()
    return {"status": "deleted", "deleted": deleted}


# ─────────────────────────────────────────────────────────────────────────────
# PowerCampus Hold & Release Confirmation Queue
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/{plan_id}/powercampus/confirm")
def confirm_powercampus_actions(
    plan_id: int,
    payload: PowerCampusConfirmIn,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    if payload.action not in ("apply_hold", "remove_hold"):
        raise HTTPException(status_code=400, detail="action must be 'apply_hold' or 'remove_hold'.")
    plan = _get_plan_or_404(db, plan_id)
    tx_year = academic_year_label_to_tx_year(plan.academic_year, plan.term)
    sids = sorted({int(s) for s in payload.student_ids})
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    is_apply = payload.action == "apply_hold"

    existing_states = {
        int(hs.student_id): hs
        for hs in db.query(PowerCampusHoldState).filter(PowerCampusHoldState.student_id.in_(sids)).all()
    }
    for sid in sids:
        hs = existing_states.get(sid)
        reason = payload.note or (
            f"PowerCampus Hold confirmed for {plan.term} {plan.academic_year}"
            if is_apply
            else f"PowerCampus Hold released after payment ({plan.term} {plan.academic_year})"
        )
        if not hs:
            hs = PowerCampusHoldState(student_id=sid)
            db.add(hs)
        hs.is_held = is_apply
        hs.last_plan_id = plan.id
        if is_apply:
            hs.hold_reason = reason
            hs.confirmed_by = current_user.username
            hs.confirmed_at = now
        else:
            hs.hold_reason = None
            hs.released_by = current_user.username
            hs.released_at = now

        db.add(FinancialStatusHistory(
            student_id=sid,
            status="Financial Hold" if is_apply else "Cleared",
            comment=reason,
            term=plan.term,
            academic_year=tx_year,
            created_by=current_user.username,
        ))

    write_audit(
        db,
        current_user.username,
        f"PC_{payload.action.upper()}",
        f"plan={plan.id}",
        f"{len(sids)} student(s)",
    )
    db.commit()
    return {"status": "confirmed", "action": payload.action, "count": len(sids)}


@router.get("/{plan_id}/powercampus/export")
def export_powercampus_queue(
    plan_id: int,
    action: Optional[str] = Query(default=None),  # apply_hold | remove_hold | held
    as_of_date: Optional[date] = Query(default=None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    ev = _evaluate_plan(db, plan, as_of=as_of_date)
    queue = ev["powercampus_queue"]
    if action and action != "ALL":
        queue = [r for r in queue if r["powercampus_action"] == action]

    export_rows = [
        {
            "Required Action": r["powercampus_action"].replace("_", " ").upper(),
            "Student ID": r["student_id"],
            "Name": r["name"],
            "College": r["college"],
            "Level": r["level"],
            "Currency": r["currency"],
            "Overdue Amount": r["overdue_amount"],
            "Prior Arrears": r["prior_arrears"],
            "Tuition Paid": r["tuition_payments"],
            "Last Payment Date": r["last_payment_date"] or "",
            "Hold Reason": r["pc_hold_reason"] or "",
        }
        for r in queue
    ]
    df = sanitize_dataframe_for_excel(pd.DataFrame(export_rows or [{"Info": "Queue is empty"}]))
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df.to_excel(xw, sheet_name="PowerCampus Queue", index=False)

    fname = safe_filename(f"PowerCampus_Queue_{plan.term}_{plan.academic_year.replace('/', '-')}.xlsx", "PowerCampus_Queue.xlsx")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ─────────────────────────────────────────────────────────────────────────────
# Late Fee & Hold Fee Preview & Batch Application
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/{plan_id}/fees/preview")
def preview_eligible_fees(
    plan_id: int,
    payload: ApplyFeesIn,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    ev = _evaluate_plan(db, plan, as_of=payload.as_of_date)
    items = _filter_fee_candidates(ev["fee_candidates"], payload)
    totals_by_cur: dict[str, float] = {}
    for item in items:
        totals_by_cur[item["currency"]] = round_money(totals_by_cur.get(item["currency"], 0.0) + item["amount"])
    return {
        "plan_id": plan.id,
        "count": len(items),
        "totals_by_currency": totals_by_cur,
        "items": items,
    }


def _filter_fee_candidates(candidates: list[dict[str, Any]], payload: ApplyFeesIn) -> list[dict[str, Any]]:
    allowed_sids = set(payload.student_ids) if payload.student_ids is not None else None
    out = []
    for c in candidates:
        if allowed_sids is not None and c["student_id"] not in allowed_sids:
            continue
        if c["fee_kind"] == "late_fee" and not payload.include_late_fees:
            continue
        if c["fee_kind"] == "hold_fee" and not payload.include_hold_fees:
            continue
        out.append(c)
    return out


@router.post("/{plan_id}/fees/apply")
def apply_eligible_fees(
    plan_id: int,
    payload: ApplyFeesIn,
    current_user=Depends(require_accountant),
    db: Session = Depends(get_db),
):
    plan = _get_plan_or_404(db, plan_id)
    try:
        tx_year = academic_year_label_to_tx_year(plan.academic_year, plan.term)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid academic year on plan.") from exc

    post_date = payload.entry_date or date.today()
    fawry_bridge.assert_periods_unlocked([post_date])

    ev = _evaluate_plan(db, plan, as_of=payload.as_of_date)
    items = _filter_fee_candidates(ev["fee_candidates"], payload)
    if not items:
        return {"status": "nothing_to_apply", "batch_id": None, "count": 0}

    batch_id = new_batch_id("PP-FEE")
    start_ref = next_ref_block(db, len(items))
    tx_objs: list[Transaction] = []

    for idx, item in enumerate(items):
        kind_label = "Late Fee" if item["fee_kind"] == "late_fee" else "Financial Hold Fee"
        tx_objs.append(Transaction(
            reference_no=f"FEE-{start_ref + idx:06d}",
            batch_id=batch_id,
            student_id=int(item["student_id"]),
            transaction_type="Other Fees",
            description=f"{kind_label}: {item['installment_label']} ({plan.term} {plan.academic_year})",
            internal_note=f"Auto-applied by {plan.name} [{batch_id}]",
            hours_change=0.0,
            debit=round_money(item["amount"]),
            credit=0.0,
            currency=item["currency"],
            entry_date=post_date,
            term=plan.term,
            academic_year=tx_year,
        ))

    bulk_insert_transactions(db, tx_objs)
    note_transaction_years(db, {tx_year})
    db.flush()

    ref_to_tx_id = {
        t.reference_no: t.id
        for t in db.query(Transaction.id, Transaction.reference_no).filter(Transaction.batch_id == batch_id).all()
    }

    for tx, item in zip(tx_objs, items):
        db.add(PaymentPlanFeeLog(
            plan_id=plan.id,
            student_id=int(item["student_id"]),
            installment_seq=int(item["installment_seq"]),
            fee_kind=item["fee_kind"],
            amount=round_money(item["amount"]),
            currency=item["currency"],
            batch_id=batch_id,
            transaction_id=ref_to_tx_id.get(tx.reference_no),
            applied_by=current_user.username,
        ))

    write_audit(db, current_user.username, "APPLY_PAYMENT_PLAN_FEES", f"plan={plan.id},batch={batch_id}", f"{len(items)} fees posted")
    db.commit()
    return {"status": "applied", "batch_id": batch_id, "count": len(items)}


def get_student_next_installment(
    db: Session,
    student_id: int,
    currency: str = "EGP",
    as_of: Optional[date] = None,
) -> Optional[dict[str, Any]]:
    """Lightweight single-student installment summary from the active PaymentPlan."""
    eval_date = as_of or date.today()
    active_plans = db.query(PaymentPlan).filter(PaymentPlan.is_active.is_(True)).all()
    if not active_plans:
        return None

    active_plans.sort(key=lambda p: (_plan_rank(p.term, p.academic_year), int(p.id or 0)), reverse=True)
    cur = str(currency or "EGP").strip().upper() or "EGP"

    for plan in active_plans:
        try:
            tx_year = academic_year_label_to_tx_year(plan.academic_year, plan.term)
        except ValueError:
            continue
        if tx_year is None:
            continue

        sql = text(f"""
            SELECT
                UPPER(COALESCE(NULLIF(TRIM(t.currency), ''), 'EGP')) AS cur,
                COALESCE(SUM(CASE WHEN t.transaction_type IN ({_TUITION_SQL_SET}) THEN t.debit - t.credit ELSE 0 END), 0.0) AS gross_tuition,
                COALESCE(SUM(CASE WHEN t.transaction_type IN ({_DISCOUNT_SQL_SET}) THEN t.credit - t.debit ELSE 0 END), 0.0) AS discounts,
                COALESCE(SUM(CASE WHEN t.transaction_type IN ({_OTHER_FEE_SQL_SET}) AND (t.batch_id IS NULL OR t.batch_id NOT LIKE 'PP-FEE-%') THEN t.debit - t.credit ELSE 0 END), 0.0) AS other_fees,
                COALESCE(SUM(CASE WHEN t.transaction_type IN ({_PAYMENT_SQL_SET}) THEN t.credit - t.debit ELSE 0 END), 0.0) AS ledger_payments
            FROM transactions t
            WHERE t.student_id = :sid AND t.term = :term AND t.academic_year = :tx_year
            GROUP BY UPPER(COALESCE(NULLIF(TRIM(t.currency), ''), 'EGP'))
        """)
        agg_rows = with_db_retry(
            lambda q=sql, ty=tx_year, p=plan: db.execute(q, {"sid": student_id, "term": p.term, "tx_year": ty}).mappings().all()
        )
        by_cur = {str(r["cur"] or "EGP").upper(): dict(r) for r in agg_rows}

        linked = _resolve_linked_payments_safe(db, terms=[plan.term], years=[tx_year])
        linked_for_sid = [lp for lp in linked if int(lp.student_id) == int(student_id)]
        linked_by_cur: dict[str, float] = {}
        for lp in linked_for_sid:
            lp_cur = str(lp.currency or "EGP").upper()
            linked_by_cur[lp_cur] = linked_by_cur.get(lp_cur, 0.0) + (float(lp.credit or 0.0) - float(lp.debit or 0.0))

        eff_cur = cur
        if eff_cur not in by_cur and eff_cur not in linked_by_cur:
            if by_cur:
                eff_cur = next(iter(by_cur))
            elif linked_by_cur:
                eff_cur = next(iter(linked_by_cur))

        agg = by_cur.get(eff_cur, {})
        gross_tuition = round_money(agg.get("gross_tuition", 0.0))
        discounts = round_money(agg.get("discounts", 0.0))
        net_tuition = round_money(max(0.0, gross_tuition - discounts))
        if net_tuition <= 0.01:
            continue

        other_fees = round_money(agg.get("other_fees", 0.0))
        total_payments = round_money(agg.get("ledger_payments", 0.0) + linked_by_cur.get(eff_cur, 0.0))
        tuition_payments = round_money(max(0.0, total_payments - max(0.0, other_fees)))

        base_insts = (
            db.query(PaymentPlanInstallment)
            .filter(PaymentPlanInstallment.plan_id == plan.id)
            .order_by(PaymentPlanInstallment.seq.asc())
            .all()
        )
        override = (
            db.query(StudentPaymentOverride)
            .filter(StudentPaymentOverride.plan_id == plan.id, StudentPaymentOverride.student_id == student_id)
            .first()
        )
        schedule = _parse_override_schedule(base_insts, override)
        if not schedule:
            continue

        tol = float(plan.tolerance_usd if eff_cur == "USD" else plan.tolerance_egp)
        alloc_pool = 0.0
        pay_pool = tuition_payments
        total_overdue = 0.0
        first_unpaid: Optional[dict[str, Any]] = None
        last_inst: Optional[dict[str, Any]] = None

        for idx, item in enumerate(schedule):
            if idx == len(schedule) - 1:
                target = round_money(max(0.0, net_tuition - alloc_pool))
            else:
                target = round_money(net_tuition * (float(item["percentage"]) / 100.0))
                alloc_pool = round_money(alloc_pool + target)
            paid_amt = round_money(min(pay_pool, target))
            pay_pool = round_money(max(0.0, pay_pool - paid_amt))
            remaining_amt = round_money(max(0.0, target - paid_amt))
            eff_deadline = item["due_date"] + timedelta(days=int(item["grace_days"]))

            if target <= 0.01 or remaining_amt <= tol:
                inst_status = "paid"
            elif eval_date <= item["due_date"]:
                inst_status = "partial" if paid_amt > 0.01 else "upcoming"
            elif eval_date <= eff_deadline:
                inst_status = "grace"
            else:
                inst_status = "overdue"
                total_overdue = round_money(total_overdue + remaining_amt)

            inst_payload = {
                "seq": int(item["seq"]),
                "label": item["label"],
                "due_date": item["due_date"].isoformat(),
                "effective_deadline": eff_deadline.isoformat(),
                "target": target,
                "paid": paid_amt,
                "remaining": remaining_amt,
                "status": inst_status,
            }
            last_inst = inst_payload
            if inst_status != "paid" and first_unpaid is None:
                first_unpaid = inst_payload

        chosen = first_unpaid or last_inst
        if not chosen:
            return None

        return {
            "plan_id": plan.id,
            "plan_name": plan.name,
            "term": plan.term,
            "academic_year": plan.academic_year,
            "currency": eff_cur,
            "status": chosen["status"],
            "installment_label": chosen["label"],
            "due_date": chosen["due_date"],
            "effective_deadline": chosen["effective_deadline"],
            "target": chosen["target"],
            "paid": chosen["paid"],
            "remaining": chosen["remaining"],
            "total_overdue": total_overdue,
            "net_tuition": net_tuition,
            "tuition_paid": tuition_payments,
        }

    return None
