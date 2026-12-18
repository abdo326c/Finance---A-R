"""Student profile attachments API backed by Cloudflare R2 private object storage."""
from __future__ import annotations

import datetime
import logging
import os
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from api.auth import get_current_user, require_editor
import file_compression
from models import StudentAttachment, get_current_workspace, get_db, write_audit
import r2_storage
from security import safe_filename

logger = logging.getLogger(__name__)


STORAGE_UNAVAILABLE = "File storage is not available right now. Please try again later or contact an administrator."
STORAGE_FAILED = "The file could not be read or saved in storage. Please try again."


def _storage_error(exc: Exception, status_code: int) -> HTTPException:
    """Log the storage detail (bucket keys, provider codes) here; tell the browser only
    that storage failed."""
    logger.warning("File storage error: %s", exc, exc_info=exc)
    return HTTPException(
        status_code=status_code,
        detail=STORAGE_UNAVAILABLE if status_code == 503 else STORAGE_FAILED,
    )

router = APIRouter()

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB

ALLOWED_CATEGORIES = (
    "Profile Document",
    "Invoice",
    "Payment Receipt",
    "Scholarship",
    "Clearance",
    "ID / Document",
    "Other",
)
_ALLOWED_CATEGORY_SET = set(ALLOWED_CATEGORIES)
_ALLOWED_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png", ".webp")


def _serialize_attachment(row: StudentAttachment) -> dict:
    created = row.created_at.isoformat() if hasattr(row.created_at, "isoformat") and row.created_at else (str(row.created_at) if row.created_at else None)
    return {
        "id": row.id,
        "student_id": row.student_id,
        "category": row.category,
        "reference_no": row.reference_no,
        "original_filename": row.original_filename,
        "content_type": row.content_type,
        "size_bytes": row.size_bytes,
        "notes": row.notes,
        "uploaded_by": row.uploaded_by,
        "created_at": created,
    }


@router.get("/status")
def get_attachments_status(_current_user=Depends(get_current_user)):
    return {
        "configured": r2_storage.is_r2_configured(),
        "max_size_mb": MAX_ATTACHMENT_BYTES // (1024 * 1024),
        "allowed_extensions": list(_ALLOWED_EXTENSIONS),
        "categories": list(ALLOWED_CATEGORIES),
    }


@router.get("/student/{student_id}")
def list_student_attachments(
    student_id: int,
    _current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(StudentAttachment)
        .filter(StudentAttachment.student_id == student_id)
        .order_by(StudentAttachment.created_at.desc(), StudentAttachment.id.desc())
        .all()
    )
    items = [_serialize_attachment(r) for r in rows]
    total_bytes = sum(int(r.size_bytes or 0) for r in rows)
    return {
        "configured": r2_storage.is_r2_configured(),
        "items": items,
        "total_bytes": total_bytes,
    }


@router.post("/student/{student_id}", status_code=201)
async def upload_student_attachment(
    student_id: int,
    file: UploadFile = File(...),
    category: str = Form("Profile Document"),
    reference_no: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    current_user=Depends(require_editor),
    db: Session = Depends(get_db),
):
    if not r2_storage.is_r2_configured():
        raise HTTPException(
            status_code=503,
            detail="Cloudflare R2 attachment storage is not configured on this server.",
        )

    clean_category = str(category or "Profile Document").strip() or "Profile Document"
    if clean_category not in _ALLOWED_CATEGORY_SET:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category '{clean_category}'. Allowed: {', '.join(ALLOWED_CATEGORIES)}.",
        )

    raw_bytes = await file.read(MAX_ATTACHMENT_BYTES + 1)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds the {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB maximum attachment limit.",
        )

    clean_name = safe_filename(file.filename or "attachment", fallback="attachment")
    stem, ext = os.path.splitext(clean_name)
    detected_ct = file_compression.detect_magic_media_type(ext, raw_bytes)
    if not detected_ct:
        raise HTTPException(
            status_code=400,
            detail="Unsupported or mismatched file type. Allowed: PDF, JPG, JPEG, PNG, WebP.",
        )

    final_bytes, final_ext, final_ct = file_compression.optimize_file(raw_bytes, ext.lower(), detected_ct)
    stored_filename = f"{stem}{final_ext}"[:180] if final_ext != ext.lower() else clean_name
    clean_ref = str(reference_no or "").strip()[:64] or None
    clean_notes = str(notes or "").strip()[:500] or None

    ws = get_current_workspace()
    date_part = datetime.date.today().strftime("%Y%m%d")
    storage_key = f"{ws}/{student_id}/{date_part}_{uuid.uuid4().hex[:12]}{final_ext}"

    try:
        r2_storage.upload_object(storage_key, final_bytes, final_ct)
    except r2_storage.R2NotConfiguredError as exc:
        raise _storage_error(exc, 503) from exc
    except r2_storage.R2StorageError as exc:
        raise _storage_error(exc, 502) from exc

    row = StudentAttachment(
        student_id=student_id,
        category=clean_category,
        reference_no=clean_ref,
        original_filename=stored_filename,
        content_type=final_ct,
        size_bytes=len(final_bytes),
        storage_key=storage_key,
        notes=clean_notes,
        uploaded_by=current_user.username,
    )
    try:
        db.add(row)
        write_audit(
            db,
            current_user.username,
            "UPLOAD_ATTACHMENT",
            target=f"Student {student_id}",
            detail=f"{clean_category} | {stored_filename} ({len(final_bytes)} B)",
        )
        db.commit()
        db.refresh(row)
    except Exception:
        db.rollback()
        try:
            r2_storage.delete_object(storage_key)
        except Exception:
            logger.warning("Failed to clean up orphaned R2 object %s after DB error", storage_key, exc_info=True)
        raise

    payload = _serialize_attachment(row)
    payload["original_size_bytes"] = len(raw_bytes)
    return payload


@router.get("/{attachment_id}/file")
def get_attachment_file(
    attachment_id: int,
    download: bool = False,
    _current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(StudentAttachment, attachment_id)
    if not row:
        raise HTTPException(status_code=404, detail="Attachment not found.")

    try:
        data, r2_ct = r2_storage.download_object(row.storage_key)
    except r2_storage.R2NotConfiguredError as exc:
        raise _storage_error(exc, 503) from exc
    except r2_storage.R2ObjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Attachment file missing from storage.") from exc
    except r2_storage.R2StorageError as exc:
        raise _storage_error(exc, 502) from exc

    disp = "attachment" if download else "inline"
    fname = safe_filename(row.original_filename or "attachment", fallback="attachment")
    media_type = row.content_type or r2_ct or "application/octet-stream"
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Content-Disposition": f'{disp}; filename="{fname}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/{attachment_id}")
def delete_student_attachment(
    attachment_id: int,
    current_user=Depends(require_editor),
    db: Session = Depends(get_db),
):
    row = db.get(StudentAttachment, attachment_id)
    if not row:
        raise HTTPException(status_code=404, detail="Attachment not found.")

    if not r2_storage.is_r2_configured():
        raise HTTPException(
            status_code=503,
            detail="Cloudflare R2 attachment storage is not configured on this server.",
        )

    try:
        r2_storage.delete_object(row.storage_key)
    except r2_storage.R2NotConfiguredError as exc:
        raise _storage_error(exc, 503) from exc
    except r2_storage.R2StorageError as exc:
        raise _storage_error(exc, 502) from exc

    sid = row.student_id
    cat = row.category
    fname = row.original_filename
    db.delete(row)
    write_audit(
        db,
        current_user.username,
        "DELETE_ATTACHMENT",
        target=f"Student {sid}",
        detail=f"{cat} | {fname}",
    )
    db.commit()
    return {"deleted": True, "id": attachment_id}
