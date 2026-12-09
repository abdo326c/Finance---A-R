"""Migrate the old PG A/R system's history (everything before the cut-over,
default 1-Sep-2026 = before Fall 2026) into Finance A/R, line by line.

Source: the old system's "PG AR Reports.xlsx" (sheets Ledger and PG Students),
which is the engine's full computed ledger. Every row dated before the cut-over
becomes one A/R row:

    old category (Student party)      -> A/R transaction_type
    Tuition (debit)                   -> Invoice            (hours parsed)
    Scholarship / NU share (credit)   -> Discount           (scholarship type matched by name)
    Sponsor Share "Covered by ..."    -> Discount           (type "Sponsor Share")
    Other Fees (debit)                -> Other Fees
    Payment (credit)                  -> Payment Receipt    (pc_receipt_number = "PGMIG:<ref>")
    Opening Balance / Adjustment /
    Refund / Write-off                -> General Adjustment

    Sponsor party rows (Fall 2025+)   -> sponsor_transactions "Sponsor Charge",
                                         linked (source_ref) to the student's
                                         sponsor-share Discount it mirrors.

Safeguards
  * All rows go in batches named PGMIG-<fiscal year>; the script refuses to run
    twice.
  * Payments keep their original reference as PGMIG:<ref>, and the cut-over date
    is stored as LEGACY_CUTOVER_DATE. Fawry Live Sync then refuses to link
    (a) any Fawry payment whose reference was migrated and (b) any Fawry payment
    dated before the cut-over for a migrated student.
  * Students missing from A/R are created (from the Fawry student master when
    possible, otherwise from the old PG Students sheet). Existing students are
    never changed, except that a blank sponsor name is filled in.
  * Rows are inserted directly (period locks for Sep-2025..Aug-2026 apply to
    users, not to this one-off history load).
  * A review workbook proves, per student and currency, that the migrated net
    equals the old system's net.

Usage (from backend/, with the same env vars as the API):
    python migrate_pg_legacy.py --source "PG AR Reports.xlsx" --dry-run
    python migrate_pg_legacy.py --source "PG AR Reports.xlsx"
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from datetime import date, datetime

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

import fawry_bridge  # noqa: E402
from helpers import bulk_insert_transactions  # noqa: E402
from models import (  # noqa: E402
    ScholarshipType,
    SessionLocal,
    Sponsor,
    SponsorTransaction,
    Student,
    SystemConfig,
    Transaction,
    init_db,
    next_ref_block,
    round_money,
)

BATCH_PREFIX = "PGMIG-"
LEGACY_REF_PREFIX = "PGMIG:"
CUTOVER_KEY = "LEGACY_CUTOVER_DATE"
NOTE = "Migrated from the old PG A/R system"

COLLEGE_MAP = {"ITCS": "IT_CS", "IT_CS": "IT_CS", "ENG": "ENG", "BBA": "BBA", "MOT": "MOT"}

# old scholarship label -> candidate A/R scholarship type names (first that exists wins)
SCHOLARSHIP_NAMES = {
    "social assistance": ["PG Social Assistance", "Social Assistance"],
    "ta": ["TA's", "TA"],
    "ra": ["RA's", "RA"],
    "individual / merit": ["Individual/Merit", "Merit"],
    "staff": ["PG Staff", "Staff"],
    "other": ["Other"],
    "nu share": ["NU Share"],
    "sponsor share": ["Sponsor Share"],
}

TYPE_PREFIX = {
    "Invoice": "INV",
    "Discount": "SCH",
    "Other Fees": "FEE",
    "Payment Receipt": "PAY",
    "General Adjustment": "ADJ",
}


# ── parsing helpers ──────────────────────────────────────────────────────────

def parse_term(raw, when: date) -> tuple[str, int]:
    """'Fall 2025' -> ('Fall', 2025). Missing / 'Prior years' -> term by date
    (Sep-Jan Fall, Feb-Jun Spring, Jul-Aug Summer; January belongs to the Fall
    that started the previous September)."""
    m = re.match(r"^\s*(Fall|Spring|Summer)\s+(\d{4})\s*$", str(raw or ""), re.I)
    if m:
        return m.group(1).title(), int(m.group(2))
    mo = when.month
    if mo >= 9:
        return "Fall", when.year
    if mo == 1:
        return "Fall", when.year - 1
    if mo <= 6:
        return "Spring", when.year
    return "Summer", when.year


def parse_hours(desc: str) -> tuple[float, float]:
    m = re.search(r"-\s*([\d.]+)\s*cr\.?\s*hrs?(?:\s*\(([\d.]+)\s*remedial\))?", desc or "", re.I)
    if not m:
        return 0.0, 0.0
    return float(m.group(1)), float(m.group(2) or 0.0)


def scholarship_label(desc: str, category: str) -> str:
    d = (desc or "").strip()
    if category == "Sponsor Share" or d.lower().startswith("covered by sponsor"):
        return "sponsor share"
    if d.lower().startswith("nu share"):
        return "nu share"
    m = re.match(r"Scholarship\s+(.*?)\s+[\d.]+%", d, re.I)
    return (m.group(1).strip().lower() if m else "other")


def to_date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return pd.to_datetime(v).date()


def clean(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("nan", "none") else s


# ── build ────────────────────────────────────────────────────────────────────

def build_plan(ledger: pd.DataFrame, cutover: date, sch_type_ids: dict[str, int]) -> dict:
    ledger = ledger.copy()
    ledger["_date"] = ledger["Date"].map(to_date)
    old = ledger[ledger["_date"] < cutover].reset_index(drop=True)

    student_rows, sponsor_rows, warnings = [], [], []
    unmapped_types: dict[str, int] = defaultdict(int)

    for idx, r in old.iterrows():
        party = clean(r.get("Party"))
        cat = clean(r.get("Category"))
        sid = int(r["Student ID"])
        when = r["_date"]
        term, year = parse_term(r.get("Term"), when)
        cur = clean(r.get("Currency")).upper() or "EGP"
        debit = round_money(float(r.get("Debit") or 0.0))
        credit = round_money(float(r.get("Credit") or 0.0))
        desc = clean(r.get("Description"))
        fy = clean(r.get("Fiscal Year")) or f"{year}"
        sponsor = clean(r.get("Sponsor Name"))
        old_ref = clean(r.get("Reference"))

        if party == "Sponsor":
            sponsor_rows.append({
                "row": idx, "sponsor": sponsor, "student_id": sid, "term": term, "year": year,
                "date": when, "currency": cur, "debit": debit, "credit": credit, "description": desc, "fy": fy,
            })
            continue

        tx = {
            "row": idx, "student_id": sid, "date": when, "term": term, "year": year, "currency": cur,
            "debit": debit, "credit": credit, "description": desc, "fy": fy, "old_category": cat,
            "hours": 0.0, "remedial": 0.0, "scholarship_type_id": None, "pc_receipt": None,
            "sponsor": sponsor, "old_ref": old_ref,
        }
        if cat == "Tuition":
            tx["type"] = "Invoice" if debit >= credit else "General Adjustment"
            tx["hours"], tx["remedial"] = parse_hours(desc)
        elif cat in ("Scholarship", "Sponsor Share"):
            tx["type"] = "Discount"
            label = scholarship_label(desc, cat)
            tx["scholarship_type_id"] = next(
                (sch_type_ids[n.lower()] for n in SCHOLARSHIP_NAMES.get(label, []) if n.lower() in sch_type_ids), None
            )
            if tx["scholarship_type_id"] is None:
                unmapped_types[label] += 1
            if cat == "Sponsor Share" and not sponsor:
                m = re.match(r"Covered by sponsor\s+(.*?)\s+[\d.]+%", desc, re.I)
                tx["sponsor"] = m.group(1).strip() if m else ""
        elif cat == "Other Fees":
            tx["type"] = "Other Fees"
        elif cat == "Payment":
            tx["type"] = "Payment Receipt"
            tx["pc_receipt"] = f"{LEGACY_REF_PREFIX}{old_ref or f'ROW{idx}'}"
        else:  # Opening Balance, Adjustment, Refund, Write-off, ...
            tx["type"] = "General Adjustment"
            if cat not in ("Opening Balance", "Adjustment", "Refund", "Write-off"):
                warnings.append(f"Row {idx}: unknown category '{cat}' migrated as General Adjustment")
        student_rows.append(tx)

    # Link each sponsor charge to the student's sponsor-share credit it mirrors.
    pool: dict[tuple, list[dict]] = defaultdict(list)
    for tx in student_rows:
        if tx["old_category"] == "Sponsor Share":
            pool[(tx["student_id"], tx["term"], tx["year"], round(tx["credit"], 2))].append(tx)
    for sr in sponsor_rows:
        cands = pool.get((sr["student_id"], sr["term"], sr["year"], round(sr["debit"] - sr["credit"], 2)), [])
        match = next((c for c in cands if c["sponsor"].lower() == sr["sponsor"].lower()), None) or (cands[0] if cands else None)
        if match is not None:
            cands.remove(match)
            sr["source_row"] = match["row"]
        else:
            sr["source_row"] = None
            warnings.append(f"Sponsor row {sr['row']} ({sr['sponsor']}, {sr['student_id']}, {sr['term']} {sr['year']}) "
                            "has no matching student sponsor-share credit; migrated unlinked")

    return {"old": old, "student_rows": student_rows, "sponsor_rows": sponsor_rows,
            "warnings": warnings, "unmapped_types": dict(unmapped_types)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help='path to the old system\'s "PG AR Reports.xlsx"')
    parser.add_argument("--cutover", default="2026-09-01", help="first day NOT migrated (default 2026-09-01)")
    parser.add_argument("--dry-run", action="store_true", help="build and check everything, write nothing")
    parser.add_argument("--review-file", default="pg_migration_review.xlsx")
    parser.add_argument("--allow-existing", action="store_true",
                        help="write even if A/R already has rows before the cut-over for these students")
    args = parser.parse_args()
    cutover = date.fromisoformat(args.cutover)

    print(f"Reading {args.source} ...")
    ledger = pd.read_excel(args.source, sheet_name="Ledger")
    pg_students = pd.read_excel(args.source, sheet_name="PG Students")

    init_db()
    with SessionLocal() as db:
        if db.query(Transaction.id).filter(Transaction.batch_id.like(f"{BATCH_PREFIX}%")).first():
            print("PG history was already migrated (PGMIG- batches exist). Delete them first to re-run.")
            return 1

        sch_type_ids = {n.lower(): i for n, i in db.query(ScholarshipType.name, ScholarshipType.id).all() if n}
        plan = build_plan(ledger, cutover, sch_type_ids)
        srows, prow = plan["student_rows"], plan["sponsor_rows"]
        print(f"Rows before {cutover}: {len(plan['old'])} (student {len(srows)}, sponsor {len(prow)})")

        # Students
        sids = sorted({t["student_id"] for t in srows} | {s["student_id"] for s in prow})
        existing = {s.id: s for s in db.query(Student).filter(Student.id.in_(sids)).all()} if sids else {}
        pg = {int(r["Student ID"]): r for _, r in pg_students.iterrows() if pd.notna(r.get("Student ID"))}
        created = []
        for sid in sids:
            if sid in existing:
                continue
            fs = fawry_bridge.get_student(sid) if fawry_bridge.is_fawry_connected() else None
            src = pg.get(sid)
            created.append({
                "student_id": sid,
                "source": "Fawry student master" if fs is not None else ("Old PG Students sheet" if src is not None else "ID only"),
                "name": (getattr(fs, "full_name", None) if fs is not None else None) or (clean(src.get("Full Name")) if src is not None else ""),
                "college": COLLEGE_MAP.get(clean(src.get("College")).upper(), clean(src.get("College")).upper()) if src is not None else "",
                "nationality": ("Non-Egyptian" if clean(src.get("Nationality")) == "Non-EG" else "Egyptian") if src is not None else "",
                "_fawry": fs is not None,
            })

        # Sponsors (case-insensitive merge with existing ones)
        existing_sponsors = {sp.name.strip().lower(): sp for sp in db.query(Sponsor).all()}
        sponsor_names: dict[str, str] = {}
        for name in [s["sponsor"] for s in prow] + [t["sponsor"] for t in srows if t["old_category"] == "Sponsor Share"]:
            if name and name.lower() not in sponsor_names:
                sponsor_names[name.lower()] = name
        new_sponsors = [n for k, n in sponsor_names.items() if k not in existing_sponsors]

        # Latest sponsor per student (to fill a blank Student.sponsor_name)
        latest_sponsor: dict[int, tuple] = {}
        for t in srows:
            if t["old_category"] == "Sponsor Share" and t["sponsor"]:
                key = (t["year"], {"Spring": 1, "Summer": 2, "Fall": 3}[t["term"]])
                if t["student_id"] not in latest_sponsor or key >= latest_sponsor[t["student_id"]][0]:
                    latest_sponsor[t["student_id"]] = (key, sponsor_names[t["sponsor"].lower()])

        # Anything already in A/R before the cut-over for these students would double count.
        pre_existing = []
        for i in range(0, len(sids), 500):
            pre_existing += (
                db.query(Transaction.student_id, Transaction.reference_no, Transaction.transaction_type,
                         Transaction.entry_date, Transaction.term, Transaction.academic_year,
                         Transaction.debit, Transaction.credit, Transaction.currency)
                .filter(Transaction.student_id.in_(sids[i:i + 500]), Transaction.entry_date < cutover)
                .all()
            )
        pre_df = pd.DataFrame(pre_existing, columns=["Student ID", "Ref No", "Type", "Date", "Term", "Year",
                                                     "Debit", "Credit", "Currency"])
        if len(pre_df):
            print(f"WARNING: {len(pre_df)} A/R rows already exist before {cutover} for these students "
                  "(see 'Already In A-R' sheet) - they would be counted twice.")

        # Balance check: migrated net (after cent rounding) vs old net
        old = plan["old"]
        old_st = old[old["Party"] == "Student"]
        old_net = (old_st["Debit"].astype(float) - old_st["Credit"].astype(float)).groupby(
            [old_st["Student ID"].astype(int), old_st["Currency"].fillna("EGP")]).sum()
        new_net: dict[tuple, float] = defaultdict(float)
        for t in srows:
            new_net[(t["student_id"], t["currency"])] += t["debit"] - t["credit"]
        check = pd.DataFrame([
            {"Student ID": k[0], "Currency": k[1], "Old System Net": round(float(v), 2),
             "Migrated Net": round(new_net.get(k, 0.0), 2)}
            for k, v in old_net.items()
        ])
        check["Difference"] = (check["Migrated Net"] - check["Old System Net"]).round(2)
        bad = check[check["Difference"].abs() > 0.05]

        # Summary
        summary = (
            pd.DataFrame(srows).groupby(["type", "currency"])[["debit", "credit"]].agg(["count", "sum"])
            if srows else pd.DataFrame()
        )
        print(summary.to_string() if not summary.empty else "(no student rows)")
        tot = check.groupby("Currency")[["Old System Net", "Migrated Net"]].sum().round(2)
        print(tot.to_string())
        print(f"Students in history: {len(sids)}  (to create: {len(created)})")
        print(f"Sponsor charges: {len(prow)}  sponsors to create: {len(new_sponsors)} {new_sponsors}")
        print(f"Students whose net differs by more than 0.05: {len(bad)}")
        if plan["unmapped_types"]:
            print(f"Scholarship labels with no matching A/R scholarship type (type left blank): {plan['unmapped_types']}")
        for w in plan["warnings"][:20]:
            print("WARNING:", w)

        with pd.ExcelWriter(args.review_file, engine="openpyxl") as xw:
            pd.DataFrame([
                {"Item": "Cut-over (first day not migrated)", "Value": str(cutover)},
                {"Item": "Old ledger rows migrated", "Value": len(old)},
                {"Item": "Student ledger rows", "Value": len(srows)},
                {"Item": "Sponsor ledger rows", "Value": len(prow)},
                {"Item": "Students in history", "Value": len(sids)},
                {"Item": "Students to create", "Value": len(created)},
                {"Item": "Sponsors to create", "Value": ", ".join(new_sponsors)},
                {"Item": "Students with balance differences > 0.05", "Value": len(bad)},
                {"Item": "Mode", "Value": "DRY RUN - nothing written" if args.dry_run else "WRITTEN"},
            ] + [{"Item": f"Net {cur} (old / migrated)", "Value": f"{r['Old System Net']:,.2f} / {r['Migrated Net']:,.2f}"}
                 for cur, r in tot.iterrows()]).to_excel(xw, sheet_name="Summary", index=False)
            if not summary.empty:
                s2 = summary.copy()
                s2.columns = [f"{a} {b}" for a, b in s2.columns]
                s2.reset_index().to_excel(xw, sheet_name="By Type", index=False)
            check.sort_values("Difference", key=lambda s: s.abs(), ascending=False).to_excel(
                xw, sheet_name="Balance Check", index=False)
            pd.DataFrame([{k: v for k, v in c.items() if not k.startswith("_")} for c in created]).to_excel(
                xw, sheet_name="Students Created", index=False)
            sp_df = pd.DataFrame(prow)
            if not sp_df.empty:
                sp_sum = sp_df.groupby("sponsor")[["debit", "credit"]].sum()
                sp_sum["balance"] = sp_sum["debit"] - sp_sum["credit"]
                sp_sum.reset_index().to_excel(xw, sheet_name="Sponsor Balances", index=False)
            pd.DataFrame({"Warning": plan["warnings"]}).to_excel(xw, sheet_name="Warnings", index=False)
            pre_df.to_excel(xw, sheet_name="Already In A-R", index=False)
        print(f"Review file: {args.review_file}")

        if args.dry_run:
            print("Dry run: nothing written.")
            return 0
        if len(bad):
            print("Balance check failed; nothing written. See the Balance Check sheet.")
            return 1
        if len(pre_df) and not args.allow_existing:
            print("A/R already has rows before the cut-over for these students; nothing written. "
                  "Review the 'Already In A-R' sheet, then re-run with --allow-existing if they are not duplicates.")
            return 1

        # ── write ────────────────────────────────────────────────────────────
        for c in created:
            if c["_fawry"]:
                fawry_bridge.ensure_ar_student_stub(db, c["student_id"])
            else:
                db.add(Student(id=c["student_id"], name=c["name"] or None, level="PG",
                               college=c["college"] or None, nationality=c["nationality"] or None, price_per_hr=0.0))
        db.flush()

        sponsor_ids = {k: sp.id for k, sp in existing_sponsors.items()}
        for name in new_sponsors:
            sp = Sponsor(name=name, sponsor_type="Corporate", created_by="migration",
                         notes="Created by the PG history migration")
            db.add(sp)
            db.flush()
            sponsor_ids[name.lower()] = sp.id

        for sid, (_, name) in latest_sponsor.items():
            st = db.get(Student, sid)
            if st is not None and not (st.sponsor_name or "").strip():
                st.sponsor_name = name
                st.is_sponsored = True

        start = next_ref_block(db, len(srows) + len(prow))
        ref_by_row: dict[int, str] = {}
        txs = []
        for i, t in enumerate(srows):
            ref = f"{TYPE_PREFIX[t['type']]}-{start + i:06d}"
            ref_by_row[t["row"]] = ref
            txs.append(Transaction(
                reference_no=ref, batch_id=f"{BATCH_PREFIX}{t['fy']}", student_id=t["student_id"],
                scholarship_type_id=t["scholarship_type_id"], transaction_type=t["type"],
                description=t["description"], internal_note=f"{NOTE} ({t['old_category']})",
                pc_receipt_number=t["pc_receipt"], hours_change=t["hours"], remedial_hours_change=t["remedial"],
                debit=t["debit"], credit=t["credit"], currency=t["currency"], entry_date=t["date"],
                term=t["term"], academic_year=t["year"],
            ))
        bulk_insert_transactions(db, txs)

        for j, s in enumerate(prow):
            db.add(SponsorTransaction(
                reference_no=f"SPC-{start + len(srows) + j:06d}",
                sponsor_id=sponsor_ids[s["sponsor"].lower()], student_id=s["student_id"],
                transaction_type="Sponsor Charge" if s["debit"] >= s["credit"] else "Sponsor Adjustment",
                description=s["description"], debit=s["debit"], credit=s["credit"], currency=s["currency"],
                entry_date=s["date"], term=s["term"], academic_year=s["year"],
                source_ref=ref_by_row.get(s["source_row"]) if s.get("source_row") is not None else None,
                batch_id=f"{BATCH_PREFIX}{s['fy']}", created_by="migration",
            ))

        cfg = db.get(SystemConfig, CUTOVER_KEY)
        if cfg is None:
            db.add(SystemConfig(key=CUTOVER_KEY, value=str(cutover)))
        else:
            cfg.value = str(cutover)
        db.commit()
        print(f"Migrated {len(txs)} student rows and {len(prow)} sponsor rows; cut-over {cutover} saved.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
