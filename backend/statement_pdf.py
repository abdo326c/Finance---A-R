"""Modern institutional PDF renderer for Nile University Student Statements of Account."""
from __future__ import annotations

import datetime
import io
from pathlib import Path
from typing import Any, Optional

from helpers import TUITION_TX_TYPES
from security import escape_pdf_text


def _calendar_sem_rank(term: str, year: int) -> int:
    """Chronological sort key within ledger academic_year ints: Spring < Summer < Fall."""
    order = {"Spring": 1, "Summer": 2, "Fall": 3}
    return int(year or 0) * 10 + order.get(str(term or "").strip().title(), 9)

_CURRENCY_ORDER = {"EGP": 0, "USD": 1}
_DISCOUNT_TYPES = frozenset({"Discount", "Bulk Scholarships", "Scholarship", "Scholarship Adjustment"})
_FEE_TYPES = frozenset({"Other Fees", "Bulk Other Fees"})
_PAYMENT_TYPES = frozenset({"Payment Receipt", "Bulk Payments", "Cash Receipt"})
_TUITION_TYPES = frozenset(TUITION_TX_TYPES)

_ASSET_LOGO = Path(__file__).resolve().parent / "assets" / "brand-emblem.png"
_FALLBACK_LOGO = Path(__file__).resolve().parents[1] / "frontend" / "public" / "brand-emblem.png"


def _resolve_logo_path() -> Optional[str]:
    for candidate in (_ASSET_LOGO, _FALLBACK_LOGO):
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return str(candidate)
        except OSError:
            continue
    return None


def _currency_totals_fallback(rows) -> list[dict]:
    acc: dict[str, list[float]] = {}
    for t, _ in rows:
        key = (getattr(t, "currency", None) or "EGP").upper()
        b = acc.setdefault(key, [0.0, 0.0])
        b[0] += float(getattr(t, "debit", 0.0) or 0.0)
        b[1] += float(getattr(t, "credit", 0.0) or 0.0)
    out = []
    for cur in sorted(acc, key=lambda c: (_CURRENCY_ORDER.get(c, 99), c)):
        td, tc = round(acc[cur][0], 2), round(acc[cur][1], 2)
        out.append({"currency": cur, "total_debit": td, "total_credit": tc, "net_balance": round(td - tc, 2)})
    return out


def _group_by_currency(rows, totals):
    groups: dict[str, list] = {}
    for pair in rows:
        groups.setdefault((getattr(pair[0], "currency", None) or "EGP").upper(), []).append(pair)
    order = [tot["currency"] for tot in totals]
    order += sorted(c for c in groups if c not in order)
    return [(cur, groups[cur]) for cur in order if cur in groups]


def _category_meta(tx_type: str) -> tuple[str, str]:
    """Return (display_label, hex_color) for a transaction_type."""
    t = str(tx_type or "").strip()
    if t in ("Invoice", "Bulk Invoices (Tuition)"):
        return "Tuition", "#1e3a5f"
    if t in ("Credit Hours Adjustment", "Credit Hours Adjustments"):
        return "Credit Adj.", "#b45309"
    if t in _FEE_TYPES:
        return "Other Fees", "#475569"
    if t in _DISCOUNT_TYPES:
        return "Scholarship", "#0f766e"
    if t in _PAYMENT_TYPES:
        return "Payment", "#15803d"
    if "Adjustment" in t:
        return "Adjustment", "#6d28d9"
    return (t[:18] if t else "Entry"), "#334155"


def _format_description_html(tx_type: str, raw_desc: str, hours_change: float = 0.0) -> str:
    """Format raw transaction descriptions cleanly for two-line Paragraph rendering."""
    text = str(raw_desc or "").strip()
    if not text:
        return f"<font color='#334155'>{escape_pdf_text(tx_type or 'Transaction')}</font>"

    if " | Bank: " in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        primary = escape_pdf_text(parts[0])
        detail = " &middot; ".join(escape_pdf_text(p) for p in parts[1:])
        return (
            f"<b><font color='#0f172a'>{primary}</font></b>"
            + (f"<br/><font size='7.6' color='#64748b'>{detail}</font>" if detail else "")
        )

    safe_main = escape_pdf_text(text)
    if abs(float(hours_change or 0.0)) > 0.01 and "CH" not in text.upper() and "HR" not in text.upper():
        return (
            f"<font color='#0f172a'>{safe_main}</font>"
            f"<br/><font size='7.6' color='#64748b'>{hours_change:+.1f} Credit Hour(s)</font>"
        )
    return f"<font color='#0f172a'>{safe_main}</font>"


def _format_balance_str(val: float, cur: str) -> str:
    if val > 0.005:
        return f"{val:,.2f} {cur}"
    if val < -0.005:
        return f"({abs(val):,.2f}) {cur}"
    return f"0.00 {cur}"


def _standing_badge_colors(is_held: bool, totals: list[dict]) -> tuple[str, str, str, str]:
    """Return (label, fg_hex, bg_hex, border_hex) for overall account standing."""
    if is_held:
        return "FINANCIAL HOLD", "#991b1b", "#fef2f2", "#fca5a5"
    if any(t["net_balance"] > 0.005 for t in totals):
        return "BALANCE DUE", "#b91c1c", "#fef2f2", "#fecaca"
    if any(t["net_balance"] < -0.005 for t in totals):
        return "CREDIT BALANCE", "#0369a1", "#f0f9ff", "#bae6fd"
    return "ACCOUNT SETTLED", "#15803d", "#f0fdf4", "#bbf7d0"


def create_landscape_pdf(
    student_id,
    student_name,
    student_college,
    rows,
    totals,
    student_level=None,
    *,
    student_meta: Optional[dict[str, Any]] = None,
    workspace: Optional[str] = None,
    is_held: bool = False,
    date_range: Optional[tuple[Optional[str], Optional[str]]] = None,
) -> bytes:
    """Render an institutional landscape Student Statement of Account PDF."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfgen import canvas as pdf_canvas
    from reportlab.platypus import (
        HRFlowable,
        Image,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    page_w, page_h = landscape(letter)
    left_margin = 28
    right_margin = 28
    usable_w = page_w - left_margin - right_margin  # 736pt

    # Palette adapts subtly to PG (Warm Copper accent + Slate Navy) vs UG (Oxford Navy accent)
    ws_norm = str(workspace or student_level or "pg").strip().lower()
    is_pg = ws_norm == "pg"
    navy_hex = "#0f172a"
    brand_primary_hex = "#162d4c" if not is_pg else "#1e293b"
    accent_hex = "#b45309" if is_pg else "#1e40af"
    slate_muted = "#64748b"
    border_hex = "#cbd5e1"
    soft_border = "#e2e8f0"
    subtle_bg = "#f8fafc"

    today = datetime.date.today()
    stmt_ref = f"SOA-{student_id}-{today.strftime('%Y%m%d')}"

    class _NumberedCanvas(pdf_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states: list[dict] = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            num_pages = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                self._draw_footer(num_pages)
                super().showPage()
            super().save()

        def _draw_footer(self, total_pages: int):
            self.saveState()
            y_line = 28
            self.setStrokeColor(colors.HexColor(soft_border))
            self.setLineWidth(0.6)
            self.line(left_margin, y_line, page_w - right_margin, y_line)

            self.setFont("Helvetica", 7.8)
            self.setFillColor(colors.HexColor(slate_muted))
            self.drawString(left_margin, 15, "Nile University  |  Finance Department  |  Accounts Receivable Office")
            self.drawCentredString(page_w / 2, 15, f"Student ID: {student_id}  |  {stmt_ref}")
            self.drawRightString(page_w - right_margin, 15, f"Page {self._pageNumber} of {total_pages}")
            self.restoreState()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        leftMargin=left_margin,
        rightMargin=right_margin,
        topMargin=18,
        bottomMargin=32,
        pageCompression=1,
    )

    styles = getSampleStyleSheet()
    kicker_st = ParagraphStyle(
        "Kicker",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.2,
        leading=10,
        textColor=colors.HexColor(accent_hex),
    )
    title_st = ParagraphStyle(
        "DocTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=17.5,
        leading=21,
        textColor=colors.HexColor(navy_hex),
    )
    sub_st = ParagraphStyle(
        "DocSub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.6,
        leading=11,
        textColor=colors.HexColor(slate_muted),
    )
    meta_right_st = ParagraphStyle(
        "MetaRight",
        parent=styles["Normal"],
        fontSize=8.3,
        leading=12,
        alignment=TA_RIGHT,
        textColor=colors.HexColor("#334155"),
    )
    card_lbl_st = ParagraphStyle(
        "CardLbl",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.2,
        leading=9,
        textColor=colors.HexColor(slate_muted),
    )
    card_val_st = ParagraphStyle(
        "CardVal",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=11.5,
        leading=14.5,
        textColor=colors.HexColor(navy_hex),
    )
    card_sub_st = ParagraphStyle(
        "CardSub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.4,
        leading=10,
        textColor=colors.HexColor(slate_muted),
    )
    profile_st = ParagraphStyle(
        "ProfileInfo",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12.5,
        textColor=colors.HexColor("#1e293b"),
    )
    tbl_hdr_left = ParagraphStyle(
        "TblHdrL",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.0,
        leading=10,
        alignment=TA_LEFT,
        textColor=colors.white,
    )
    tbl_hdr_right = ParagraphStyle(
        "TblHdrR",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.0,
        leading=10,
        alignment=TA_RIGHT,
        textColor=colors.white,
    )
    cell_left = ParagraphStyle("CellL", parent=styles["Normal"], fontSize=8.3, leading=11, alignment=TA_LEFT)
    cell_cat = ParagraphStyle("CellCat", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.0, leading=10.5, alignment=TA_LEFT)
    cell_right = ParagraphStyle("CellR", parent=styles["Normal"], fontSize=8.3, leading=11, alignment=TA_RIGHT, textColor=colors.HexColor("#0f172a"))
    cell_center = ParagraphStyle("CellC", parent=styles["Normal"], fontSize=8.1, leading=11, alignment=TA_CENTER, textColor=colors.HexColor("#334155"))
    sec_title_st = ParagraphStyle("SecTitle", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9.2, leading=12, textColor=colors.HexColor(brand_primary_hex))
    note_st = ParagraphStyle("Notice", parent=styles["Normal"], fontSize=7.8, leading=11, textColor=colors.HexColor("#475569"))

    totals_list = totals if totals else _currency_totals_fallback(rows)
    totals_by_cur = {tot["currency"]: tot for tot in totals_list}
    groups = _group_by_currency(rows, totals_list)

    # Period & Term Summary
    seen_terms: list[tuple[str, int]] = []
    for t, _ in rows:
        key = (str(getattr(t, "term", "") or ""), int(getattr(t, "academic_year", 0) or 0))
        if key[0] and key not in seen_terms:
            seen_terms.append(key)
    seen_terms.sort(key=lambda s: _calendar_sem_rank(s[0], s[1]))
    terms_display = "  |  ".join(f"{tm} {yr}" for tm, yr in seen_terms) if seen_terms else "All Terms"
    if date_range and (date_range[0] or date_range[1]):
        terms_display += f"  ({date_range[0] or 'Start'} to {date_range[1] or 'Present'})"

    story: list[Any] = []

    # ── 1. Institutional Header Banner ───────────────────────────────
    module_label = "Postgraduate (PG) Accounts Receivable" if is_pg else "Undergraduate (UG) Accounts Receivable"
    logo_path = _resolve_logo_path()
    title_block = [
        Paragraph("NILE UNIVERSITY  &middot;  FINANCE DEPARTMENT", kicker_st),
        Paragraph("Official Student Statement of Account", title_st),
        Paragraph(f"{module_label}  &middot;  Tuition &amp; Fee Ledger", sub_st),
    ]
    if logo_path:
        try:
            logo_img = Image(logo_path, width=38, height=38)
            left_hdr: Any = Table([[logo_img, title_block]], colWidths=[46, 420])
            left_hdr.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]))
        except Exception:
            left_hdr = title_block
    else:
        left_hdr = title_block

    badge_text, badge_fg, badge_bg, badge_bd = _standing_badge_colors(is_held, totals_list)
    badge_st = ParagraphStyle(
        "StandingBadge",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.0,
        leading=10,
        alignment=TA_CENTER,
        textColor=colors.HexColor(badge_fg),
    )
    badge_tbl = Table([[Paragraph(badge_text, badge_st)]], colWidths=[122])
    badge_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(badge_bg)),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.HexColor(badge_bd)),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
    ]))

    right_meta = Table(
        [
            [badge_tbl],
            [Paragraph(
                f"<b>Statement Date:</b> {today.strftime('%d %B %Y')}<br/>"
                f"<b>Statement Ref:</b> {escape_pdf_text(stmt_ref)}<br/>"
                f"<b>Transactions:</b> {len(rows)}",
                meta_right_st,
            )],
        ],
        colWidths=[240],
    )
    right_meta.setStyle(TableStyle([
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    hdr_table = Table([[left_hdr, right_meta]], colWidths=[usable_w - 250, 250])
    hdr_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(hdr_table)
    story.append(HRFlowable(width="100%", thickness=1.8, color=colors.HexColor(accent_hex), spaceBefore=3, spaceAfter=7))

    # ── 2. Student Profile Card ──────────────────────────────────────
    meta = student_meta or {}
    program = str(meta.get("program") or "").strip()
    nationality = str(meta.get("nationality") or "").strip()
    email = str(meta.get("email") or "").strip()
    sponsor = str(meta.get("sponsor_name") or "").strip() if meta.get("is_sponsored") else ""
    total_hours = round(sum(float(getattr(t, "hours_change", 0.0) or 0.0) for t, _ in rows), 2)

    col_lvl = f"{escape_pdf_text(student_college)}{f' ({escape_pdf_text(student_level)})' if student_level else ''}"
    left_prof = (
        f"<b>Student Name:</b> {escape_pdf_text(student_name)}<br/>"
        f"<b>Student ID:</b> {student_id}<br/>"
        f"<b>College / Level:</b> {col_lvl}"
        + (f"<br/><b>Program:</b> {escape_pdf_text(program)}" if program else "")
    )
    right_lines = [f"<b>Included Terms:</b> {escape_pdf_text(terms_display)}"]
    if nationality:
        right_lines.append(f"<b>Nationality:</b> {escape_pdf_text(nationality)}")
    if email:
        right_lines.append(f"<b>Email:</b> {escape_pdf_text(email)}")
    if sponsor:
        right_lines.append(f"<b>Sponsor:</b> {escape_pdf_text(sponsor)}")
    if abs(total_hours) > 0.01:
        right_lines.append(f"<b>Billed Credit Hours:</b> {total_hours:g} CH")

    profile_tbl = Table(
        [[Paragraph(left_prof, profile_st), Paragraph("<br/>".join(right_lines), profile_st)]],
        colWidths=[usable_w * 0.48, usable_w * 0.52],
    )
    profile_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(subtle_bg)),
        ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor(soft_border)),
        ("LINEBEFORE", (0, 0), (0, -1), 3.0, colors.HexColor(accent_hex)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 5.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5.5),
    ]))
    story.append(profile_tbl)
    story.append(Spacer(1, 6))

    # ── 3. Per-Currency Executive Summary Strip ──────────────────────
    for cur, group in groups:
        tot = totals_by_cur.get(cur) or _currency_totals_fallback(group)[0]
        tuition_ch = 0.0
        fees_ch = 0.0
        other_ch = 0.0
        discounts = 0.0
        payments = 0.0
        pay_count = 0

        for t, _ in group:
            tt = str(getattr(t, "transaction_type", "") or "").strip()
            dr = float(getattr(t, "debit", 0.0) or 0.0)
            cr = float(getattr(t, "credit", 0.0) or 0.0)
            if tt in _DISCOUNT_TYPES:
                discounts += cr - dr
            elif tt in _PAYMENT_TYPES:
                payments += cr - dr
                if cr - dr > 0.005:
                    pay_count += 1
            elif tt in _FEE_TYPES:
                fees_ch += dr - cr
            elif tt in _TUITION_TYPES:
                tuition_ch += dr - cr
            else:
                other_ch += dr - cr

        gross_charges = round(tuition_ch + fees_ch + max(0.0, other_ch), 2)
        discounts = round(discounts, 2)
        payments = round(payments, 2)
        bal = tot["net_balance"]

        if bal > 0.005:
            bal_lbl = f"BALANCE DUE ({cur})"
            bal_bg, bal_bd, bal_fg = "#fef2f2", "#fecaca", "#b91c1c"
        elif bal < -0.005:
            bal_lbl = f"CREDIT BALANCE ({cur})"
            bal_bg, bal_bd, bal_fg = "#f0f9ff", "#bae6fd", "#0369a1"
        else:
            bal_lbl = f"SETTLED ({cur})"
            bal_bg, bal_bd, bal_fg = "#f0fdf4", "#bbf7d0", "#15803d"

        disc_pct = (discounts / tuition_ch * 100.0) if tuition_ch > 0.01 and discounts > 0.01 else 0.0
        bal_val_st = ParagraphStyle(f"BV_{cur}", parent=card_val_st, textColor=colors.HexColor(bal_fg))
        bal_lbl_st = ParagraphStyle(f"BL_{cur}", parent=card_lbl_st, textColor=colors.HexColor(bal_fg))

        kpi_w = usable_w / 4.0
        kpi_tbl = Table(
            [[
                [
                    Paragraph(f"TOTAL CHARGES ({cur})", card_lbl_st),
                    Paragraph(f"{gross_charges:,.2f} {cur}", card_val_st),
                    Paragraph(f"Tuition: {tuition_ch:,.2f} &middot; Fees: {fees_ch:,.2f}", card_sub_st),
                ],
                [
                    Paragraph(f"SCHOLARSHIPS / WAIVERS ({cur})", card_lbl_st),
                    Paragraph(f"{discounts:,.2f} {cur}", card_val_st),
                    Paragraph(f"{disc_pct:.1f}% of tuition" if disc_pct > 0 else "No waivers applied", card_sub_st),
                ],
                [
                    Paragraph(f"PAYMENTS RECEIVED ({cur})", card_lbl_st),
                    Paragraph(f"{payments:,.2f} {cur}", card_val_st),
                    Paragraph(f"{pay_count} posted payment(s)", card_sub_st),
                ],
                [
                    Paragraph(bal_lbl, bal_lbl_st),
                    Paragraph(_format_balance_str(bal, cur), bal_val_st),
                    Paragraph(
                        "Payable upon due date" if bal > 0.005 else ("Credit carried forward" if bal < -0.005 else "Cleared in full"),
                        card_sub_st,
                    ),
                ],
            ]],
            colWidths=[kpi_w] * 4,
        )
        kpi_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (2, 0), colors.HexColor("#ffffff")),
            ("BACKGROUND", (3, 0), (3, 0), colors.HexColor(bal_bg)),
            ("BOX", (0, 0), (2, 0), 0.7, colors.HexColor(soft_border)),
            ("INNERGRID", (0, 0), (2, 0), 0.7, colors.HexColor(soft_border)),
            ("BOX", (3, 0), (3, 0), 1.0, colors.HexColor(bal_bd)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ]))
        story.append(kpi_tbl)
        story.append(Spacer(1, 5))

    # ── 4. Semester Breakdown (when 2+ semester-currency buckets) ──
    sem_acc: dict[tuple[str, int, str], dict[str, float]] = {}
    for t, _ in rows:
        cur = (getattr(t, "currency", None) or "EGP").upper()
        tm = str(getattr(t, "term", "") or "")
        yr = int(getattr(t, "academic_year", 0) or 0)
        b = sem_acc.setdefault((tm, yr, cur), {"charges": 0.0, "discounts": 0.0, "payments": 0.0, "debit": 0.0, "credit": 0.0})
        tt = str(getattr(t, "transaction_type", "") or "").strip()
        dr = float(getattr(t, "debit", 0.0) or 0.0)
        cr = float(getattr(t, "credit", 0.0) or 0.0)
        b["debit"] += dr
        b["credit"] += cr
        if tt in _DISCOUNT_TYPES:
            b["discounts"] += cr - dr
        elif tt in _PAYMENT_TYPES:
            b["payments"] += cr - dr
        else:
            b["charges"] += dr - cr

    if len(sem_acc) > 1:
        sem_rows_data: list[list[Any]] = [[
            Paragraph("Semester", tbl_hdr_left),
            Paragraph("Currency", ParagraphStyle("SH_C", parent=tbl_hdr_left, alignment=TA_CENTER)),
            Paragraph("Charges", tbl_hdr_right),
            Paragraph("Scholarships", tbl_hdr_right),
            Paragraph("Payments", tbl_hdr_right),
            Paragraph("Net Balance", tbl_hdr_right),
            Paragraph("Standing", ParagraphStyle("SH_S", parent=tbl_hdr_left, alignment=TA_CENTER)),
        ]]
        ordered_sems = sorted(sem_acc.items(), key=lambda kv: (_calendar_sem_rank(kv[0][0], kv[0][1]), _CURRENCY_ORDER.get(kv[0][2], 99)))
        for (tm, yr, cur), b in ordered_sems:
            net_b = round(b["debit"] - b["credit"], 2)
            if net_b > 0.005:
                st_lbl, st_clr = "Balance Due", "#b91c1c"
            elif net_b < -0.005:
                st_lbl, st_clr = "Credit", "#0369a1"
            else:
                st_lbl, st_clr = "Paid", "#15803d"
            sem_rows_data.append([
                Paragraph(f"<b>{escape_pdf_text(tm)} {yr}</b>", cell_left),
                Paragraph(cur, cell_center),
                Paragraph(f"{b['charges']:,.2f}", cell_right),
                Paragraph(f"{b['discounts']:,.2f}" if b["discounts"] > 0.005 else "&mdash;", cell_right),
                Paragraph(f"{b['payments']:,.2f}" if b["payments"] > 0.005 else "&mdash;", cell_right),
                Paragraph(f"<b>{_format_balance_str(net_b, cur)}</b>", ParagraphStyle("SNB", parent=cell_right, textColor=colors.HexColor(st_clr))),
                Paragraph(f"<b>{st_lbl}</b>", ParagraphStyle("SST", parent=cell_center, textColor=colors.HexColor(st_clr))),
            ])
        sem_tbl = Table(sem_rows_data, colWidths=[124, 62, 110, 110, 110, 130, 90], repeatRows=1)
        sem_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(brand_primary_hex)),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor(subtle_bg)]),
            ("LINEBELOW", (0, 1), (-1, -1), 0.5, colors.HexColor(soft_border)),
            ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor(border_hex)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ]))
        story.append(Paragraph("Semester Summary Breakdown", sec_title_st))
        story.append(Spacer(1, 4))
        story.append(sem_tbl)
        story.append(Spacer(1, 7))

    # ── 5. Detailed Transaction Ledger (per-currency sections + running balance) ──
    story.append(Paragraph("Detailed Transaction Ledger", sec_title_st))
    story.append(Spacer(1, 4))

    col_widths = [64, 76, 78, 214, 72, 76, 76, 80]  # sum = 736pt
    table_data: list[list[Any]] = [[
        Paragraph("Date", tbl_hdr_left),
        Paragraph("Reference", tbl_hdr_left),
        Paragraph("Category", tbl_hdr_left),
        Paragraph("Description", tbl_hdr_left),
        Paragraph("Semester", tbl_hdr_left),
        Paragraph("Charge (Dr)", tbl_hdr_right),
        Paragraph("Credit (Cr)", tbl_hdr_right),
        Paragraph("Running Bal.", tbl_hdr_right),
    ]]

    mixed = len(groups) > 1
    tx_rows: list[int] = []
    section_rows: list[int] = []
    total_rows: list[int] = []
    balance_rows: list[tuple[int, float]] = []
    keep_together: list[tuple[int, int]] = []

    for cur, group in groups:
        sec_idx = len(table_data)
        section_rows.append(sec_idx)
        table_data.append([
            Paragraph(
                f"<b>{cur} Ledger</b> &nbsp;<font size='7.8' color='#64748b'>({len(group)} transaction{'s' if len(group) != 1 else ''})</font>",
                ParagraphStyle(f"SecHdr_{cur}", parent=styles["Normal"], fontSize=8.8, textColor=colors.HexColor(navy_hex)),
            ),
            "", "", "", "", "", "", "",
        ])

        running = 0.0
        for t, _ in group:
            dt_val = getattr(t, "entry_date", "")
            tx_date = dt_val.strftime("%Y-%m-%d") if hasattr(dt_val, "strftime") else str(dt_val)[:10]
            dr = float(getattr(t, "debit", 0.0) or 0.0)
            cr = float(getattr(t, "credit", 0.0) or 0.0)
            running = round(running + dr - cr, 2)

            cat_label, cat_color = _category_meta(getattr(t, "transaction_type", ""))
            desc_html = _format_description_html(
                getattr(t, "transaction_type", ""),
                getattr(t, "description", "") or "",
                float(getattr(t, "hours_change", 0.0) or 0.0),
            )
            sem_str = f"{escape_pdf_text(getattr(t, 'term', ''))} {getattr(t, 'academic_year', '')}"

            tx_rows.append(len(table_data))
            table_data.append([
                Paragraph(escape_pdf_text(tx_date), cell_left),
                Paragraph(f"<font size='7.8' color='#334155'>{escape_pdf_text(getattr(t, 'reference_no', ''))}</font>", cell_left),
                Paragraph(f"<font color='{cat_color}'>{escape_pdf_text(cat_label)}</font>", cell_cat),
                Paragraph(desc_html, cell_left),
                Paragraph(sem_str, cell_left),
                Paragraph(f"{dr:,.2f}" if dr > 0.005 else "&mdash;", cell_right),
                Paragraph(f"<font color='#15803d'>{cr:,.2f}</font>" if cr > 0.005 else "&mdash;", cell_right),
                Paragraph(f"<b>{_format_balance_str(running, cur)}</b>", cell_right),
            ])

        block_tail = len(table_data) - 1
        tot = totals_by_cur.get(cur) or _currency_totals_fallback(group)[0]

        total_rows.append(len(table_data))
        table_data.append([
            Paragraph(f"<b>Subtotal ({cur})</b>", ParagraphStyle(f"TotL_{cur}", parent=cell_left, fontName="Helvetica-Bold")),
            "", "", "", "",
            Paragraph(f"<b>{tot['total_debit']:,.2f} {cur}</b>", cell_right),
            Paragraph(f"<b>{tot['total_credit']:,.2f} {cur}</b>", cell_right),
            Paragraph(f"<b>{_format_balance_str(tot['net_balance'], cur)}</b>", cell_right),
        ])

        bal = tot["net_balance"]
        if bal > 0.005:
            bal_caption, bal_clr = f"Closing Balance Due ({cur})", "#b91c1c"
        elif bal < -0.005:
            bal_caption, bal_clr = f"Closing Credit Balance ({cur})", "#0369a1"
        else:
            bal_caption, bal_clr = f"Closing Balance ({cur}) — Settled", "#15803d"

        balance_rows.append((len(table_data), bal))
        table_data.append([
            Paragraph(f"<b>{bal_caption}</b>", ParagraphStyle(f"BalL_{cur}", parent=cell_left, fontName="Helvetica-Bold", fontSize=8.8, textColor=colors.HexColor(bal_clr))),
            "", "", "", "", "", "",
            Paragraph(f"<b>{_format_balance_str(bal, cur)}</b>", ParagraphStyle(f"BalR_{cur}", parent=cell_right, fontName="Helvetica-Bold", fontSize=9.2, textColor=colors.HexColor(bal_clr))),
        ])
        keep_start = sec_idx if len(group) <= 8 else block_tail
        keep_together.append((keep_start, len(table_data) - 1))

    ledger_tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
    t_style: list[Any] = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(navy_hex)),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, 0), 7),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor(border_hex)),
    ]

    for first, last in keep_together:
        t_style.append(("NOSPLIT", (0, first), (-1, last)))

    for r in section_rows:
        t_style.extend([
            ("SPAN", (0, r), (-1, r)),
            ("BACKGROUND", (0, r), (-1, r), colors.HexColor("#eef2f7")),
            ("LINEABOVE", (0, r), (-1, r), 1.0, colors.HexColor(brand_primary_hex)),
            ("LINEBELOW", (0, r), (-1, r), 0.6, colors.HexColor(border_hex)),
            ("TOPPADDING", (0, r), (-1, r), 5.5),
            ("BOTTOMPADDING", (0, r), (-1, r), 5.5),
        ])

    for n, r in enumerate(tx_rows):
        t_style.extend([
            ("LINEBELOW", (0, r), (-1, r), 0.45, colors.HexColor(soft_border)),
            ("TOPPADDING", (0, r), (-1, r), 5),
            ("BOTTOMPADDING", (0, r), (-1, r), 5),
            ("BACKGROUND", (0, r), (-1, r), colors.HexColor(subtle_bg) if n % 2 == 1 else colors.white),
        ])

    for r in total_rows:
        t_style.extend([
            ("SPAN", (0, r), (4, r)),
            ("BACKGROUND", (0, r), (-1, r), colors.HexColor("#f1f5f9")),
            ("LINEABOVE", (0, r), (-1, r), 0.9, colors.HexColor(border_hex)),
            ("LINEBELOW", (0, r), (-1, r), 0.6, colors.HexColor(border_hex)),
            ("TOPPADDING", (0, r), (-1, r), 5.5),
            ("BOTTOMPADDING", (0, r), (-1, r), 5.5),
        ])

    for r, bal in balance_rows:
        if bal > 0.005:
            bg, bd = "#fef2f2", "#fecaca"
        elif bal < -0.005:
            bg, bd = "#f0f9ff", "#bae6fd"
        else:
            bg, bd = "#f0fdf4", "#bbf7d0"
        t_style.extend([
            ("SPAN", (0, r), (6, r)),
            ("BACKGROUND", (0, r), (-1, r), colors.HexColor(bg)),
            ("LINEBELOW", (0, r), (-1, r), 1.0, colors.HexColor(bd)),
            ("TOPPADDING", (0, r), (-1, r), 6.5),
            ("BOTTOMPADDING", (0, r), (-1, r), 6.5),
        ])

    ledger_tbl.setStyle(TableStyle(t_style))
    story.append(ledger_tbl)
    story.append(Spacer(1, 10))

    # ── 6. Explanatory Notes Footer Box ──────────────────────────────
    notes = [
        "This statement reflects official posted charges, approved scholarships/waivers, and cleared payments recorded as of the statement date."
    ]
    if mixed:
        notes.append(
            "Balances are tracked and reported separately per transaction currency (EGP and USD) and are never netted across currencies."
        )
    notes.append("For billing inquiries or official stamping, please contact the Finance Department — Accounts Receivable Office.")

    note_tbl = Table(
        [[Paragraph("<b>Notes &amp; Verification:</b> " + " ".join(notes), note_st)]],
        colWidths=[usable_w],
    )
    note_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(subtle_bg)),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor(soft_border)),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(note_tbl)

    doc.build(story, canvasmaker=_NumberedCanvas)
    buffer.seek(0)
    return buffer.getvalue()
