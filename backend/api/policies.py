import mimetypes
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session, defer

from api.auth import get_current_user, require_admin
from models import PolicyDocument, get_db, write_audit
from security import read_upload_bounded, safe_filename

router = APIRouter()

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
ALLOWED_POLICY_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".png", ".jpg", ".jpeg", ".txt")


@router.get("/")
def get_documents(academic_year: str = None, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    query = db.query(PolicyDocument).options(defer(PolicyDocument.file_data))
    if academic_year:
        query = query.filter(PolicyDocument.academic_year == academic_year)

    docs = query.order_by(PolicyDocument.uploaded_at.desc()).all()

    return [{
        "id": d.id,
        "title": d.title,
        "academic_year": d.academic_year,
        "file_name": d.file_name,
        "uploaded_by": d.uploaded_by,
        "uploaded_at": d.uploaded_at,
    } for d in docs]


@router.get("/years")
def get_document_years(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    years = db.query(PolicyDocument.academic_year).distinct().all()
    return [y[0] for y in years]


@router.post("/upload")
def upload_document(
    title: str = Form(...),
    academic_year: str = Form(...),
    file: UploadFile = File(...),
    current_user=Depends(require_admin),
    db: Session = Depends(get_db),
):
    contents = read_upload_bounded(file, max_bytes=MAX_FILE_SIZE, allowed_exts=ALLOWED_POLICY_EXTS)
    clean_name = safe_filename(file.filename or "policy.pdf", "policy.pdf")

    new_doc = PolicyDocument(
        title=title.strip(),
        academic_year=academic_year.strip(),
        file_name=clean_name,
        file_data=contents,
        uploaded_by=current_user.username,
    )

    db.add(new_doc)
    db.flush()
    write_audit(db, current_user.username, "UPLOAD_POLICY", f"doc_id={new_doc.id}", clean_name)
    db.commit()
    db.refresh(new_doc)

    return {"message": "Document uploaded successfully", "id": new_doc.id}


@router.delete("/{doc_id}")
def delete_document(doc_id: int, current_user=Depends(require_admin), db: Session = Depends(get_db)):
    doc = db.query(PolicyDocument).filter(PolicyDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    clean_name = doc.file_name
    db.delete(doc)
    write_audit(db, current_user.username, "DELETE_POLICY", f"doc_id={doc_id}", clean_name)
    db.commit()
    return {"message": "Document deleted successfully"}


@router.get("/{doc_id}/download")
def download_document(doc_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    doc = db.query(PolicyDocument).filter(PolicyDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    clean_name = safe_filename(doc.file_name, "policy.pdf")
    content_type, _ = mimetypes.guess_type(clean_name)
    if not content_type:
        content_type = "application/octet-stream"

    return Response(
        content=doc.file_data,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{clean_name}"'},
    )
