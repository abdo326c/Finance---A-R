"""Live Fawry payments for the A/R ledger.

Payments posted from Fawry are no longer copied into A/R's `transactions` table.
A/R keeps a `payment_links` row per payment (term, academic year, currency) and
reads amount/date/bank live from the Fawry Query database. This module turns
those links into ledger-row objects that quack like `models.Transaction`, so the
statement, reports and dashboard can merge them with A/R's own charges.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Iterable, Optional

from fastapi import HTTPException

import fawry_bridge
from models import PaymentLink, round_money

logger = logging.getLogger(__name__)

LINKED_PAYMENT_TYPE = "Payment Receipt"


@dataclass
class LinkedPayment:
    """Transaction-shaped view of one linked Fawry payment (credit side)."""
    reference_no: str
    fawry_ref: str
    student_id: int
    term: str
    academic_year: int
    currency: str
    credit: float
    entry_date: date
    description: str
    batch_id: Optional[str] = None
    bank: str = ""
    item_name: str = ""
    mapping: str = ""
    debit: float = 0.0
    transaction_type: str = LINKED_PAYMENT_TYPE
    hours_change: float = 0.0
    remedial_hours_change: float = 0.0
    scholarship_type_id: Optional[int] = None
    internal_note: Optional[str] = None
    pc_charge_credit_number: Optional[str] = None
    created_at: Optional[datetime] = None
    id: Optional[int] = None
    is_linked: bool = field(default=True)

    @property
    def pc_receipt_number(self) -> str:
        return f"FAWRY:{self.fawry_ref}"


def fawry_payment_amount(row: dict) -> float:
    val = row.get("item_price")
    if val is None:
        val = row.get("total_amount")
    try:
        return round(float(val or 0.0), 2)
    except (TypeError, ValueError):
        return 0.0


def parse_fawry_date(raw) -> date:
    if raw:
        try:
            return date.fromisoformat(str(raw).strip()[:10])
        except ValueError:
            pass
    return date.today()


def fawry_description(row: dict, ref: str) -> str:
    bank = str(row.get("bank") or "Fawry").strip()
    item_name = str(row.get("item_name") or "").strip()
    return f"Fawry | Bank: {bank} | Ref: {ref} | {item_name}".strip(" |")


def query_links(
    db,
    *,
    student_ids: Optional[Iterable[int]] = None,
    terms: Optional[Iterable[str]] = None,
    years: Optional[Iterable[int]] = None,
    batch_id: Optional[str] = None,
    ref_like: Optional[str] = None,
    fawry_refs: Optional[Iterable[str]] = None,
) -> list[PaymentLink]:
    q = db.query(PaymentLink)
    if student_ids is not None:
        ids = [int(s) for s in student_ids if s is not None]
        if not ids:
            return []
        q = q.filter(PaymentLink.student_id.in_(ids))
    terms = [t for t in (terms or []) if t]
    if terms:
        q = q.filter(PaymentLink.term.in_(terms))
    years = [int(y) for y in (years or []) if y not in (None, "")]
    if years:
        q = q.filter(PaymentLink.academic_year.in_(years))
    if batch_id:
        q = q.filter(PaymentLink.batch_id == batch_id)
    if ref_like:
        like = f"%{ref_like}%"
        q = q.filter(PaymentLink.reference_no.ilike(like) | PaymentLink.fawry_ref.ilike(like))
    if fawry_refs is not None:
        refs = [r for r in fawry_refs if r]
        if not refs:
            return []
        q = q.filter(PaymentLink.fawry_ref.in_(refs))
    return q.order_by(PaymentLink.id).all()


def resolve_links(links: list[PaymentLink]) -> list[LinkedPayment]:
    """Read the live Fawry rows for these links.

    A link whose Fawry payment is no longer valid/paid (voided, reversed) is dropped,
    so A/R always reflects Fawry. If Fawry can't be reached we fail loudly instead of
    showing balances that silently miss payments.
    """
    if not links:
        return []
    try:
        rows = fawry_bridge.fetch_fawry_payments_by_refs([l.fawry_ref for l in links])
    except Exception as exc:
        logger.exception("Fawry payments read failed")
        raise HTTPException(
            status_code=503,
            detail="Student Payments Database is unavailable, so balances that include Fawry payments can't be shown. Please retry.",
        ) from exc

    by_ref = {str(r.get("reference_number") or "").strip(): r for r in rows}
    out: list[LinkedPayment] = []
    missing = 0
    for link in links:
        row = by_ref.get(link.fawry_ref)
        if row is None:
            missing += 1
            continue
        out.append(LinkedPayment(
            reference_no=link.reference_no,
            fawry_ref=link.fawry_ref,
            student_id=int(link.student_id),
            term=link.term,
            academic_year=int(link.academic_year),
            currency=(link.currency or "EGP").upper(),
            credit=round_money(fawry_payment_amount(row)),
            entry_date=parse_fawry_date(row.get("payment_date")),
            description=fawry_description(row, link.fawry_ref),
            batch_id=link.batch_id,
            bank=str(row.get("bank") or ""),
            item_name=str(row.get("item_name") or ""),
            mapping=str(row.get("mapping") or ""),
            created_at=link.created_at,
        ))
    if missing:
        logger.warning("%d linked Fawry payment(s) are no longer valid/paid in Fawry and were skipped", missing)
    return out


def _to_date(val) -> Optional[date]:
    if val in (None, ""):
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def get_linked_payments(
    db,
    *,
    student_ids: Optional[Iterable[int]] = None,
    terms: Optional[Iterable[str]] = None,
    years: Optional[Iterable[int]] = None,
    start_date=None,
    end_date=None,
    batch_id: Optional[str] = None,
    ref_like: Optional[str] = None,
    fawry_refs: Optional[Iterable[str]] = None,
) -> list[LinkedPayment]:
    links = query_links(
        db, student_ids=student_ids, terms=terms, years=years,
        batch_id=batch_id, ref_like=ref_like, fawry_refs=fawry_refs,
    )
    payments = resolve_links(links)
    s, e = _to_date(start_date), _to_date(end_date)
    if s or e:
        payments = [p for p in payments if (not s or p.entry_date >= s) and (not e or p.entry_date <= e)]
    return payments


def linked_fawry_refs(db, refs: Iterable[str]) -> set[str]:
    refs = [r for r in refs if r]
    found: set[str] = set()
    for i in range(0, len(refs), 500):
        chunk = refs[i:i + 500]
        found.update(r[0] for r in db.query(PaymentLink.fawry_ref).filter(PaymentLink.fawry_ref.in_(chunk)).all())
    return found


def totals_by_student_currency(payments: Iterable[LinkedPayment]) -> dict[tuple[int, str], float]:
    acc: dict[tuple[int, str], float] = {}
    for p in payments:
        key = (p.student_id, p.currency)
        acc[key] = acc.get(key, 0.0) + float(p.credit or 0.0)
    return {k: round(v, 2) for k, v in acc.items()}
