"""Live Fawry payments for the A/R ledger.

Payments posted from Fawry are no longer copied into A/R's `transactions` table.
A/R keeps a `payment_links` row per payment (term, academic year, currency) and
reads amount/date/bank live from the Fawry Query database. This module turns
those links into ledger-row objects that quack like `models.Transaction`, so the
statement, reports and dashboard can merge them with A/R's own charges.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import and_, or_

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
        # BM deposits already carry their "BM:" prefix.
        return self.fawry_ref if fawry_bridge.is_bm_ref(self.fawry_ref) else f"FAWRY:{self.fawry_ref}"


def _num(val) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def fawry_payment_amount(row: dict) -> float:
    """Amount of ONE Fawry item row (its item price, else the payment total)."""
    val = _num(row.get("item_price"))
    if val is None:
        val = _num(row.get("total_amount"))
    return round(val or 0.0, 2)


def group_fawry_rows(rows: Iterable[dict]) -> dict[str, list[dict]]:
    """Fawry item rows grouped by reference number, in first-seen order.

    One Fawry payment (reference) can hold several items, each its own row with its
    own item name, mapping and item price."""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        ref = str(row.get("reference_number") or "").strip()
        if ref:
            grouped.setdefault(ref, []).append(row)
    return grouped


def fawry_reference_amount(rows: list[dict]) -> float:
    """Whole-payment amount for all item rows of one reference.

    Item prices are added up. total_amount is the whole payment, repeated on each
    item row, so it is used once, and only when no row carries an item price."""
    if not rows:
        return 0.0
    prices = [_num(r.get("item_price")) for r in rows]
    if all(p is None for p in prices):
        return round(max((_num(r.get("total_amount")) or 0.0) for r in rows), 2)
    return round(sum(fawry_payment_amount(r) for r in rows), 2)


def fawry_item_names(rows: list[dict]) -> str:
    names = [str(r.get("item_name") or "").strip() for r in rows]
    return " + ".join(n for n in names if n)


def fawry_mappings(rows: list[dict]) -> str:
    seen: list[str] = []
    for r in rows:
        m = str(r.get("mapping") or "").strip()
        if m and m not in seen:
            seen.append(m)
    return " + ".join(seen)


def parse_fawry_date(raw) -> date:
    if raw:
        try:
            return date.fromisoformat(str(raw).strip()[:10])
        except ValueError:
            pass
    return date.today()


def fawry_description(
    row: dict, ref: str, item_name: Optional[str] = None, mapping: Optional[str] = None
) -> str:
    """e.g. "Tuition | Bank: NUADCB136 | Ref: 9712441414 | EAS EGP 2026/27".

    Starts with the payment's mapping (all of them for a multi-item payment, e.g.
    "Tuition + Other Fees"); "Fawry" only when Fawry has no mapping for it."""
    bank = str(row.get("bank") or "Fawry").strip()
    if item_name is None:
        item_name = str(row.get("item_name") or "").strip()
    if mapping is None:
        mapping = str(row.get("mapping") or "").strip()
    return f"{mapping or 'Fawry'} | Bank: {bank} | Ref: {ref} | {item_name}".strip(" |")


BM_MAPPING = "Tuition"  # BM USD deposits always post as tuition


def bm_description(row: dict, ref: str) -> str:
    """e.g. "Tuition | Bank: Banque Misr | Ref: FT2612... | Cash Deposit | AHMED ALI"."""
    method = str(row.get("deposit_method") or "Deposit").strip()
    name = str(row.get("matched_student_name") or row.get("extracted_name") or "").strip()
    parts = [BM_MAPPING, f"Bank: {fawry_bridge.BM_BANK}", f"Ref: {ref}", method, name]
    return " | ".join(p for p in parts if p)


def parse_link_allocations(link: PaymentLink) -> Optional[list[dict]]:
    """Return validated [{term, academic_year, amount}, ...] slices when a PaymentLink
    is split across semesters, or None when it is a normal single-term link."""
    raw_json = getattr(link, "allocations_json", None)
    if not raw_json:
        return None
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list) or not data:
        return None
    slices: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        t = str(item.get("term") or "").strip()
        try:
            yr = int(item.get("academic_year"))
            amt = round_money(float(item.get("amount") or 0.0))
        except (TypeError, ValueError):
            continue
        if t and amt > 0.005:
            slices.append({"term": t, "academic_year": yr, "amount": amt})
    return slices or None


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
        if len(ids) <= 500:
            q = q.filter(PaymentLink.student_id.in_(ids))
        else:
            q = q.filter(or_(*[PaymentLink.student_id.in_(ids[i:i + 500]) for i in range(0, len(ids), 500)]))
    term_list = [t for t in (terms or []) if t]
    year_list = [int(y) for y in (years or []) if y not in (None, "")]
    if term_list or year_list:
        primary_conds = []
        if term_list:
            primary_conds.append(PaymentLink.term.in_(term_list))
        if year_list:
            primary_conds.append(PaymentLink.academic_year.in_(year_list))
        q = q.filter(or_(and_(*primary_conds), PaymentLink.allocations_json.isnot(None)))
    if batch_id:
        q = q.filter(PaymentLink.batch_id == batch_id)
    if ref_like:
        like = f"%{ref_like}%"
        q = q.filter(PaymentLink.reference_no.ilike(like) | PaymentLink.fawry_ref.ilike(like))
    if fawry_refs is not None:
        refs = [r for r in fawry_refs if r]
        if not refs:
            return []
        if len(refs) <= 500:
            q = q.filter(PaymentLink.fawry_ref.in_(refs))
        else:
            q = q.filter(or_(*[PaymentLink.fawry_ref.in_(refs[i:i + 500]) for i in range(0, len(refs), 500)]))
    rows = q.order_by(PaymentLink.id).all()
    terms_set = set(term_list)
    years_set = set(year_list)
    has_period_filter = bool(terms_set or years_set)
    result: list[PaymentLink] = []
    for link in rows:
        allocs = parse_link_allocations(link)
        if not has_period_filter:
            setattr(link, "_filtered_allocations", None)
            result.append(link)
            continue
        if not allocs:
            if (not terms_set or link.term in terms_set) and (not years_set or int(link.academic_year) in years_set):
                setattr(link, "_filtered_allocations", None)
                result.append(link)
            continue
        matched = [
            (idx + 1, len(allocs), a)
            for idx, a in enumerate(allocs)
            if (not terms_set or a["term"] in terms_set) and (not years_set or a["academic_year"] in years_set)
        ]
        if matched:
            setattr(link, "_filtered_allocations", matched)
            result.append(link)
    return result


def _emit_allocated_links(
    out: list[LinkedPayment],
    link: PaymentLink,
    *,
    currency: str,
    live_amount: float,
    entry_date: date,
    description: str,
    bank: str,
    item_name: str,
    mapping: str,
) -> None:
    filtered = getattr(link, "_filtered_allocations", None)
    if filtered is not None:
        for part_idx, total_parts, sl in filtered:
            suffix = f" [Part {part_idx}/{total_parts}]" if total_parts > 1 else ""
            out.append(LinkedPayment(
                reference_no=link.reference_no,
                fawry_ref=link.fawry_ref,
                student_id=int(link.student_id),
                term=sl["term"],
                academic_year=int(sl["academic_year"]),
                currency=currency,
                credit=round_money(sl["amount"]),
                entry_date=entry_date,
                description=f"{description}{suffix}",
                batch_id=link.batch_id,
                bank=bank,
                item_name=item_name,
                mapping=mapping,
                created_at=link.created_at,
            ))
        return

    allocs = parse_link_allocations(link)
    if not allocs:
        out.append(LinkedPayment(
            reference_no=link.reference_no,
            fawry_ref=link.fawry_ref,
            student_id=int(link.student_id),
            term=link.term,
            academic_year=int(link.academic_year),
            currency=currency,
            credit=round_money(live_amount),
            entry_date=entry_date,
            description=description,
            batch_id=link.batch_id,
            bank=bank,
            item_name=item_name,
            mapping=mapping,
            created_at=link.created_at,
        ))
        return

    total_parts = len(allocs)
    alloc_sum = round_money(sum(a["amount"] for a in allocs))
    diff = round_money(live_amount - alloc_sum)
    for idx, sl in enumerate(allocs):
        amt = sl["amount"]
        if idx == total_parts - 1 and abs(diff) > 0.01:
            amt = max(0.0, round_money(amt + diff))
        suffix = f" [Part {idx + 1}/{total_parts}]" if total_parts > 1 else ""
        out.append(LinkedPayment(
            reference_no=link.reference_no,
            fawry_ref=link.fawry_ref,
            student_id=int(link.student_id),
            term=sl["term"],
            academic_year=int(sl["academic_year"]),
            currency=currency,
            credit=round_money(amt),
            entry_date=entry_date,
            description=f"{description}{suffix}",
            batch_id=link.batch_id,
            bank=bank,
            item_name=item_name,
            mapping=mapping,
            created_at=link.created_at,
        ))


def resolve_links(links: list[PaymentLink]) -> list[LinkedPayment]:
    """Read the live Fawry rows for these links.

    A link whose Fawry payment is no longer valid/paid (voided, reversed) is dropped,
    so A/R always reflects Fawry. If Fawry can't be reached we fail loudly instead of
    showing balances that silently miss payments.
    """
    if not links:
        return []
    fawry_refs, bm_refs = fawry_bridge.split_link_refs(l.fawry_ref for l in links)
    try:
        rows = fawry_bridge.fetch_fawry_payments_by_refs(fawry_refs) if fawry_refs else []
        bm_rows = fawry_bridge.fetch_bm_deposits_by_refs(bm_refs) if bm_refs else []
    except Exception as exc:
        logger.exception("Fawry payments read failed")
        raise HTTPException(
            status_code=503,
            detail="Student Payments Database is unavailable, so balances that include Fawry payments can't be shown. Please retry.",
        ) from exc

    # A reference can hold several items: the linked payment is all of them.
    by_ref = group_fawry_rows(rows)
    bm_by_ref = {fawry_bridge.bm_link_ref(r.get("reference_number")): r for r in bm_rows}
    out: list[LinkedPayment] = []
    missing = 0
    for link in links:
        if fawry_bridge.is_bm_ref(link.fawry_ref):
            bm = bm_by_ref.get(link.fawry_ref)
            if not bm:
                missing += 1
                continue
            raw_ref = link.fawry_ref[len(fawry_bridge.BM_REF_PREFIX):]
            _emit_allocated_links(
                out,
                link,
                currency=(link.currency or fawry_bridge.bm_deposit_currency(bm)).upper(),
                live_amount=round_money(round(_num(bm.get("amount")) or 0.0, 2)),
                entry_date=parse_fawry_date(bm.get("payment_date")),
                description=bm_description(bm, raw_ref),
                bank=fawry_bridge.BM_BANK,
                item_name=str(bm.get("deposit_method") or ""),
                mapping=BM_MAPPING,
            )
            continue
        item_rows = by_ref.get(link.fawry_ref)
        if not item_rows:
            missing += 1
            continue
        row = item_rows[0]
        items = fawry_item_names(item_rows)
        mappings = fawry_mappings(item_rows)
        _emit_allocated_links(
            out,
            link,
            currency=(link.currency or "EGP").upper(),
            live_amount=round_money(fawry_reference_amount(item_rows)),
            entry_date=parse_fawry_date(row.get("payment_date")),
            description=fawry_description(row, link.fawry_ref, items, mappings),
            bank=str(row.get("bank") or ""),
            item_name=items,
            mapping=mappings,
        )
    if missing:
        logger.warning("%d linked payment(s) are no longer valid/paid in the Student Payments Database and were skipped", missing)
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
    return filter_by_entry_date(resolve_links(links), start_date, end_date)


def filter_by_entry_date(payments: list[LinkedPayment], start_date=None, end_date=None) -> list[LinkedPayment]:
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
