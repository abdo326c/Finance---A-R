import io
import datetime
import pandas as pd
from typing import List, Optional
from fastapi import APIRouter, Depends, Query, Response, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text, func

from models import FinancialStatusHistory, PowerCampusHoldState, Student, Transaction, get_current_workspace, get_db
from api.auth import get_current_user
from auth_store import has_min_role
from helpers import escape_like
import fawry_bridge
from linked_payments import filter_by_entry_date, query_links, resolve_links
from concurrency import in_background
from export_utils import dataframe_to_compressed_excel
from security import safe_filename, sanitize_dataframe_for_excel
from statement_pdf import create_landscape_pdf

router = APIRouter()

_CURRENCY_ORDER = {"EGP": 0, "USD": 1}


def _currency_totals(pairs) -> list[dict]:
    """[(currency, debit, credit), ...] -> per-currency totals ordered EGP, USD, others.

    Balances are never netted across currencies: a non-Egyptian student can owe USD
    tuition and EGP fees at the same time.
    """
    acc: dict[str, list[float]] = {}
    for cur, dr, cr in pairs:
        key = (cur or "EGP").upper()
        bucket = acc.setdefault(key, [0.0, 0.0])
        bucket[0] += float(dr or 0.0)
        bucket[1] += float(cr or 0.0)
    out = []
    for cur in sorted(acc, key=lambda c: (_CURRENCY_ORDER.get(c, 99), c)):
        td, tc = round(acc[cur][0], 2), round(acc[cur][1], 2)
        out.append({"currency": cur, "total_debit": td, "total_credit": tc, "net_balance": round(td - tc, 2)})
    return out

def _group_by_currency(rows, totals):
    """[(currency, rows), ...] in the totals' order (EGP, USD, others), keeping date order.

    Statements show one block per currency instead of interleaving them, so USD tuition
    and EGP fees are never read as one running column.
    """
    groups: dict[str, list] = {}
    for pair in rows:
        groups.setdefault((pair[0].currency or "EGP").upper(), []).append(pair)
    order = [tot["currency"] for tot in totals]
    order += sorted(c for c in groups if c not in order)
    return [(cur, groups[cur]) for cur in order if cur in groups]


def _build_statement_base_query(
    db: Session,
    sid: Optional[int] = None,
    sys: Optional[str] = None,
    bank: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    terms: Optional[List[str]] = None,
    years: Optional[List[int]] = None,
):
    q = db.query(Transaction, Student).outerjoin(Student, Transaction.student_id == Student.id)
    if sid:
        q = q.filter(Transaction.student_id == sid)
    if sys:
        q = q.filter(Transaction.reference_no.ilike(f"%{escape_like(sys)}%", escape="\\"))
    if bank:
        q = q.filter(Transaction.description.ilike(f"%{escape_like(bank)}%", escape="\\"))
    if start_date and end_date:
        q = q.filter(Transaction.entry_date.between(start_date, end_date))
    if terms and len(terms) > 0:
        q = q.filter(Transaction.term.in_(terms))
    if years and len(years) > 0:
        q = q.filter(Transaction.academic_year.in_(years))
    return q


_MAX_ROWS = 5000


def _is_student_held(db: Session, sid: int) -> bool:
    pc_hold = db.get(PowerCampusHoldState, sid)
    if pc_hold and pc_hold.is_held:
        return True
    latest_fin = (
        db.query(FinancialStatusHistory)
        .filter(FinancialStatusHistory.student_id == sid)
        .order_by(FinancialStatusHistory.id.desc())
        .first()
    )
    return bool(latest_fin and latest_fin.status == "Financial Hold")


def _start_linked_payments(db, sid=None, sys=None, bank=None, start_date=None, end_date=None, terms=None, years=None):
    """Look up the payment_links rows now (A/R DB) and read the matching live Fawry
    payments on a worker thread. Returns a future of [LinkedPayment], or None when
    the filters can't match linked payments."""
    if not (sid or sys or bank):
        return None
    fawry_refs = None
    if bank:
        fawry_refs = fawry_bridge.search_fawry_payment_refs(bank)
        if not fawry_refs:
            return None
    links = query_links(
        db,
        student_ids=[sid] if sid else None,
        terms=terms,
        years=years,
        ref_like=sys or None,
        fawry_refs=fawry_refs,
    )
    if not links:
        return None
    has_range = bool(start_date and end_date)
    return in_background(
        lambda: filter_by_entry_date(
            resolve_links(links),
            start_date if has_range else None,
            end_date if has_range else None,
        )
    )


def _entry_sort_key(pair):
    tx = pair[0]
    d = tx.entry_date
    return (d.isoformat() if hasattr(d, "isoformat") else str(d or ""), tx.reference_no or "")


def _collect_statement(db, sid=None, sys=None, bank=None, start_date=None, end_date=None, terms=None, years=None):
    """Statement rows (A/R charges + live Fawry payments) and the student directory.

    Returns (rows, currency_totals, total_count, fawry_dir). The Fawry reads run in
    parallel with the A/R queries so the request costs ~2 round trips, not ~7.
    """
    # One student's statement: read the current shared master record, not a cached copy.
    dir_future = in_background(fawry_bridge.get_students_by_ids, [sid], True) if sid else None
    payments_future = _start_linked_payments(db, sid, sys, bank, start_date, end_date, terms, years)

    base_q = _build_statement_base_query(db, sid, sys, bank, start_date, end_date, terms, years)
    ar_rows = list(base_q.order_by(Transaction.entry_date.asc()).limit(_MAX_ROWS + 1).all())

    if len(ar_rows) > _MAX_ROWS:
        # Too many rows to total in Python; let the DB aggregate the full match.
        agg_rows = base_q.with_entities(
            Transaction.currency,
            func.count(Transaction.id).label("cnt"),
            func.coalesce(func.sum(Transaction.debit), 0.0).label("td"),
            func.coalesce(func.sum(Transaction.credit), 0.0).label("tc"),
        ).group_by(Transaction.currency).all()
        ar_count = sum(int(r.cnt or 0) for r in agg_rows)
        ar_pairs = [(r.currency, r.td, r.tc) for r in agg_rows]
        ar_rows = ar_rows[:_MAX_ROWS]
    else:
        ar_count = len(ar_rows)
        ar_pairs = [(t.currency, t.debit, t.credit) for t, _ in ar_rows]

    payments = payments_future.result() if payments_future else []
    linked_rows = []
    if payments:
        students = {s.id: s for _, s in ar_rows if s is not None}
        missing = {p.student_id for p in payments} - students.keys()
        if missing:
            students.update({st.id: st for st in db.query(Student).filter(Student.id.in_(missing)).all()})
        linked_rows = [(p, students.get(p.student_id)) for p in payments]

    total_count = ar_count + len(linked_rows)
    currency_totals = _currency_totals(ar_pairs + [(p.currency, p.debit, p.credit) for p, _ in linked_rows])

    rows = ar_rows + linked_rows
    rows.sort(key=_entry_sort_key)
    rows = rows[:_MAX_ROWS]

    ids = {t.student_id for t, _ in rows}
    if dir_future is not None and ids <= {sid}:
        fawry_dir = dir_future.result()
    else:
        fawry_dir = fawry_bridge.get_students_by_ids(ids)
    return rows, currency_totals, total_count, fawry_dir


def get_transactions_query(
    db: Session,
    sid: Optional[int] = None,
    sys: Optional[str] = None,
    bank: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    terms: Optional[List[str]] = Query(None),
    years: Optional[List[int]] = Query(None)
):
    rows, _, _, _ = _collect_statement(db, sid, sys, bank, start_date, end_date, terms, years)
    return rows


@router.get("/search")
def search_statement(
    sid: Optional[int] = None,
    sys: Optional[str] = None,
    bank: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    terms: Optional[List[str]] = Query(None),
    years: Optional[List[int]] = Query(None),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    rows, currency_totals, total_count, fawry_dir = _collect_statement(
        db, sid, sys, bank, start_date, end_date, terms, years
    )

    results = []
    is_staff = has_min_role(current_user.role, "operator")
    bm_prefix_len = len(fawry_bridge.BM_REF_PREFIX)
    for t, s in rows:
        merged = fawry_bridge.merge_student_view(t.student_id, s, fawry_dir)
        payment_ref = None
        payment_source = None
        raw_fawry = str(getattr(t, "fawry_ref", "") or "").strip() if getattr(t, "is_linked", False) else ""
        if raw_fawry:
            if fawry_bridge.is_bm_ref(raw_fawry):
                payment_source = "bm"
                payment_ref = raw_fawry[bm_prefix_len:].strip()
            else:
                payment_source = "fawry"
                payment_ref = raw_fawry
        else:
            pc_rcpt = str(getattr(t, "pc_receipt_number", "") or "").strip()
            if pc_rcpt.upper().startswith("FAWRY:"):
                payment_source = "fawry"
                payment_ref = pc_rcpt.split(":", 1)[1].strip()
            elif fawry_bridge.is_bm_ref(pc_rcpt):
                payment_source = "bm"
                payment_ref = pc_rcpt[bm_prefix_len:].strip()

        row = {
            "Student ID": merged["id"], "Name": merged["name"], "Level": merged.get("level"), "College": merged["college"],
            "Is Sponsored": merged["is_sponsored"], "Sponsor Name": merged["sponsor_name"], 
            "Sibling ID": merged["sibling_id"], "General Notes": merged["general_notes"],
            "Ref No": t.reference_no, "Date": t.entry_date.isoformat() if hasattr(t.entry_date, 'isoformat') else str(t.entry_date),
            "Term": t.term, "Year": t.academic_year,
            "Type": t.transaction_type, "Description": t.description,
            "Debit": t.debit, "Credit": t.credit, "Currency": (t.currency or "EGP").upper(),
        }
        if payment_ref:
            row["Payment Ref"] = payment_ref
            row["Payment Source"] = payment_source
        if is_staff:
            row["Internal Note"] = t.internal_note
        results.append(row)

    student_info = None
    if sid is not None:
        local_st = rows[0][1] if rows else db.get(Student, sid)
        if rows:
            merged_student = fawry_bridge.merge_student_view(sid, local_st, fawry_dir)
            has_student = bool(local_st or sid in fawry_dir)
        else:
            fs = fawry_bridge.get_student(sid, force_refresh=True)
            merged_student = fawry_bridge.merge_student_view(
                sid, local_st, {sid: fs} if fs else {}
            )
            has_student = bool(local_st or fs)
        if has_student:
            student_info = {
                "id": merged_student["id"],
                "name": merged_student["name"],
                "college": merged_student.get("college"),
                "level": merged_student.get("level"),
                "program": merged_student.get("program"),
                "email": merged_student.get("email"),
                "mobile": merged_student.get("mobile"),
                "nationality": merged_student.get("nationality"),
                "is_sponsored": bool(merged_student.get("is_sponsored")),
                "sponsor_name": merged_student.get("sponsor_name"),
                "is_held": _is_student_held(db, sid),
            }

    return {
        "transactions": results,
        "truncated": total_count > _MAX_ROWS,
        "total_count": total_count,
        # One entry per currency present; balances are never netted across currencies.
        "currency_totals": currency_totals,
        "student": student_info,
    }


@router.get("/pdf")
def download_statement_pdf(
    sid: Optional[int] = None,
    sys: Optional[str] = None,
    bank: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    terms: Optional[List[str]] = Query(None),
    years: Optional[List[int]] = Query(None),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not sid:
        raise HTTPException(status_code=400, detail="Student ID is required to generate a PDF statement.")
        
    rows, _, _, fawry_dir = _collect_statement(db, sid, sys, bank, start_date, end_date, terms, years)
    if not rows:
        raise HTTPException(status_code=404, detail="No transactions found")
        
    totals = _currency_totals((t.currency, t.debit, t.credit) for t, _ in rows)
    merged_first = fawry_bridge.merge_student_view(sid, rows[0][1], fawry_dir)
    student_name = merged_first["name"]
    student_college = merged_first["college"] or "---"
    student_level = merged_first.get("level")

    pc_is_held = _is_student_held(db, sid)

    pdf_bytes = create_landscape_pdf(
        sid,
        student_name,
        student_college,
        rows,
        totals,
        student_level=student_level,
        student_meta=merged_first,
        workspace=get_current_workspace(),
        is_held=pc_is_held,
        date_range=(start_date, end_date),
    )
    
    pdf_fname = safe_filename(f"SOA_{sid}.pdf", "SOA.pdf")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{pdf_fname}"'}
    )


@router.get("/excel")
def download_statement_excel(
    sid: Optional[int] = None,
    sys: Optional[str] = None,
    bank: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    terms: Optional[List[str]] = Query(None),
    years: Optional[List[int]] = Query(None),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    rows, totals, _, fawry_dir = _collect_statement(db, sid, sys, bank, start_date, end_date, terms, years)
    if not rows:
        raise HTTPException(status_code=404, detail="No transactions found")
        
    is_staff = has_min_role(current_user.role, "operator")
    totals_by_cur = {tot["currency"]: tot for tot in totals}
    data = []
    def totals_row(tot):
        return {
            "Description": f"TOTALS ({tot['currency']}) | Balance {tot['net_balance']:,.2f}",
            "Currency": tot["currency"], "Debit": tot["total_debit"], "Credit": tot["total_credit"],
        }

    # One block per currency, each followed by its own totals row.
    groups = _group_by_currency(rows, totals)
    for cur, group in groups:
        for t, s in group:
            merged = fawry_bridge.merge_student_view(t.student_id, s, fawry_dir)
            row = {
                "Student ID": merged["id"], "Name": merged["name"], "Level": merged.get("level"), "College": merged["college"],
                "Is Sponsored": merged["is_sponsored"], "Sponsor Name": merged["sponsor_name"],
                "Sibling ID": merged["sibling_id"], "General Notes": merged["general_notes"],
                "Ref No": t.reference_no, "Date": t.entry_date, "Term": t.term, "Year": t.academic_year,
                "Type": t.transaction_type, "Description": t.description,
                "Currency": cur, "Debit": t.debit, "Credit": t.credit,
            }
            if is_staff:
                row["Internal Note"] = t.internal_note
            data.append(row)
        if cur in totals_by_cur:
            data.append(totals_row(totals_by_cur[cur]))
    # Totals for a currency whose rows were all past the row cap still belong on the sheet.
    shown = {cur for cur, _ in groups}
    data.extend(totals_row(tot) for tot in totals if tot["currency"] not in shown)

    # Blank cells on totals rows stay "" (not NaN), so numeric columns like Year keep whole numbers.
    columns = list(data[0].keys())
    df = pd.DataFrame([{c: r.get(c, "") for c in columns} for r in data], columns=columns)

    df = sanitize_dataframe_for_excel(df)
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Statement")

    xlsx_fname = safe_filename(f'SOA_{sid or "Search"}.xlsx', "SOA.xlsx")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{xlsx_fname}"'}
    )
