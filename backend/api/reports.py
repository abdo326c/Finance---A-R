import os
import io
from types import SimpleNamespace
import pandas as pd
from typing import Any, List, Optional
from fastapi import APIRouter, Depends, Query, Response, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text, bindparam

from models import get_db
from api.auth import get_current_user
import fawry_bridge
from linked_payments import get_linked_payments, totals_by_student_currency
from helpers import (
    get_active_academic_period,
    get_usd_to_egp_rate,
    infer_student_level,
    is_egyptian_nationality,
    load_policy_map_for_year,
    resolve_student_tuition_rates,
    tx_year_to_academic_year_label,
)
from export_utils import dataframe_to_compressed_excel
from security import safe_filename, sanitize_dataframe_for_excel

router = APIRouter()

FORMATS = [
    "Accounting Summary",
    "Full Detailed Log",
    "Period Closing (Activity Summary)",
    "Student Academic Status Report",
]

# Row-level reports can run to tens of thousands of rows. The screen shows the
# first VIEW_ROW_LIMIT of them (with the full count and EGP totals); the Excel
# download always has every row.
VIEW_CAPPED_FORMATS = {"Full Detailed Log"}
VIEW_ROW_LIMIT = max(100, int(os.getenv("REPORT_VIEW_ROW_LIMIT", "10000")))


def fetch_df(db: Session, sql, params):
    result = db.execute(sql, params)
    rows = result.fetchall()
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=list(result.keys()))

def _overlay_and_filter_report_df(
    df: pd.DataFrame,
    cols: List[str],
    id_col: str,
    name_col: Optional[str] = "Student Name",
    college_col: Optional[str] = "College",
    program_col: Optional[str] = None,
    email_col: Optional[str] = None,
) -> pd.DataFrame:
    if df.empty or id_col not in df.columns:
        return df
    sids = pd.to_numeric(df[id_col], errors="coerce")
    target_ids = sorted({int(x) for x in sids.dropna()})
    fawry_dir = fawry_bridge.get_students_by_ids(target_ids) if target_ids else {}
    if fawry_dir:
        if name_col and name_col in df.columns:
            df[name_col] = [
                (fawry_dir[int(sid)].full_name or cur) if pd.notna(sid) and int(sid) in fawry_dir else cur
                for sid, cur in zip(sids, df[name_col])
            ]
        if college_col and college_col in df.columns:
            df[college_col] = [
                (fawry_dir[int(sid)].college or cur) if pd.notna(sid) and int(sid) in fawry_dir else cur
                for sid, cur in zip(sids, df[college_col])
            ]
        if program_col and program_col in df.columns:
            df[program_col] = [
                (fawry_dir[int(sid)].program if fawry_dir[int(sid)].program is not None else cur)
                if pd.notna(sid) and int(sid) in fawry_dir
                else cur
                for sid, cur in zip(sids, df[program_col])
            ]
        if email_col and email_col in df.columns:
            df[email_col] = [
                (fawry_dir[int(sid)].email or cur) if pd.notna(sid) and int(sid) in fawry_dir else cur
                for sid, cur in zip(sids, df[email_col])
            ]
    if cols and college_col and college_col in df.columns:
        df = df[df[college_col].isin(cols)].reset_index(drop=True)
    return df


def _attach_currency_and_egp_columns(
    df: pd.DataFrame,
    id_col: str,
    usd_to_egp: float,
    convert_cols: list[tuple[str, str]],
) -> pd.DataFrame:
    """Add Currency / FX Rate / '(EGP)' columns using each ROW's transaction currency.

    Rows come from SQL grouped (or listed) per transaction currency via a "_currency"
    helper column, so EGP fees and USD tuition of the same student are never mixed.
    """
    helper_cols = [c for c in ("_local_nationality", "_currency") if c in df.columns]
    if df.empty:
        return df.drop(columns=helper_cols) if helper_cols else df

    if "_currency" in df.columns:
        currencies = df["_currency"].fillna("EGP").astype(str).str.upper().replace({"": "EGP"}).tolist()
    else:
        currencies = ["EGP"] * len(df)
    df = df.drop(columns=helper_cols)

    fx_rates = [float(usd_to_egp) if cur == "USD" else 1.0 for cur in currencies]
    df["Currency"] = currencies
    df["FX Rate"] = fx_rates
    fx_series = pd.Series(fx_rates, index=df.index, dtype="float64")
    for src_col, egp_col in convert_cols:
        if src_col in df.columns:
            df[egp_col] = (pd.to_numeric(df[src_col], errors="coerce").fillna(0.0) * fx_series).round(2)
    return df


def _fetch_student_summary_info(db: Session, ids: list[int]) -> dict[int, Any]:
    """Load local student attributes + latest status in 500-ID chunks."""
    if not ids:
        return {}
    info_sql = text("""
        WITH latest_status AS (
            SELECT student_id, status,
                   ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
            FROM student_statuses
        )
        SELECT s.id AS sid, s.name, s.level, s.college, s.email, s.nationality,
               s.admit_year, s.use_custom_rate, s.program, s.price_per_hr,
               COALESCE(ls.status, 'Not Set') AS status
        FROM students s
        LEFT JOIN latest_status ls ON ls.student_id = s.id AND ls.rn = 1
        WHERE s.id IN :ids
    """).bindparams(bindparam("ids", expanding=True))
    out: dict[int, Any] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in db.execute(info_sql, {"ids": chunk}).fetchall():
            out[int(r.sid)] = r
    return out


def _merge_linked_payments_summary(
    db: Session,
    df: pd.DataFrame,
    payments,
    common: dict,
    rep_format: str,
    id_col: str,
    pay_col: str,
    bal_col: str,
    zero_cols: list[str],
) -> pd.DataFrame:
    """Fold live Fawry/BM payments (payment_links) into a per-student-per-currency
    summary frame. Adds to the matching (student, currency) row, clones an existing
    row for a new currency, or creates a row for students with no SQL rows in range
    (honouring the same level/status filters)."""
    if not payments:
        return df
    totals = totals_by_student_currency(payments)
    if not totals:
        return df

    if not df.empty:
        df = df.copy()
        sid_series = pd.to_numeric(df[id_col], errors="coerce")
        cur_series = df["_currency"].fillna("EGP").astype(str).str.upper()
        existing_sids = {int(s) for s in sid_series.dropna()}
    else:
        sid_series = pd.Series(dtype="float64")
        cur_series = pd.Series(dtype="object")
        existing_sids = set()

    missing_sids = sorted({sid for (sid, _cur) in totals if sid not in existing_sids})
    info = _fetch_student_summary_info(db, missing_sids) if missing_sids else {}
    lvls = set(common["lvls"]) if common["l_cnt"] else None
    stats = set(common["stats"]) if common["s_cnt"] else None

    new_rows = []
    for (sid, cur), amt in totals.items():
        if not df.empty:
            mask = (sid_series == sid) & (cur_series == cur)
            if mask.any():
                idx = df.index[mask][0]
                df.at[idx, pay_col] = float(df.at[idx, pay_col] or 0.0) + amt
                df.at[idx, bal_col] = float(df.at[idx, bal_col] or 0.0) - amt
                continue
            any_row = df.index[sid_series == sid]
            if len(any_row) > 0:
                clone = df.loc[any_row[0]].to_dict()
                for c in zero_cols:
                    if c in clone:
                        clone[c] = 0.0
                clone["_currency"] = cur
                clone[pay_col] = amt
                clone[bal_col] = -amt
                new_rows.append(clone)
                continue

        st = info.get(sid)
        level = st.level if st else None
        status = st.status if st else "Not Set"
        if lvls is not None and level not in lvls:
            continue
        if stats is None and status == "Test":
            continue
        if stats is not None and status not in stats:
            continue

        if rep_format == "Accounting Summary":
            row: dict[str, Any] = {
                id_col: sid,
                "Student Name": st.name if st else None,
                "Level": level,
                "College": st.college if st else None,
                "Email": st.email if st else None,
                "_local_nationality": st.nationality if st else None,
                "_admit_year": st.admit_year if st else None,
                "_use_custom_rate": st.use_custom_rate if st else False,
                "_local_program": st.program if st else None,
                "_currency": cur,
                "Current Status": status,
                "Price/Hr": float(st.price_per_hr or 0.0) if st else 0.0,
            }
        else:
            row = {
                id_col: sid,
                "Student Name": st.name if st else None,
                "Level": level,
                "College": st.college if st else None,
                "_local_nationality": st.nationality if st else None,
                "_currency": cur,
                "Current Status": status,
            }
        for c in zero_cols:
            row[c] = 0.0
        row[pay_col] = amt
        row[bal_col] = -amt
        new_rows.append(row)

    if new_rows:
        extra = pd.DataFrame(new_rows)
        df = extra if df.empty else pd.concat([df, extra], ignore_index=True)
        df["_sort_sid"] = pd.to_numeric(df[id_col], errors="coerce")
        df = df.sort_values(["_sort_sid", "_currency"], kind="stable").drop(columns=["_sort_sid"]).reset_index(drop=True)
    return df


def _append_totals_row(df: pd.DataFrame, num_cols: list[str], egp_cols: list[str]) -> pd.DataFrame:
    """Append a TOTAL row. Native-currency columns are only totalled when every row
    shares one currency; the '(EGP)' columns are always totalled."""
    single_currency = "Currency" not in df.columns or df["Currency"].nunique() <= 1
    totals = {}
    for c in df.columns:
        if c in egp_cols or (c in num_cols and single_currency):
            totals[c] = df[c].sum()
        elif c == "Student Name":
            totals[c] = "TOTAL" if single_currency else "TOTAL (EGP columns only; mixed currencies)"
        else:
            totals[c] = ""
    df = pd.concat([df, pd.DataFrame([totals])], ignore_index=True)
    for col in num_cols + egp_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _append_linked_payment_log_rows(db, df, common, terms, years, start_date, end_date) -> pd.DataFrame:
    """Add live Fawry payments to the Full Detailed Log, honouring the same
    level/status filters as the SQL part."""
    has_dates = bool(start_date and end_date)
    payments = get_linked_payments(
        db, terms=terms or None, years=years or None,
        start_date=start_date if has_dates else None,
        end_date=end_date if has_dates else None,
    )
    if not payments:
        return df
    ids = sorted({p.student_id for p in payments})
    info = _fetch_student_summary_info(db, ids)
    lvls = set(common["lvls"]) if common["l_cnt"] else None
    stats = set(common["stats"]) if common["s_cnt"] else None
    new_rows = []
    for p in payments:
        st = info.get(p.student_id)
        level = st.level if st else None
        status = st.status if st else "Not Set"
        if lvls is not None and level not in lvls:
            continue
        if stats is None and status == "Test":
            continue
        if stats is not None and status not in stats:
            continue
        new_rows.append({
            "Student ID": p.student_id, "Student Name": st.name if st else None,
            "Level": level, "College": st.college if st else None,
            "_local_nationality": st.nationality if st else None,
            "Current Status": status, "Ref No": p.reference_no, "Date": p.entry_date,
            "Term": p.term, "Year": p.academic_year, "Description": p.description,
            "Hours": 0.0, "Debit": 0.0, "Credit": p.credit, "_currency": p.currency,
        })
    if not new_rows:
        return df
    extra = pd.DataFrame(new_rows)
    df = extra if df.empty else pd.concat([df, extra[df.columns]], ignore_index=True)
    df["_d"] = pd.to_datetime(df["Date"], errors="coerce")
    df = df.sort_values(["Student ID", "_d"], ascending=[True, False], kind="stable").drop(columns=["_d"]).reset_index(drop=True)
    return df


def generate_report_df(
    db: Session,
    rep_format: str,
    cols: List[str] = [],
    terms: List[str] = [],
    years: List[int] = [],
    stats: List[str] = [],
    levels: List[str] = [],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
) -> pd.DataFrame:
    
    common = {
        "t_cnt": len(terms),  "trms": tuple(terms) if terms else ("",),
        "y_cnt": len(years),  "yrs":  tuple(years) if years else (-1,),
        "s_cnt": len(stats),  "stats":tuple(stats) if stats else ("",),
        "l_cnt": len(levels), "lvls": tuple(levels) if levels else ("",),
    }

    if rep_format == "Student Academic Status Report":
        sql = text("""
            WITH latest_status AS (
                SELECT student_id, status,
                       ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
                FROM student_statuses
            )
            SELECT ss.student_id AS "Student ID", s.name AS "Student Name",
                s.level AS "Level", s.college AS "College", s.program AS "Program",
                ss.term AS "Term", ss.academic_year AS "Year", ss.status AS "Academic Status"
            FROM student_statuses ss 
            LEFT JOIN students s ON ss.student_id=s.id
            LEFT JOIN latest_status ls ON ls.student_id = ss.student_id AND ls.rn = 1
            WHERE (:l_cnt=0 OR s.level IN :lvls)
                AND (:t_cnt=0 OR ss.term IN :trms)
                AND (:y_cnt=0 OR ss.academic_year IN :yrs)
                AND (
                    (:s_cnt=0 AND COALESCE(ls.status,'Not Set') != 'Test')
                    OR (:s_cnt>0 AND ss.status IN :stats)
                )
            ORDER BY ss.academic_year DESC, ss.term, ss.student_id
        """).bindparams(
            bindparam('trms', expanding=True),
            bindparam('yrs', expanding=True),
            bindparam('stats', expanding=True),
            bindparam('lvls', expanding=True)
        )
        df = fetch_df(db, sql, common)
        return _overlay_and_filter_report_df(
            df, cols, id_col="Student ID", name_col="Student Name", college_col="College", program_col="Program"
        )

    elif rep_format == "Accounting Summary":
        sql = text("""
            WITH latest_status AS (
                SELECT student_id, status,
                       ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
                FROM student_statuses
            ),
            ar_ids AS (
                SELECT id AS student_id FROM students
                UNION
                SELECT DISTINCT student_id FROM transactions WHERE student_id IS NOT NULL
            )
            SELECT a.student_id AS "ID", s.name AS "Student Name", s.level AS "Level", s.college AS "College",
                s.email AS "Email",
                s.nationality AS "_local_nationality",
                s.admit_year AS "_admit_year",
                s.use_custom_rate AS "_use_custom_rate",
                s.program AS "_local_program",
                COALESCE(t.currency, 'EGP') AS "_currency",
                COALESCE(ls.status,'Not Set') AS "Current Status",
                COALESCE(s.price_per_hr, 0) AS "Price/Hr",
                COALESCE(SUM(t.hours_change),0) AS "Reg. Hours",
                COALESCE(SUM(t.remedial_hours_change),0) AS "_remedial_hours",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)') THEN t.debit ELSE 0 END),0) AS "Tuition Billed",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Other Fees','Bulk Other Fees') THEN t.debit ELSE 0 END),0) AS "Other Fees",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN t.credit-t.debit ELSE 0 END),0) AS "Discounts",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN t.credit-t.debit ELSE 0 END),0) AS "Payments",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Credit Hours Adjustment','Credit Hours Adjustments','General Adjustment','General Adjustments') THEN t.debit-t.credit ELSE 0 END),0) AS "Adjustments",
                COALESCE(SUM(t.debit)-SUM(t.credit),0) AS "Balance"
            FROM ar_ids a
            LEFT JOIN students s ON s.id = a.student_id
            LEFT JOIN latest_status ls ON ls.student_id=a.student_id AND ls.rn = 1
            LEFT JOIN transactions t ON a.student_id=t.student_id
                AND (:t_cnt=0 OR t.term IN :trms)
                AND (:y_cnt=0 OR t.academic_year IN :yrs)
            WHERE (:l_cnt=0 OR s.level IN :lvls)
                AND (
                    (:s_cnt=0 AND COALESCE(ls.status,'Not Set') != 'Test')
                    OR (:s_cnt>0 AND COALESCE(ls.status,'Not Set') IN :stats)
                )
            GROUP BY a.student_id,s.name,s.level,s.college,s.email,s.nationality,s.admit_year,s.use_custom_rate,s.program,s.price_per_hr,ls.status,t.currency
            HAVING COUNT(t.id) > 0 OR (:t_cnt=0 AND :y_cnt=0 AND COALESCE(SUM(t.debit)-SUM(t.credit),0) != 0)
            ORDER BY a.student_id, COALESCE(t.currency, 'EGP')
        """).bindparams(
            bindparam('trms', expanding=True),
            bindparam('yrs', expanding=True),
            bindparam('stats', expanding=True),
            bindparam('lvls', expanding=True)
        )
        df = fetch_df(db, sql, common)
        df = _merge_linked_payments_summary(
            db,
            df,
            get_linked_payments(db, terms=terms or None, years=years or None),
            common,
            rep_format,
            id_col="ID", pay_col="Payments", bal_col="Balance",
            zero_cols=["Reg. Hours", "_remedial_hours", "Tuition Billed", "Other Fees",
                       "Discounts", "Payments", "Adjustments", "Balance"],
        )
        df = _overlay_and_filter_report_df(
            df, cols, id_col="ID", name_col="Student Name", college_col="College", email_col="Email"
        )
        has_remedial = False
        if not df.empty:
            if len(terms) == 1 and len(years) == 1:
                target_ay_label = tx_year_to_academic_year_label(terms[0], years[0])
            else:
                target_ay_label = get_active_academic_period(db)["academic_year"]
            policy_map = load_policy_map_for_year(db, target_ay_label)
            report_sids = sorted({int(x) for x in pd.to_numeric(df["ID"], errors="coerce").dropna()})
            fawry_dir = fawry_bridge.get_students_by_ids(report_sids) if report_sids else {}

            resolved_levels: list[Optional[str]] = []
            resolved_prices: list[float] = []
            reg_hours_list: list[float] = []
            remedial_hours_list: list[float] = []
            remedial_prices_list: list[float] = []

            for _, r in df.iterrows():
                sid_val = pd.to_numeric(r["ID"], errors="coerce")
                sid_int = int(sid_val) if pd.notna(sid_val) else 0
                fs = fawry_dir.get(sid_int)
                eff_prog = (fs.program if fs and fs.program else None) or r.get("_local_program")
                eff_lvl = infer_student_level((fs.level if fs else None) or r.get("Level"), program=eff_prog)
                eff_nat = getattr(fs, "nationality", None) or r.get("_local_nationality")
                admit_raw = r.get("_admit_year")
                admit_val = int(admit_raw) if pd.notna(admit_raw) else None
                rate_target = SimpleNamespace(
                    id=sid_int,
                    college=r.get("College"),
                    level=eff_lvl,
                    program=eff_prog,
                    nationality=eff_nat,
                    admit_year=admit_val,
                    price_per_hr=float(r.get("Price/Hr") or 0.0),
                    use_custom_rate=bool(r.get("_use_custom_rate")) if pd.notna(r.get("_use_custom_rate")) else False,
                )
                rates = resolve_student_tuition_rates(rate_target, target_ay_label, policy_map)
                reg_rate = float(rates["regular_rate"]) if rates["regular_rate"] is not None else float(r.get("Price/Hr") or 0.0)
                rem_hrs = max(0.0, float(r.get("_remedial_hours") or 0.0))
                rem_rate = float(rates["remedial_rate"] or 0.0) if rem_hrs > 0 else 0.0
                if str(r.get("_currency") or "EGP").upper() != rates["currency"]:
                    # e.g. the EGP (fees/payments) row of a USD-tuition student
                    reg_rate, rem_rate = 0.0, 0.0
                total_hrs = max(0.0, float(r.get("Reg. Hours") or 0.0))
                reg_hrs = round(max(0.0, total_hrs - rem_hrs), 4)

                resolved_levels.append(eff_lvl)
                resolved_prices.append(round(reg_rate, 2))
                reg_hours_list.append(reg_hrs)
                remedial_hours_list.append(round(rem_hrs, 4))
                remedial_prices_list.append(round(rem_rate, 2))

            df["Level"] = resolved_levels
            df["Price/Hr"] = resolved_prices
            df["Reg. Hours"] = reg_hours_list
            has_remedial = any(rh > 0 for rh in remedial_hours_list)
            if has_remedial:
                reg_idx = list(df.columns).index("Reg. Hours")
                df.insert(reg_idx + 1, "Remedial Price/Hr", remedial_prices_list)
                df.insert(reg_idx + 2, "Remedial Credit Hours", remedial_hours_list)

        drop_helpers = [c for c in ("_admit_year", "_use_custom_rate", "_local_program", "_remedial_hours") if c in df.columns]
        if drop_helpers:
            df = df.drop(columns=drop_helpers)

        usd_to_egp = get_usd_to_egp_rate(db)
        df = _attach_currency_and_egp_columns(
            df,
            id_col="ID",
            usd_to_egp=usd_to_egp,
            convert_cols=[
                ("Tuition Billed", "Tuition Billed (EGP)"),
                ("Payments", "Payments (EGP)"),
                ("Balance", "Balance (EGP)"),
            ],
        )
        if not df.empty:
            num_cols = ["Reg. Hours","Tuition Billed","Other Fees",
                        "Discounts","Payments","Adjustments","Balance"]
            if has_remedial:
                num_cols.append("Remedial Credit Hours")
            df = _append_totals_row(df, num_cols, ["Tuition Billed (EGP)","Payments (EGP)","Balance (EGP)"])
        return df

    elif rep_format == "Period Closing (Activity Summary)":
        if not start_date or not end_date:
            raise ValueError("Start and End dates are required for Period Closing.")
            
        params = {**common, "s_date": start_date, "e_date": end_date}
        sql = text("""
            WITH latest_status AS (
                SELECT student_id, status,
                       ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
                FROM student_statuses
            )
            SELECT t.student_id AS "ID", s.name AS "Student Name", s.level AS "Level", s.college AS "College",
                s.nationality AS "_local_nationality",
                COALESCE(t.currency, 'EGP') AS "_currency",
                COALESCE(ls.status,'Not Set') AS "Current Status",
                COALESCE(SUM(t.hours_change),0) AS "CH Changed",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Invoice','Bulk Invoices (Tuition)') THEN t.debit ELSE 0 END),0) AS "Tuition Billed",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Other Fees','Bulk Other Fees') THEN t.debit ELSE 0 END),0) AS "Other Fees",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Discount','Bulk Scholarships') THEN t.credit-t.debit ELSE 0 END),0) AS "New Discounts",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Payment Receipt','Bulk Payments') THEN t.credit-t.debit ELSE 0 END),0) AS "Payments Received",
                COALESCE(SUM(CASE WHEN t.transaction_type IN ('Credit Hours Adjustment','Credit Hours Adjustments','General Adjustment','General Adjustments') THEN t.debit-t.credit ELSE 0 END),0) AS "Adjustments",
                COALESCE(SUM(t.debit)-SUM(t.credit),0) AS "Net Period Change"
            FROM transactions t 
            LEFT JOIN students s ON t.student_id=s.id
            LEFT JOIN latest_status ls ON ls.student_id=t.student_id AND ls.rn = 1
            WHERE (:l_cnt=0 OR s.level IN :lvls)
                AND (:t_cnt=0 OR t.term IN :trms)
                AND (:y_cnt=0 OR t.academic_year IN :yrs)
                AND (
                    (:s_cnt=0 AND COALESCE(ls.status,'Not Set') != 'Test')
                    OR (:s_cnt>0 AND COALESCE(ls.status,'Not Set') IN :stats)
                )
                AND t.entry_date BETWEEN :s_date AND :e_date
            GROUP BY t.student_id,s.name,s.level,s.college,s.nationality,ls.status,t.currency
            HAVING COALESCE(SUM(t.debit),0)>0 OR COALESCE(SUM(t.credit),0)>0
            ORDER BY t.student_id, COALESCE(t.currency, 'EGP')
        """).bindparams(
            bindparam('trms', expanding=True),
            bindparam('yrs', expanding=True),
            bindparam('stats', expanding=True),
            bindparam('lvls', expanding=True)
        )
        df = fetch_df(db, sql, params)
        df = _merge_linked_payments_summary(
            db,
            df,
            get_linked_payments(db, terms=terms or None, years=years or None,
                                start_date=start_date, end_date=end_date),
            common,
            rep_format,
            id_col="ID", pay_col="Payments Received", bal_col="Net Period Change",
            zero_cols=["CH Changed", "Tuition Billed", "Other Fees", "New Discounts",
                       "Payments Received", "Adjustments", "Net Period Change"],
        )
        df = _overlay_and_filter_report_df(df, cols, id_col="ID", name_col="Student Name", college_col="College")
        usd_to_egp = get_usd_to_egp_rate(db)
        df = _attach_currency_and_egp_columns(
            df,
            id_col="ID",
            usd_to_egp=usd_to_egp,
            convert_cols=[
                ("Tuition Billed", "Tuition Billed (EGP)"),
                ("Payments Received", "Payments Received (EGP)"),
                ("Net Period Change", "Net Period Change (EGP)"),
            ],
        )
        if not df.empty:
            num_cols = ["CH Changed","Tuition Billed","Other Fees","New Discounts",
                        "Payments Received","Adjustments","Net Period Change"]
            df = _append_totals_row(
                df, num_cols, ["Tuition Billed (EGP)","Payments Received (EGP)","Net Period Change (EGP)"]
            )
        return df

    elif rep_format == "Full Detailed Log":
        params = {**common,
                  "has_dates": 1 if start_date and end_date else 0,
                  "s_date": start_date,
                  "e_date": end_date}
        sql = text("""
            WITH latest_status AS (
                SELECT student_id, status,
                       ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY id DESC) AS rn
                FROM student_statuses
            )
            SELECT t.student_id AS "Student ID", s.name AS "Student Name", s.level AS "Level", s.college AS "College",
                s.nationality AS "_local_nationality",
                COALESCE(ls.status,'Not Set') AS "Current Status",
                t.reference_no AS "Ref No", t.entry_date AS "Date", t.term AS "Term", t.academic_year AS "Year",
                t.description AS "Description", t.hours_change AS "Hours", t.debit AS "Debit", t.credit AS "Credit",
                COALESCE(t.currency, 'EGP') AS "_currency"
            FROM transactions t 
            LEFT JOIN students s ON t.student_id=s.id
            LEFT JOIN latest_status ls ON ls.student_id=t.student_id AND ls.rn = 1
            WHERE (:l_cnt=0 OR s.level IN :lvls)
                AND (:t_cnt=0 OR t.term IN :trms)
                AND (:y_cnt=0 OR t.academic_year IN :yrs)
                AND (
                    (:s_cnt=0 AND COALESCE(ls.status,'Not Set') != 'Test')
                    OR (:s_cnt>0 AND COALESCE(ls.status,'Not Set') IN :stats)
                )
                AND (:has_dates=0 OR (t.entry_date BETWEEN :s_date AND :e_date))
            ORDER BY t.student_id, t.entry_date DESC
        """).bindparams(
            bindparam('trms', expanding=True),
            bindparam('yrs', expanding=True),
            bindparam('stats', expanding=True),
            bindparam('lvls', expanding=True)
        )
        df = fetch_df(db, sql, params)
        df = _append_linked_payment_log_rows(db, df, common, terms, years, start_date, end_date)
        df = _overlay_and_filter_report_df(df, cols, id_col="Student ID", name_col="Student Name", college_col="College")
        usd_to_egp = get_usd_to_egp_rate(db)
        return _attach_currency_and_egp_columns(
            df,
            id_col="Student ID",
            usd_to_egp=usd_to_egp,
            convert_cols=[("Debit", "Debit (EGP)"), ("Credit", "Credit (EGP)")],
        )
        
    else:
        raise ValueError("Invalid format")


@router.get("/generate")
def get_report_data(
    format: str,
    colleges: Optional[List[str]] = Query([]),
    terms: Optional[List[str]] = Query([]),
    years: Optional[List[int]] = Query([]),
    statuses: Optional[List[str]] = Query([]),
    levels: Optional[List[str]] = Query([]),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if format not in FORMATS:
        raise HTTPException(status_code=400, detail="Invalid report format.")

    from models import get_current_workspace
    from read_cache import get_or_compute

    cache_key = f"report:{format}:{tuple(sorted(colleges or []))}:{tuple(sorted(terms or []))}:{tuple(sorted(years or []))}:{tuple(sorted(statuses or []))}:{tuple(sorted(levels or []))}:{start_date or ''}:{end_date or ''}:{VIEW_ROW_LIMIT}"

    def _compute():
        df = generate_report_df(db, format, colleges, terms, years, statuses, levels, start_date, end_date)
        total_rows = len(df)
        extra = {}
        if format in VIEW_CAPPED_FORMATS and total_rows > VIEW_ROW_LIMIT:
            # The screen gets the first rows; the Excel download keeps them all.
            extra = {
                "truncated": True,
                "row_limit": VIEW_ROW_LIMIT,
                "totals": {
                    c: round(float(pd.to_numeric(df[c], errors="coerce").fillna(0).sum()), 2)
                    for c in ("Debit (EGP)", "Credit (EGP)") if c in df.columns
                },
            }
            df = df.head(VIEW_ROW_LIMIT)

        return {
            "columns": df.columns.tolist() if not df.empty else [],
            "data": df.fillna("").to_dict(orient="records") if not df.empty else [],
            "usd_to_egp": get_usd_to_egp_rate(db),
            "total_rows": total_rows,
            **extra,
        }

    try:
        return get_or_compute(get_current_workspace(), cache_key, 60.0, _compute)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/excel")
def download_report_excel(
    format: str,
    colleges: Optional[List[str]] = Query([]),
    terms: Optional[List[str]] = Query([]),
    years: Optional[List[int]] = Query([]),
    statuses: Optional[List[str]] = Query([]),
    levels: Optional[List[str]] = Query([]),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if format not in FORMATS:
        raise HTTPException(status_code=400, detail="Invalid report format.")
        
    try:
        df = generate_report_df(db, format, colleges, terms, years, statuses, levels, start_date, end_date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
        
    if df.empty:
        raise HTTPException(status_code=404, detail="No data found for the selected criteria.")
        
    df = sanitize_dataframe_for_excel(df)
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Report")

    fname = safe_filename(f'Report_{format.replace(" ", "_")}.xlsx', "Report.xlsx")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'}
    )
