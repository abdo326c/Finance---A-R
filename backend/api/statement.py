import io
import datetime
import pandas as pd
from typing import List, Optional
from fastapi import APIRouter, Depends, Query, Response, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text, func

from models import get_db, Transaction, Student
from api.auth import get_current_user
from auth_store import has_min_role
import fawry_bridge
from linked_payments import filter_by_entry_date, query_links, resolve_links
from concurrency import in_background
from export_utils import dataframe_to_compressed_excel
from security import escape_pdf_text, safe_filename, sanitize_dataframe_for_excel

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

def create_landscape_pdf(student_id, student_name, student_college, rows, totals, student_level=None):
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT, TA_CENTER

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(letter), rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=40, pageCompression=1)
    story = []
    styles = getSampleStyleSheet()
    NAVY_HEX = "#0d47a1"
    
    title_style = ParagraphStyle('DocTitle', parent=styles['Heading1'], fontSize=22, textColor=colors.HexColor(NAVY_HEX), spaceAfter=6)
    subtitle_style = ParagraphStyle('DocSubtitle', parent=styles['Heading3'], fontSize=11, textColor=colors.HexColor("#555555"), spaceAfter=15)
    normal_style = ParagraphStyle('DocNormal', parent=styles['Normal'], fontSize=10, leading=14)
    cell_style = ParagraphStyle('CellText', parent=styles['Normal'], fontSize=9, leading=12)
    
    unique_terms = []
    for t, _ in rows:
        t_name = f"{t.term} {t.academic_year}"
        if t_name not in unique_terms:
            unique_terms.append(t_name)
    terms_display = " | ".join(unique_terms) if unique_terms else "All Terms"
    
    story.append(Paragraph("Finance Department", title_style))
    story.append(Paragraph("Official Student Statement of Account", subtitle_style))
    story.append(Spacer(1, 5))
    
    info_text = f"""<b>Student Name:</b> {escape_pdf_text(student_name)}<br/>
<b>Student ID:</b> {student_id}<br/>
<b>College:</b> {escape_pdf_text(student_college)}{f' ({escape_pdf_text(student_level)})' if student_level else ''}<br/>
<b>Statement Date:</b> {datetime.date.today().strftime('%d %B %Y')}<br/>
<b>Included Terms:</b> {escape_pdf_text(terms_display)}"""
    
    info_p = Paragraph(info_text, normal_style)
    story.append(info_p)
    story.append(Spacer(1, 20))
    
    table_data = [["Date", "Reference", "Type", "Description", "Term / Year", "Debit", "Credit"]]
    
    for t, _ in rows:
        tx_date = t.entry_date.strftime("%Y-%m-%d") if hasattr(t.entry_date, 'strftime') else str(t.entry_date)
        type_p = Paragraph(escape_pdf_text(t.transaction_type), cell_style)
        desc_p = Paragraph(escape_pdf_text(t.description or ""), cell_style)
        cur = (t.currency or "EGP").upper()
        debit_str = f"{t.debit:,.2f} {cur}" if t.debit > 0 else "—"
        credit_str = f"{t.credit:,.2f} {cur}" if t.credit > 0 else "—"
        table_data.append([tx_date, escape_pdf_text(t.reference_no), type_p, desc_p, f"{escape_pdf_text(t.term)} {t.academic_year}", debit_str, credit_str])
    
    n_rows = len(rows)
    lbl_base = ParagraphStyle('BalanceLabel', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=10, leading=12, alignment=TA_RIGHT)
    val_base = ParagraphStyle('BalanceVal', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=10, leading=12, alignment=TA_CENTER)

    # One totals row and one balance row per currency (never netted across currencies).
    summary_rows = []  # (row_index, kind, balance)
    for tot in totals:
        cur = tot["currency"]
        table_data.append(["", "", "", "", f"Totals ({cur}):", f"{tot['total_debit']:,.2f}", f"{tot['total_credit']:,.2f}"])
        summary_rows.append((len(table_data) - 1, "total", 0.0))
    for tot in totals:
        cur, bal = tot["currency"], tot["net_balance"]
        if bal > 0.005:
            lbl, val = f"Balance Due ({cur}):", f"{bal:,.2f} {cur}"
        elif bal < -0.005:
            lbl, val = f"Credit Balance ({cur}):", f"({abs(bal):,.2f}) {cur}"
        else:
            lbl, val = f"Settled ({cur}):", f"0.00 {cur}"
        color = colors.HexColor("#721c24") if bal > 0.005 else colors.HexColor("#155724")
        table_data.append([
            "", "", "", "",
            Paragraph(lbl, ParagraphStyle(f'bl{cur}', parent=lbl_base, textColor=color)),
            Paragraph(val, ParagraphStyle(f'bv{cur}', parent=val_base, textColor=color)),
            "",
        ])
        summary_rows.append((len(table_data) - 1, "balance", bal))

    t = Table(table_data, colWidths=[70, 85, 95, 182, 95, 105, 105])

    t_style = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor(NAVY_HEX)),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('ALIGN', (5, 0), (6, -1), 'RIGHT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
        ('TOPPADDING', (0, 0), (-1, 0), 8),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, n_rows), 0.5, colors.HexColor("#dcdee6")),
    ]

    for idx in range(1, n_rows + 1):
        if idx % 2 == 1:
            t_style.append(('BACKGROUND', (0, idx), (-1, idx), colors.HexColor("#f8f9fa")))

    for r, kind, bal in summary_rows:
        if kind == "total":
            t_style.extend([
                ('ALIGN', (4, r), (4, r), 'RIGHT'),
                ('BACKGROUND', (4, r), (-1, r), colors.HexColor("#ebf0fa")),
                ('FONTNAME', (4, r), (-1, r), 'Helvetica-Bold'),
                ('BOX', (4, r), (-1, r), 1, colors.HexColor(NAVY_HEX)),
            ])
        else:
            bg = colors.HexColor("#f8d7da") if bal > 0.005 else colors.HexColor("#d4edda")
            fg = colors.HexColor("#721c24") if bal > 0.005 else colors.HexColor("#155724")
            t_style.extend([
                ('SPAN', (5, r), (6, r)),
                ('BACKGROUND', (4, r), (-1, r), bg),
                ('BOX', (4, r), (-1, r), 1.2, fg),
                ('TOPPADDING', (4, r), (-1, r), 7),
                ('BOTTOMPADDING', (4, r), (-1, r), 7),
            ])

    t.setStyle(TableStyle(t_style))
    story.append(t)
    
    def add_footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica-Bold', 10)
        canvas.setFillColor(colors.HexColor(NAVY_HEX))
        canvas.drawCentredString(doc.pagesize[0]/2, 20, "Finance Department | Accounts Receivable Team")
        canvas.restoreState()

    doc.build(story, onFirstPage=add_footer, onLaterPages=add_footer)
    buffer.seek(0)
    return buffer.getvalue()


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
        q = q.filter(Transaction.reference_no.ilike(f"%{sys}%"))
    if bank:
        q = q.filter(Transaction.description.ilike(f"%{bank}%"))
    if start_date and end_date:
        q = q.filter(Transaction.entry_date.between(start_date, end_date))
    if terms and len(terms) > 0:
        q = q.filter(Transaction.term.in_(terms))
    if years and len(years) > 0:
        q = q.filter(Transaction.academic_year.in_(years))
    return q


_MAX_ROWS = 5000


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
    dir_future = in_background(fawry_bridge.get_students_by_ids, [sid]) if sid else None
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
    for t, s in rows:
        merged = fawry_bridge.merge_student_view(t.student_id, s, fawry_dir)
        row = {
            "Student ID": merged["id"], "Name": merged["name"], "Level": merged.get("level"), "College": merged["college"],
            "Is Sponsored": merged["is_sponsored"], "Sponsor Name": merged["sponsor_name"], 
            "Sibling ID": merged["sibling_id"], "General Notes": merged["general_notes"],
            "Ref No": t.reference_no, "Date": t.entry_date.isoformat() if hasattr(t.entry_date, 'isoformat') else str(t.entry_date),
            "Term": t.term, "Year": t.academic_year,
            "Type": t.transaction_type, "Description": t.description,
            "Debit": t.debit, "Credit": t.credit, "Currency": (t.currency or "EGP").upper(),
        }
        if is_staff:
            row["Internal Note"] = t.internal_note
        results.append(row)

    return {
        "transactions": results,
        "truncated": total_count > _MAX_ROWS,
        "total_count": total_count,
        # One entry per currency present; balances are never netted across currencies.
        "currency_totals": currency_totals,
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
    
    pdf_bytes = create_landscape_pdf(sid, student_name, student_college, rows, totals, student_level=student_level)
    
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
    data = []
    for t, s in rows:
        merged = fawry_bridge.merge_student_view(t.student_id, s, fawry_dir)
        row = {
            "Student ID": merged["id"], "Name": merged["name"], "Level": merged.get("level"), "College": merged["college"],
            "Is Sponsored": merged["is_sponsored"], "Sponsor Name": merged["sponsor_name"], 
            "Sibling ID": merged["sibling_id"], "General Notes": merged["general_notes"],
            "Ref No": t.reference_no, "Date": t.entry_date, "Term": t.term, "Year": t.academic_year,
            "Type": t.transaction_type, "Description": t.description,
            "Currency": (t.currency or "EGP").upper(), "Debit": t.debit, "Credit": t.credit,
        }
        if is_staff:
            row["Internal Note"] = t.internal_note
        data.append(row)
        
    df = pd.DataFrame(data)
    
    for tot in totals:
        total_row = {col: "" for col in df.columns}
        total_row.update({
            "Description": f"TOTALS ({tot['currency']}) | Balance {tot['net_balance']:,.2f}",
            "Currency": tot["currency"],
            "Debit": tot["total_debit"],
            "Credit": tot["total_credit"],
        })
        df.loc[len(df)] = total_row
    
    df = sanitize_dataframe_for_excel(df)
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Statement")

    xlsx_fname = safe_filename(f'SOA_{sid or "Search"}.xlsx', "SOA.xlsx")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{xlsx_fname}"'}
    )
