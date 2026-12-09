"""Align Fall 2026 charges in Finance A/R with the old PG A/R system.

The old system's Fall 2026 tuition, scholarships (incl. NU share and sponsor
share) and fixed fees are treated as correct. For every student whose figures
differ, the script posts the difference as new rows in A/R:

    tuition      old - new  > 0 -> Invoice debit   (< 0 -> Invoice credit)
    scholarship  per type:  old > new -> Discount credit, old < new -> Discount
                 debit (reversal of a scholarship the old system does not have)
    other fees   old > new -> Other Fees debit (fees are never reversed)

Payments are NOT touched (reconcile those with Fawry Live Sync).

Only students that appear in the old system's fiscal year are compared, and
scholarships are only corrected when the student's scholarship total differs
(a matching total with different type names is left alone).
"New" = A/R rows of the term/year, grouped by reference prefix (INV/SCH/FEE),
exactly like the reconciliation table. Existing rows are never edited or
deleted; every correction is a new row in batch PGALIGN-<term>-<year>, and the
script refuses to run twice.

Usage (from backend/, with the same env vars as the API):
    python align_fall2026.py --source "PG AR Reports.xlsx" --dry-run
    python align_fall2026.py --source "PG AR Reports.xlsx" [--exclude 251000781]
"""
from __future__ import annotations

import argparse
import re
from collections import defaultdict
from datetime import date

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

import fawry_bridge  # noqa: E402
from helpers import bulk_insert_transactions  # noqa: E402
from migrate_pg_legacy import SCHOLARSHIP_NAMES, clean, parse_hours, scholarship_label  # noqa: E402
from models import ScholarshipType, SessionLocal, Student, Transaction, init_db, next_ref_block  # noqa: E402

TOL = 0.005
NOTE = "Fall 2026 alignment with the old PG A/R system"


def _label_for_type_name(name: str) -> str:
    low = (name or "").strip().lower()
    for label, candidates in SCHOLARSHIP_NAMES.items():
        if low in (c.lower() for c in candidates):
            return label
    return low or "other"


def build_plan(ledger: pd.DataFrame, new_rows: list[dict], fy_start: int, sch_type_ids: dict[str, int],
               type_names: dict[int, str], exclude: set[int]) -> tuple[list[dict], pd.DataFrame]:
    o = ledger[(ledger["FY Start"] >= fy_start) & (ledger["Party"] == "Student")].copy()
    o["sid"] = o["Student ID"].astype(int)
    o["cur"] = o["Currency"].fillna("EGP")
    o["self"] = o["Self Settled"].fillna(False).astype(bool) if "Self Settled" in o else False
    o["Debit"] = o["Debit"].fillna(0.0).astype(float)
    o["Credit"] = o["Credit"].fillna(0.0).astype(float)

    old: dict = defaultdict(lambda: {"tuition": 0.0, "hours": 0.0, "remedial": 0.0, "tuition_desc": [],
                                     "sch": defaultdict(float), "sch_desc": {}, "sponsor": "",
                                     "fees": 0.0, "fee_desc": []})
    for _, r in o.iterrows():
        k = (r["sid"], r["cur"])
        acc = old[k]
        cat = clean(r["Category"])
        desc = clean(r["Description"])
        if cat == "Tuition":
            acc["tuition"] += r["Debit"] - r["Credit"]
            if r["Debit"] > 0:
                h, rem = parse_hours(desc)
                acc["hours"] += h
                acc["remedial"] += rem
            acc["tuition_desc"].append(desc)
        elif cat in ("Scholarship", "Sponsor Share"):
            label = scholarship_label(desc, cat)
            acc["sch"][label] += r["Credit"] - r["Debit"]
            acc["sch_desc"].setdefault(label, desc)
            if label == "sponsor share":
                m = re.match(r"Covered by sponsor\s+(.*?)\s+[\d.]+%", desc, re.I)
                acc["sponsor"] = clean(r.get("Sponsor Name")) or (m.group(1).strip() if m else "") or acc["sponsor"]
        elif cat == "Other Fees" and not r["self"]:
            acc["fees"] += r["Debit"] - r["Credit"]
            acc["fee_desc"].append(desc)

    old_students = set(o["sid"])
    new: dict = defaultdict(lambda: {"tuition": 0.0, "hours": 0.0, "remedial": 0.0,
                                     "sch": defaultdict(float), "fees": 0.0})
    for t in new_rows:
        if t["student_id"] not in old_students:
            continue
        acc = new[(t["student_id"], t["currency"] or "EGP")]
        pfx = (t["reference_no"] or "").split("-")[0]
        if pfx == "INV":
            acc["tuition"] += t["debit"] - t["credit"]
            acc["hours"] += t["hours_change"] or 0.0
            acc["remedial"] += t["remedial_hours_change"] or 0.0
        elif pfx == "SCH":
            label = _label_for_type_name(type_names.get(t["scholarship_type_id"], "")) \
                if t["scholarship_type_id"] else scholarship_label(t["description"] or "", "Scholarship")
            acc["sch"][label] += t["credit"] - t["debit"]
        elif pfx == "FEE":
            acc["fees"] += t["debit"] - t["credit"]

    postings, review = [], []
    for k in sorted(set(old) | set(new)):
        sid, cur = k
        if sid in exclude:
            continue
        a, b = old[k], new[k]
        sch_diff = {lb: round(a["sch"].get(lb, 0.0) - b["sch"].get(lb, 0.0), 2)
                    for lb in set(a["sch"]) | set(b["sch"])}
        if abs(sum(sch_diff.values())) < 0.5:
            sch_diff = {}  # same scholarship total, only the type names differ - leave as is
        t_diff = round(a["tuition"] - b["tuition"], 2)
        f_diff = round(a["fees"] - b["fees"], 2)
        if abs(t_diff) < 0.5 and all(abs(v) < 0.5 for v in sch_diff.values()) and f_diff < 0.5:
            continue
        base = {"student_id": sid, "currency": cur}
        if abs(t_diff) >= 0.5:
            h = round(a["hours"] - b["hours"], 2)
            rem = round(a["remedial"] - b["remedial"], 2)
            postings.append({**base, "type": "Invoice", "prefix": "INV", "scholarship_type_id": None,
                             "debit": max(t_diff, 0.0), "credit": max(-t_diff, 0.0),
                             "hours": h, "remedial": rem,
                             "description": f"Tuition alignment with old PG system: {a['tuition']:,.2f} "
                                            f"(was {b['tuition']:,.2f})"
                                            + (f" - {a['tuition_desc'][-1]}" if a["tuition_desc"] else "")})
            review.append({**base, "Item": "Tuition", "Old System": round(a["tuition"], 2),
                           "New System": round(b["tuition"], 2), "Posting": t_diff})
        for lb, d in sorted(sch_diff.items()):
            if abs(d) < 0.5:
                continue
            type_id = next((sch_type_ids[c.lower()] for c in SCHOLARSHIP_NAMES.get(lb, [lb])
                            if c.lower() in sch_type_ids), None)
            desc = (a["sch_desc"].get(lb) if d > 0 else None) or \
                   f"Reversal: {lb.title()} not in old PG system"
            postings.append({**base, "type": "Discount", "prefix": "SCH", "scholarship_type_id": type_id,
                             "debit": max(-d, 0.0), "credit": max(d, 0.0), "hours": 0.0, "remedial": 0.0,
                             "description": desc})
            review.append({**base, "Item": f"Scholarship - {lb.title()}" + ("" if type_id else " (type not found)"),
                           "Old System": round(a["sch"].get(lb, 0.0), 2), "New System": round(b["sch"].get(lb, 0.0), 2),
                           "Posting": -d})
        if f_diff >= 0.5:
            postings.append({**base, "type": "Other Fees", "prefix": "FEE", "scholarship_type_id": None,
                             "debit": f_diff, "credit": 0.0, "hours": 0.0, "remedial": 0.0,
                             "description": a["fee_desc"][-1] if a["fee_desc"] else "Fee per old PG system"})
            review.append({**base, "Item": "Other Fees", "Old System": round(a["fees"], 2),
                           "New System": round(b["fees"], 2), "Posting": f_diff})
        if a["sponsor"]:
            for p in postings:
                if p["student_id"] == sid:
                    p["sponsor"] = a["sponsor"]
    rv = pd.DataFrame(review)
    if not rv.empty:
        rv = rv.rename(columns={"student_id": "Student ID", "currency": "Currency"})
        rv["Posting"] = rv["Posting"].round(2)
        rv = rv.rename(columns={"Posting": "Posting (+ debit / - credit)"})
    return postings, rv


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", required=True, help='old system "PG AR Reports.xlsx"')
    ap.add_argument("--term", default="Fall")
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--fy-start", type=int, default=2026, help="old system fiscal year start (2026 = 2026-2027)")
    ap.add_argument("--entry-date", default=date.today().isoformat())
    ap.add_argument("--exclude", default="", help="comma-separated student IDs to leave alone")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--review-file", default="fall2026_alignment_review.xlsx")
    args = ap.parse_args()
    entry_date = date.fromisoformat(args.entry_date)
    exclude = {int(x) for x in args.exclude.replace(" ", "").split(",") if x}
    batch = f"PGALIGN-{args.term}-{args.year}"

    ledger = pd.read_excel(args.source, sheet_name="Ledger")
    init_db()
    with SessionLocal() as db:
        if db.query(Transaction.id).filter(Transaction.batch_id == batch).first():
            print(f"{batch} already exists. Delete that batch first to re-run.")
            return 1
        types = db.query(ScholarshipType.id, ScholarshipType.name).all()
        sch_type_ids = {n.lower(): i for i, n in types if n}
        type_names = {i: n for i, n in types}
        cols = ["student_id", "reference_no", "transaction_type", "scholarship_type_id", "description",
                "debit", "credit", "currency", "hours_change", "remedial_hours_change"]
        new_rows = [dict(zip(cols, r)) for r in db.query(*[getattr(Transaction, c) for c in cols]).filter(
            Transaction.term == args.term, Transaction.academic_year == args.year).all()]

        postings, review = build_plan(ledger, new_rows, args.fy_start, sch_type_ids, type_names, exclude)
        students = sorted({p["student_id"] for p in postings})
        print(f"Students to align: {len(students)} {students}")
        print(review.to_string(index=False) if not review.empty else "Nothing to align.")

        sponsor_fill = []
        for sid in students:
            sp = next((p.get("sponsor") for p in postings if p["student_id"] == sid and p.get("sponsor")), None)
            st = db.get(Student, sid)
            if sp and st is not None and not (st.sponsor_name or "").strip():
                sponsor_fill.append((sid, sp))
        if sponsor_fill:
            print("Sponsor name to fill in:", sponsor_fill)

        with pd.ExcelWriter(args.review_file, engine="openpyxl") as xw:
            pd.DataFrame([
                {"Item": "Term", "Value": f"{args.term} {args.year}"},
                {"Item": "Batch", "Value": batch},
                {"Item": "Entry date", "Value": str(entry_date)},
                {"Item": "Students aligned", "Value": len(students)},
                {"Item": "Rows to post", "Value": len(postings)},
                {"Item": "Excluded", "Value": ", ".join(map(str, sorted(exclude)))},
                {"Item": "Sponsor names filled", "Value": ", ".join(f"{s}: {n}" for s, n in sponsor_fill)},
                {"Item": "Mode", "Value": "DRY RUN - nothing written" if args.dry_run else "WRITTEN"},
            ]).to_excel(xw, sheet_name="Summary", index=False)
            review.to_excel(xw, sheet_name="Corrections", index=False)
        print(f"Review file: {args.review_file}")
        if args.dry_run or not postings:
            print("Dry run: nothing written." if args.dry_run else "Nothing written.")
            return 0

        fawry_bridge.assert_periods_unlocked([entry_date])
        start = next_ref_block(db, len(postings))
        txs = [Transaction(
            reference_no=f"{p['prefix']}-{start + i:06d}", batch_id=batch, student_id=p["student_id"],
            scholarship_type_id=p["scholarship_type_id"], transaction_type=p["type"],
            description=p["description"], internal_note=NOTE,
            hours_change=p["hours"], remedial_hours_change=p["remedial"],
            debit=p["debit"], credit=p["credit"], currency=p["currency"], entry_date=entry_date,
            term=args.term, academic_year=args.year,
        ) for i, p in enumerate(postings)]
        bulk_insert_transactions(db, txs)
        for sid, sp in sponsor_fill:
            st = db.get(Student, sid)
            st.sponsor_name = sp
            st.is_sponsored = True
        db.commit()
        print(f"Posted {len(txs)} row(s) in batch {batch}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
