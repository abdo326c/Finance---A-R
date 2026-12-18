"""Sponsor (corporate / organization) accounts.

A sponsor has its own receivable ledger (sponsor_transactions):
  * Sponsor Charge   (debit)  - a student's tuition (or a share of it) billed to the sponsor
  * Sponsor Payment  (credit) - money received from the sponsor
  * Sponsor Adjustment (+/-)  - corrections, write-offs

Students are linked through Student.sponsor_name == Sponsor.name. The usual
flow is: the student gets a "Sponsor Share" scholarship credit (so the student
no longer owes that part) and the same amount is billed to the sponsor with
"Bill sponsor shares". Each student credit can be billed only once (source_ref).
"""
from __future__ import annotations

import io
from datetime import date
from typing import Optional

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

import fawry_bridge
from workspace_guard import assert_students_in_workspace
from api.auth import get_current_user, require_accountant, require_admin
from helpers import normalize_currency
from models import (
    ScholarshipType,
    Sponsor,
    SponsorTransaction,
    Student,
    Transaction,
    get_db,
    next_ref_block,
    round_money,
    write_audit,
)
from security import safe_filename, sanitize_dataframe_for_excel

router = APIRouter()

SPONSOR_TYPES = ("Corporate", "Organization", "Government", "Individual", "Other")
CHARGE = "Sponsor Charge"
PAYMENT = "Sponsor Payment"
ADJUSTMENT = "Sponsor Adjustment"
REF_PREFIX = {CHARGE: "SPC", PAYMENT: "SPP", ADJUSTMENT: "SPA"}
# Student-ledger credits that represent the sponsor's part of tuition.
SHARE_TX_TYPES = ("Discount", "Bulk Scholarships", "Scholarship", "Scholarship Adjustment")


# ── helpers ──────────────────────────────────────────────────────────────────

def _get_sponsor(db: Session, sponsor_id: int) -> Sponsor:
    sp = db.get(Sponsor, sponsor_id)
    if sp is None:
        raise HTTPException(status_code=404, detail="Sponsor not found.")
    return sp


def _currency(raw: Optional[str]) -> str:
    try:
        return normalize_currency(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _new_refs(db: Session, tx_type: str, count: int) -> list[str]:
    start = next_ref_block(db, count)
    return [f"{REF_PREFIX[tx_type]}-{start + i:06d}" for i in range(count)]


def _balances(db: Session, sponsor_ids: Optional[list[int]] = None) -> dict[int, dict[str, dict[str, float]]]:
    q = db.query(
        SponsorTransaction.sponsor_id,
        SponsorTransaction.currency,
        func.coalesce(func.sum(SponsorTransaction.debit), 0.0),
        func.coalesce(func.sum(SponsorTransaction.credit), 0.0),
    )
    if sponsor_ids is not None:
        q = q.filter(SponsorTransaction.sponsor_id.in_(sponsor_ids))
    out: dict[int, dict[str, dict[str, float]]] = {}
    for sid, cur, dr, cr in q.group_by(SponsorTransaction.sponsor_id, SponsorTransaction.currency).all():
        out.setdefault(sid, {})[cur or "EGP"] = {
            "total_debit": round_money(dr),
            "total_credit": round_money(cr),
            "balance": round_money(float(dr or 0) - float(cr or 0)),
        }
    return out


def _chunked_students(db: Session, sids: set[int] | list[int]) -> list[Student]:
    ordered = sorted({int(s) for s in sids if s is not None})
    out: list[Student] = []
    for i in range(0, len(ordered), 500):
        out.extend(db.query(Student).filter(Student.id.in_(ordered[i:i + 500])).all())
    return out


def _linked_student_ids(db: Session, sp: Sponsor) -> set[int]:
    linked = {
        r[0] for r in db.query(Student.id)
        .filter(func.lower(func.trim(Student.sponsor_name)) == sp.name.strip().lower())
        .all()
    }
    billed = {
        r[0] for r in db.query(SponsorTransaction.student_id)
        .filter(SponsorTransaction.sponsor_id == sp.id, SponsorTransaction.student_id.isnot(None))
        .distinct().all()
    }
    return linked | billed


def _sponsor_dict(sp: Sponsor, balances: dict, student_count: int) -> dict:
    return {
        "id": sp.id,
        "name": sp.name,
        "sponsor_type": sp.sponsor_type,
        "contact_name": sp.contact_name,
        "email": sp.email,
        "phone": sp.phone,
        "tax_id": sp.tax_id,
        "notes": sp.notes,
        "is_active": bool(sp.is_active),
        "student_count": student_count,
        "balances": balances,
    }


def _entry_dict(t: SponsorTransaction, names: dict[int, str]) -> dict:
    return {
        "reference_no": t.reference_no,
        "transaction_type": t.transaction_type,
        "student_id": t.student_id,
        "student_name": names.get(t.student_id) if t.student_id else None,
        "description": t.description,
        "debit": round_money(t.debit),
        "credit": round_money(t.credit),
        "currency": t.currency,
        "entry_date": t.entry_date.isoformat() if t.entry_date else None,
        "term": t.term,
        "academic_year": t.academic_year,
        "source_ref": t.source_ref,
        "external_ref": t.external_ref,
        "batch_id": t.batch_id,
        "created_by": t.created_by,
    }


def _unbilled_shares(db: Session, sp: Sponsor, term: Optional[str], year: Optional[int]) -> list[dict]:
    """Sponsor-share credits on linked students' ledgers not yet billed to any sponsor."""
    sids = [
        r[0] for r in db.query(Student.id)
        .filter(func.lower(func.trim(Student.sponsor_name)) == sp.name.strip().lower())
        .all()
    ]
    if not sids:
        return []
    share_type_ids = [
        r[0] for r in db.query(ScholarshipType.id).filter(func.lower(ScholarshipType.name).like("%sponsor%")).all()
    ]
    conds = [func.lower(Transaction.description).like("sponsor share%")]
    if share_type_ids:
        conds.append(Transaction.scholarship_type_id.in_(share_type_ids))
    sid_filter = (
        Transaction.student_id.in_(sids)
        if len(sids) <= 500
        else or_(*[Transaction.student_id.in_(sids[i:i + 500]) for i in range(0, len(sids), 500)])
    )
    q = (
        db.query(Transaction, Student.name)
        .join(Student, Student.id == Transaction.student_id)
        .filter(
            sid_filter,
            Transaction.transaction_type.in_(SHARE_TX_TYPES),
            Transaction.credit > 0,
            or_(*conds),
        )
    )
    if term:
        q = q.filter(Transaction.term == term)
    if year:
        q = q.filter(Transaction.academic_year == int(year))
    rows = q.order_by(Transaction.academic_year, Transaction.term, Transaction.student_id).all()
    fawry_dir = fawry_bridge.get_students_by_ids({t.student_id for t, _ in rows}) if rows else {}
    refs = [t.reference_no for t, _ in rows]
    billed = set()
    for i in range(0, len(refs), 500):
        billed.update(
            r[0] for r in db.query(SponsorTransaction.source_ref)
            .filter(SponsorTransaction.source_ref.in_(refs[i:i + 500])).all()
        )
    return [
        {
            "source_ref": t.reference_no,
            "student_id": t.student_id,
            "student_name": (
                fawry_dir[t.student_id].full_name
                if t.student_id in fawry_dir and fawry_dir[t.student_id].full_name
                else name
            ),
            "description": t.description,
            "amount": round_money(float(t.credit or 0) - float(t.debit or 0)),
            "currency": t.currency or "EGP",
            "entry_date": t.entry_date.isoformat() if t.entry_date else None,
            "term": t.term,
            "academic_year": t.academic_year,
        }
        for t, name in rows
        if t.reference_no not in billed
    ]


# ── request bodies ───────────────────────────────────────────────────────────

class SponsorBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    sponsor_type: str = "Corporate"
    contact_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    tax_id: Optional[str] = None
    notes: Optional[str] = None
    is_active: bool = True


class ChargeBody(BaseModel):
    student_id: int
    amount: float = Field(..., gt=0)
    currency: str = "EGP"
    term: str
    academic_year: int
    entry_date: date
    description: Optional[str] = None


class PaymentBody(BaseModel):
    amount: float = Field(..., gt=0)
    currency: str = "EGP"
    entry_date: date
    external_ref: Optional[str] = None
    description: Optional[str] = None
    student_id: Optional[int] = None
    term: Optional[str] = None
    academic_year: Optional[int] = None


class AdjustmentBody(BaseModel):
    amount: float = Field(..., description="Positive increases what the sponsor owes; negative reduces it.")
    currency: str = "EGP"
    entry_date: date
    description: str = Field(..., min_length=1)
    student_id: Optional[int] = None
    term: Optional[str] = None
    academic_year: Optional[int] = None


class BillSharesBody(BaseModel):
    term: Optional[str] = None
    academic_year: Optional[int] = None
    entry_date: Optional[date] = None
    # Bill only these student-ledger refs; empty = every unbilled share for the filter.
    source_refs: list[str] = Field(default_factory=list)


# ── sponsors ─────────────────────────────────────────────────────────────────

@router.get("/types")
def list_sponsor_types(current_user=Depends(get_current_user)):
    return list(SPONSOR_TYPES)


@router.get("")
def list_sponsors(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    sponsors = db.query(Sponsor).order_by(Sponsor.name).all()
    bals = _balances(db)
    counts = dict(
        db.query(func.lower(func.trim(Student.sponsor_name)), func.count(Student.id))
        .filter(Student.sponsor_name.isnot(None))
        .group_by(func.lower(func.trim(Student.sponsor_name)))
        .all()
    )
    return [_sponsor_dict(sp, bals.get(sp.id, {}), int(counts.get(sp.name.strip().lower(), 0))) for sp in sponsors]


@router.post("")
def create_sponsor(body: SponsorBody, current_user=Depends(require_accountant), db: Session = Depends(get_db)):
    name = body.name.strip()
    if db.query(Sponsor).filter(func.lower(Sponsor.name) == name.lower()).first():
        raise HTTPException(status_code=409, detail=f"A sponsor named '{name}' already exists.")
    if body.sponsor_type not in SPONSOR_TYPES:
        raise HTTPException(status_code=400, detail=f"Sponsor type must be one of: {', '.join(SPONSOR_TYPES)}.")
    sp = Sponsor(
        name=name, sponsor_type=body.sponsor_type, contact_name=body.contact_name, email=body.email,
        phone=body.phone, tax_id=body.tax_id, notes=body.notes, is_active=body.is_active,
        created_by=current_user.username,
    )
    db.add(sp)
    write_audit(db, current_user.username, "CREATE_SPONSOR", name, body.sponsor_type)
    db.commit()
    db.refresh(sp)
    return _sponsor_dict(sp, {}, 0)


@router.put("/{sponsor_id}")
def update_sponsor(sponsor_id: int, body: SponsorBody, current_user=Depends(require_accountant),
                   db: Session = Depends(get_db)):
    sp = _get_sponsor(db, sponsor_id)
    new_name = body.name.strip()
    if body.sponsor_type not in SPONSOR_TYPES:
        raise HTTPException(status_code=400, detail=f"Sponsor type must be one of: {', '.join(SPONSOR_TYPES)}.")
    if new_name.lower() != sp.name.lower():
        if db.query(Sponsor).filter(func.lower(Sponsor.name) == new_name.lower(), Sponsor.id != sp.id).first():
            raise HTTPException(status_code=409, detail=f"A sponsor named '{new_name}' already exists.")
    if new_name != sp.name:
        # Keep students pointing at the renamed sponsor.
        db.query(Student).filter(func.lower(func.trim(Student.sponsor_name)) == sp.name.strip().lower()).update(
            {Student.sponsor_name: new_name}, synchronize_session=False
        )
    old_name = sp.name
    for field in ("sponsor_type", "contact_name", "email", "phone", "tax_id", "notes", "is_active"):
        setattr(sp, field, getattr(body, field))
    sp.name = new_name
    write_audit(db, current_user.username, "UPDATE_SPONSOR", new_name,
                f"renamed from {old_name}" if old_name != new_name else "details updated")
    db.commit()
    return {"status": "ok"}


@router.get("/{sponsor_id}")
def get_sponsor(sponsor_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    sp = _get_sponsor(db, sponsor_id)
    entries = (
        db.query(SponsorTransaction)
        .filter(SponsorTransaction.sponsor_id == sp.id)
        .order_by(SponsorTransaction.entry_date, SponsorTransaction.id)
        .all()
    )
    sids = _linked_student_ids(db, sp)
    students = _chunked_students(db, sids) if sids else []
    local_by_id = {s.id: s for s in students}
    fawry_dir = fawry_bridge.get_students_by_ids(sids) if sids else {}
    merged_by_id = {
        sid: fawry_bridge.merge_student_view(sid, local_by_id.get(sid), fawry_dir)
        for sid in sids
    }
    names = {sid: m["name"] for sid, m in merged_by_id.items()}

    billed_by_student: dict[tuple[int, str], dict[str, float]] = {}
    for t in entries:
        if t.student_id is None:
            continue
        b = billed_by_student.setdefault((t.student_id, t.currency or "EGP"), {"charged": 0.0, "paid": 0.0})
        if t.transaction_type == PAYMENT:
            b["paid"] += float(t.credit or 0)
        else:
            b["charged"] += float(t.debit or 0) - float(t.credit or 0)

    linked_now = {s.id for s in students if (s.sponsor_name or "").strip().lower() == sp.name.strip().lower()}
    student_rows = []
    for sid in sorted(sids):
        m = merged_by_id[sid]
        curs = sorted({c for (s_id, c) in billed_by_student if s_id == sid}) or ["EGP"]
        for cur in curs:
            b = billed_by_student.get((sid, cur), {"charged": 0.0, "paid": 0.0})
            student_rows.append({
                "student_id": sid, "student_name": m["name"], "college": m["college"],
                "currently_linked": sid in linked_now, "currency": cur,
                "charged": round_money(b["charged"]), "paid": round_money(b["paid"]),
            })

    return {
        "sponsor": _sponsor_dict(sp, _balances(db, [sp.id]).get(sp.id, {}), len(linked_now)),
        "entries": [_entry_dict(t, names) for t in entries],
        "students": student_rows,
    }


@router.get("/{sponsor_id}/unbilled-shares")
def get_unbilled_shares(
    sponsor_id: int,
    term: Optional[str] = None,
    academic_year: Optional[int] = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sp = _get_sponsor(db, sponsor_id)
    rows = _unbilled_shares(db, sp, term, academic_year)
    totals: dict[str, float] = {}
    for r in rows:
        totals[r["currency"]] = round_money(totals.get(r["currency"], 0.0) + r["amount"])
    return {"rows": rows, "totals": totals}


# ── postings ─────────────────────────────────────────────────────────────────

def _post(db: Session, sp: Sponsor, user: str, rows: list[dict], tx_type: str, audit_action: str) -> list[str]:
    if not sp.is_active:
        raise HTTPException(status_code=400, detail="This sponsor is inactive. Reactivate it before posting.")
    fawry_bridge.assert_periods_unlocked([r["entry_date"] for r in rows])
    refs = _new_refs(db, tx_type, len(rows))
    batch_id = f"SPONSOR-{sp.id}-{refs[0]}"
    for ref, r in zip(refs, rows):
        db.add(SponsorTransaction(
            reference_no=ref, sponsor_id=sp.id, transaction_type=tx_type,
            created_by=user, batch_id=batch_id, **r,
        ))
    total = sum(float(r.get("debit") or 0) - float(r.get("credit") or 0) for r in rows)
    write_audit(db, user, audit_action, sp.name, f"{len(rows)} entr(ies), net {total:,.2f}, batch {batch_id}")
    db.commit()
    return refs


@router.post("/{sponsor_id}/bill-shares")
def bill_sponsor_shares(sponsor_id: int, body: BillSharesBody, current_user=Depends(require_accountant),
                        db: Session = Depends(get_db)):
    sp = _get_sponsor(db, sponsor_id)
    rows = _unbilled_shares(db, sp, body.term, body.academic_year)
    if body.source_refs:
        wanted = set(body.source_refs)
        rows = [r for r in rows if r["source_ref"] in wanted]
    rows = [r for r in rows if r["amount"] > 0]
    if not rows:
        raise HTTPException(status_code=400, detail="No unbilled sponsor shares match this selection.")
    def _bill_date(r: dict) -> date:
        if body.entry_date:
            return body.entry_date
        return date.fromisoformat(r["entry_date"]) if r["entry_date"] else date.today()

    post_rows = [{
        "student_id": r["student_id"],
        "description": f"Tuition share - {r['student_name'] or r['student_id']} - {r['term']} {r['academic_year']}"
                       f" ({r['description'] or 'Sponsor Share'})",
        "debit": r["amount"], "credit": 0.0, "currency": r["currency"],
        "entry_date": _bill_date(r),
        "term": r["term"], "academic_year": r["academic_year"], "source_ref": r["source_ref"],
    } for r in rows]
    refs = _post(db, sp, current_user.username, post_rows, CHARGE, "BILL_SPONSOR_SHARES")
    totals: dict[str, float] = {}
    for r in post_rows:
        totals[r["currency"]] = round_money(totals.get(r["currency"], 0.0) + r["debit"])
    return {"posted_count": len(refs), "references": refs, "totals": totals}


def _require_student(db: Session, student_id: int) -> Student:
    """The student, from A/R or (as a stub) from the Fawry directory; 404 if neither has it."""
    assert_students_in_workspace(db, [student_id])
    stu = db.get(Student, student_id) or fawry_bridge.ensure_ar_student_stub(db, student_id)
    if stu is None:
        raise HTTPException(status_code=404, detail=f"Student {student_id} not found.")
    return stu


@router.post("/{sponsor_id}/charges")
def post_sponsor_charge(sponsor_id: int, body: ChargeBody, current_user=Depends(require_accountant),
                        db: Session = Depends(get_db)):
    sp = _get_sponsor(db, sponsor_id)
    stu = _require_student(db, body.student_id)
    stu_name = fawry_bridge.merge_student_view(body.student_id, stu)["name"]
    refs = _post(db, sp, current_user.username, [{
        "student_id": body.student_id,
        "description": body.description or f"Tuition - {stu_name} - {body.term} {body.academic_year}",
        "debit": round_money(body.amount), "credit": 0.0, "currency": _currency(body.currency),
        "entry_date": body.entry_date, "term": body.term, "academic_year": body.academic_year,
    }], CHARGE, "SPONSOR_CHARGE")
    return {"reference_no": refs[0]}


@router.post("/{sponsor_id}/payments")
def post_sponsor_payment(sponsor_id: int, body: PaymentBody, current_user=Depends(require_accountant),
                         db: Session = Depends(get_db)):
    sp = _get_sponsor(db, sponsor_id)
    if body.student_id is not None:
        _require_student(db, body.student_id)
    refs = _post(db, sp, current_user.username, [{
        "student_id": body.student_id,
        "description": body.description or f"Payment from {sp.name}",
        "debit": 0.0, "credit": round_money(body.amount), "currency": _currency(body.currency),
        "entry_date": body.entry_date, "term": body.term, "academic_year": body.academic_year,
        "external_ref": body.external_ref,
    }], PAYMENT, "SPONSOR_PAYMENT")
    return {"reference_no": refs[0]}


@router.post("/{sponsor_id}/adjustments")
def post_sponsor_adjustment(sponsor_id: int, body: AdjustmentBody, current_user=Depends(require_accountant),
                            db: Session = Depends(get_db)):
    sp = _get_sponsor(db, sponsor_id)
    if round_money(body.amount) == 0:
        raise HTTPException(status_code=400, detail="Amount cannot be zero.")
    if body.student_id is not None:
        _require_student(db, body.student_id)
    amt = round_money(abs(body.amount))
    refs = _post(db, sp, current_user.username, [{
        "student_id": body.student_id, "description": body.description,
        "debit": amt if body.amount > 0 else 0.0, "credit": amt if body.amount < 0 else 0.0,
        "currency": _currency(body.currency), "entry_date": body.entry_date,
        "term": body.term, "academic_year": body.academic_year,
    }], ADJUSTMENT, "SPONSOR_ADJUSTMENT")
    return {"reference_no": refs[0]}


@router.delete("/transactions/{reference_no}")
def delete_sponsor_transaction(reference_no: str, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    t = db.query(SponsorTransaction).filter(SponsorTransaction.reference_no == reference_no).first()
    if t is None:
        raise HTTPException(status_code=404, detail="Sponsor entry not found.")
    fawry_bridge.assert_periods_unlocked([t.entry_date])
    write_audit(db, current_user.username, "DELETE_SPONSOR_ENTRY", reference_no,
                f"{t.transaction_type} {float(t.debit or 0) - float(t.credit or 0):,.2f} {t.currency}")
    db.delete(t)
    db.commit()
    return {"status": "deleted"}


@router.get("/{sponsor_id}/statement.xlsx")
def export_sponsor_statement(sponsor_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    detail = get_sponsor(sponsor_id, current_user, db)
    sp = detail["sponsor"]
    df = pd.DataFrame(detail["entries"])
    cols = ["entry_date", "reference_no", "transaction_type", "student_id", "student_name", "term",
            "academic_year", "description", "external_ref", "currency", "debit", "credit"]
    df = df[cols] if not df.empty else pd.DataFrame(columns=cols)
    if not df.empty:
        df["balance"] = (df["debit"] - df["credit"]).groupby(df["currency"]).cumsum().round(2)
    df.columns = [c.replace("_", " ").title() for c in df.columns]
    summary = pd.DataFrame([
        {"Currency": cur, "Total Charged": b["total_debit"], "Total Paid / Credited": b["total_credit"], "Balance": b["balance"]}
        for cur, b in sp["balances"].items()
    ])
    summary = sanitize_dataframe_for_excel(summary)
    df = sanitize_dataframe_for_excel(df)
    students_df = sanitize_dataframe_for_excel(pd.DataFrame(detail["students"]))
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        summary.to_excel(xw, sheet_name="Summary", index=False)
        df.to_excel(xw, sheet_name="Ledger", index=False)
        students_df.to_excel(xw, sheet_name="Students", index=False)
    fname = safe_filename(f"Sponsor_Statement_{sp['name']}.xlsx", "Sponsor_Statement.xlsx")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
