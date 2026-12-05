import io
import logging
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from models import get_db, Transaction, DeletedBatchLog, write_audit, Student, StudentScholarship
from api.auth import require_accountant, require_admin
import fawry_bridge
from export_utils import dataframe_to_compressed_excel
from security import safe_filename, sanitize_dataframe_for_excel

logger = logging.getLogger(__name__)

router = APIRouter()

@router.get("/active")
def get_active_batches(current_user = Depends(require_accountant), db: Session = Depends(get_db)):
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
    
    return [
        {
            "batch_id": b.batch_id,
            "type": b.transaction_type,
            "records": b.records,
            "total_debit": b.total_debit,
            "total_credit": b.total_credit,
            "uploaded_at": b.uploaded_at
        } for b in summaries
    ]

@router.get("/export/{batch_id}")
def export_batch(batch_id: str, current_user = Depends(require_accountant), db: Session = Depends(get_db)):
    sql = text("""
        SELECT t.reference_no AS "Ref No", t.student_id AS "Student ID",
            s.name AS "Student Name", t.transaction_type AS "Type",
            t.description AS "Description", t.entry_date AS "Date",
            t.term AS "Term", t.academic_year AS "Year",
            t.hours_change AS "Hours", t.debit AS "Debit", t.credit AS "Credit"
        FROM transactions t LEFT JOIN students s ON t.student_id=s.id
        WHERE t.batch_id=:bid ORDER BY t.id
    """)
    
    res = db.execute(sql, {"bid": batch_id})
    rows = res.fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail="Batch ID not found or is empty.")
    df = pd.DataFrame(rows, columns=list(res.keys()))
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
    
    if not summaries:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found.")

    batch_dates = [
        r[0]
        for r in db.query(Transaction.entry_date).filter(Transaction.batch_id == batch_id).distinct().all()
        if r[0] is not None
    ]
    fawry_bridge.assert_periods_unlocked(batch_dates)

    total_records = sum(b.records for b in summaries)
    
    try:
        db.add(DeletedBatchLog(
            batch_id=batch_id,
            transaction_type=" & ".join({b.transaction_type for b in summaries}),
            record_count=total_records,
            total_debit=sum(b.total_debit or 0 for b in summaries),
            total_credit=sum(b.total_credit or 0 for b in summaries),
            deleted_by=current_user.username
        ))
        
        db.query(Transaction).filter(Transaction.batch_id == batch_id).delete()
        
        # Safely deactivate any student scholarships that were created/activated by this batch
        db.query(StudentScholarship).filter(
            StudentScholarship.internal_note == f"Imported from {batch_id}"
        ).update({"is_active": False}, synchronize_session=False)
        
        write_audit(db, current_user.username, "DELETE_BATCH", batch_id, f"{total_records} records removed")
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to delete batch %s", batch_id)
        raise HTTPException(status_code=500, detail="Failed to delete batch.")
        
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
