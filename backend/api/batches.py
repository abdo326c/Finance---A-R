import io
import logging
import pandas as pd
import notifications
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from models import get_db, Transaction, DeletedBatchLog, PaymentLink, PaymentPlanFeeLog, write_audit, Student, StudentScholarship, get_current_workspace
from linked_payments import LINKED_PAYMENT_TYPE, get_linked_payments, query_links, resolve_links
from api.auth import require_accountant, require_admin
import fawry_bridge
from export_utils import dataframe_to_compressed_excel
from security import safe_filename, sanitize_dataframe_for_excel

logger = logging.getLogger(__name__)

router = APIRouter()

@router.get("/active")
def get_active_batches(current_user = Depends(require_accountant), db: Session = Depends(get_db)):
    from read_cache import get_or_compute

    def _compute():
        summaries = (
            db.query(
                Transaction.batch_id,
                Transaction.transaction_type,
                func.count(Transaction.id).label("records"),
                func.sum(Transaction.debit).label("total_debit"),
                func.sum(Transaction.credit).label("total_credit"),
                func.max(Transaction.created_at).label("uploaded_at"),
            )
            .filter(Transaction.batch_id.isnot(None))
            .group_by(Transaction.batch_id, Transaction.transaction_type)
            .order_by(func.max(Transaction.created_at).desc())
            .all()
        )

        out = [
            {
                "batch_id": b.batch_id,
                "type": b.transaction_type,
                "records": b.records,
                "total_debit": b.total_debit,
                "total_credit": b.total_credit,
                "uploaded_at": b.uploaded_at
            } for b in summaries
        ]

        # Linked Fawry payments (amounts read live from Fawry). Only links that belong to
        # a batch are resolved, not every payment link in the system.
        batch_links = db.query(PaymentLink).filter(PaymentLink.batch_id.isnot(None)).all()
        if batch_links:
            uploaded: dict[str, object] = {}
            for link in batch_links:
                prev = uploaded.get(link.batch_id)
                if prev is None or (link.created_at is not None and link.created_at > prev):
                    uploaded[link.batch_id] = link.created_at
            by_batch: dict[str, list] = {}
            for p in resolve_links(batch_links):
                if p.batch_id:
                    by_batch.setdefault(p.batch_id, []).append(p)
            for bid, uploaded_at in uploaded.items():
                pays = by_batch.get(bid, [])
                out.append({
                    "batch_id": bid,
                    "type": LINKED_PAYMENT_TYPE,
                    "records": len(pays),
                    "total_debit": 0.0,
                    "total_credit": round(sum(p.credit for p in pays), 2),
                    "uploaded_at": uploaded_at,
                })
            out.sort(key=lambda b: str(b["uploaded_at"] or ""), reverse=True)
        return out

    return get_or_compute(get_current_workspace(), "active_batches", 60.0, _compute)

@router.get("/export/{batch_id}")
def export_batch(batch_id: str, current_user = Depends(require_accountant), db: Session = Depends(get_db)):
    sql = text("""
        SELECT t.reference_no AS "Ref No", t.student_id AS "Student ID",
            s.name AS "Student Name", t.transaction_type AS "Type",
            t.description AS "Description", t.entry_date AS "Date",
            t.term AS "Term", t.academic_year AS "Year",
            t.hours_change AS "Hours", COALESCE(t.currency, 'EGP') AS "Currency",
            t.debit AS "Debit", t.credit AS "Credit"
        FROM transactions t LEFT JOIN students s ON t.student_id=s.id
        WHERE t.batch_id=:bid ORDER BY t.id
    """)
    
    res = db.execute(sql, {"bid": batch_id})
    rows = res.fetchall()
    df = pd.DataFrame(rows, columns=list(res.keys()))
    linked = get_linked_payments(db, batch_id=batch_id)
    if linked:
        names = {s.id: s.name for s in db.query(Student).filter(Student.id.in_({p.student_id for p in linked})).all()}
        extra = pd.DataFrame([{
            "Ref No": p.reference_no, "Student ID": p.student_id, "Student Name": names.get(p.student_id),
            "Type": p.transaction_type, "Description": p.description, "Date": p.entry_date,
            "Term": p.term, "Year": p.academic_year, "Hours": 0.0, "Currency": p.currency,
            "Debit": 0.0, "Credit": p.credit,
        } for p in linked])
        df = extra if df.empty else pd.concat([df, extra], ignore_index=True)
    if df.empty:
        raise HTTPException(status_code=404, detail="Batch ID not found or is empty.")
    fawry_dir = fawry_bridge.get_students_by_ids(df["Student ID"].dropna().tolist()) if not df.empty else {}
    if fawry_dir and not df.empty:
        df["Student Name"] = [
            (fawry_dir[int(sid)].full_name or cur) if pd.notna(sid) and int(sid) in fawry_dir else (cur or f"Student {sid}")
            for sid, cur in zip(df["Student ID"], df["Student Name"])
        ]
    df = sanitize_dataframe_for_excel(df)
    xlsx_bytes = dataframe_to_compressed_excel(df, sheet_name="Batch")

    fname = safe_filename(f"Batch_{batch_id}.xlsx", "Batch.xlsx")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'}
    )

@router.delete("/{batch_id}")
def delete_batch(
    batch_id: str, 
    current_user = Depends(require_admin),
    db: Session = Depends(get_db)
):
        
    summaries = (
        db.query(
            Transaction.batch_id,
            Transaction.transaction_type,
            func.count(Transaction.id).label("records"),
            func.sum(Transaction.debit).label("total_debit"),
            func.sum(Transaction.credit).label("total_credit")
        )
        .filter(Transaction.batch_id == batch_id)
        .group_by(Transaction.batch_id, Transaction.transaction_type)
        .all()
    )
    
    links = query_links(db, batch_id=batch_id)
    if not summaries and not links:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found.")

    batch_dates = [
        r[0]
        for r in db.query(Transaction.entry_date).filter(Transaction.batch_id == batch_id).distinct().all()
        if r[0] is not None
    ]
    linked = resolve_links(links) if links else []
    batch_dates += [p.entry_date for p in linked]
    fawry_bridge.assert_periods_unlocked(batch_dates)

    types = {b.transaction_type for b in summaries} | ({LINKED_PAYMENT_TYPE} if links else set())
    total_records = sum(b.records for b in summaries) + len(links)
    
    try:
        db.add(DeletedBatchLog(
            batch_id=batch_id,
            transaction_type=" & ".join(sorted(types)),
            record_count=total_records,
            total_debit=sum(b.total_debit or 0 for b in summaries),
            total_credit=sum(b.total_credit or 0 for b in summaries) + sum(p.credit for p in linked),
            deleted_by=current_user.username
        ))
        
        db.query(Transaction).filter(Transaction.batch_id == batch_id).delete()
        # Unlinks the Fawry payments; the payments themselves stay in Fawry.
        db.query(PaymentLink).filter(PaymentLink.batch_id == batch_id).delete()
        # Clear any Payment Plan fee dedup records tied to this batch so reversed fees can be re-evaluated if needed
        db.query(PaymentPlanFeeLog).filter(PaymentPlanFeeLog.batch_id == batch_id).delete()
        
        # Safely deactivate any student scholarships that were created/activated by this batch
        db.query(StudentScholarship).filter(
            StudentScholarship.internal_note == f"Imported from {batch_id}"
        ).update({"is_active": False}, synchronize_session=False)
        
        write_audit(db, current_user.username, "DELETE_BATCH", batch_id, f"{total_records} records removed")
        db.commit()
        from api.fawry_sync import invalidate_inbox_cache
        invalidate_inbox_cache()
    except Exception:
        db.rollback()
        logger.exception("Failed to delete batch %s", batch_id)
        raise HTTPException(status_code=500, detail="Failed to delete batch.")
        
    notifications.add_notification(
        category="batch", severity="warning", audience=notifications.module_audience(get_current_workspace()),
        title=f"Batch {batch_id} deleted",
        body=f"{total_records} record(s) removed by {current_user.username}. Payments it posted show as unposted again.",
        link_app="ar", link_path="/batches", actor=current_user.username,
    )
    return {"message": f"Batch {batch_id} successfully deleted.", "deleted_records": total_records}

@router.get("/deleted")
def get_deleted_batches(current_user = Depends(require_accountant), db: Session = Depends(get_db)):
    logs = db.query(DeletedBatchLog).order_by(DeletedBatchLog.deleted_at.desc()).all()
    
    return [
        {
            "id": l.id,
            "batch_id": l.batch_id,
            "type": l.transaction_type,
            "records": l.record_count,
            "total_debit": l.total_debit,
            "total_credit": l.total_credit,
            "deleted_by": l.deleted_by,
            "deleted_at": l.deleted_at
        } for l in logs
    ]
