"""Quality-preserving compression helpers for PDFs and images."""
from __future__ import annotations

import io
import logging

logger = logging.getLogger(__name__)

MAX_IMAGE_DIMENSION = 1800
MAX_PDF_IMAGE_DIMENSION = 2000
_MIN_PDF_IMAGE_OPT_BYTES = 64 * 1024


def detect_magic_media_type(ext: str, data: bytes) -> str | None:
    """Validate magic bytes for PDF and supported image formats; return canonical MIME type or None."""
    ext_low = (ext or "").lower()
    if ext_low == ".pdf" and data.startswith(b"%PDF-"):
        return "application/pdf"
    if ext_low in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if ext_low == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if ext_low == ".webp" and len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def compress_image(data: bytes, ext: str, content_type: str) -> tuple[bytes, str, str]:
    """Optimize standalone photos/scans to WebP/progressive JPEG without losing readability."""
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
            if max(img.size) > MAX_IMAGE_DIMENSION:
                img = img.copy()
                img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), resampling)

            # Prefer WebP when smaller (preserves alpha if present)
            try:
                webp_buf = io.BytesIO()
                target_img = (
                    img
                    if img.mode in ("RGB", "RGBA")
                    else img.convert("RGBA" if "A" in img.getbands() else "RGB")
                )
                target_img.save(webp_buf, format="WEBP", quality=84, method=6)
                webp_bytes = webp_buf.getvalue()
                if webp_bytes and len(webp_bytes) < len(data):
                    return webp_bytes, ".webp", "image/webp"
            except Exception:
                pass

            # Fallback: optimized progressive JPEG
            try:
                jpeg_buf = io.BytesIO()
                rgb_img = img if img.mode == "RGB" else img.convert("RGB")
                rgb_img.save(jpeg_buf, format="JPEG", quality=84, optimize=True, progressive=True)
                jpeg_bytes = jpeg_buf.getvalue()
                if jpeg_bytes and len(jpeg_bytes) < len(data):
                    return jpeg_bytes, ".jpg", "image/jpeg"
            except Exception:
                pass
    except Exception:
        logger.debug("Image compression skipped; keeping original bytes", exc_info=True)

    return data, ext, content_type


def compress_pdf(data: bytes) -> bytes:
    """Losslessly compress PDF streams/objects and optimize oversized embedded scan images."""
    if not data.startswith(b"%PDF-"):
        return data

    try:
        from PIL import Image
        from pypdf import PdfReader, PdfWriter
    except Exception:
        logger.debug("pypdf or PIL unavailable; skipping PDF compression", exc_info=True)
        return data

    try:
        reader = PdfReader(io.BytesIO(data))
        if getattr(reader, "is_encrypted", False):
            return data

        writer = PdfWriter()
        writer.clone_document_from_reader(reader)

        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)

        for page in writer.pages:
            try:
                page.compress_content_streams(level=9)
            except Exception:
                logger.debug("compress_content_streams skipped on page", exc_info=True)

            try:
                images = list(page.images)
            except Exception:
                images = []

            for image_file in images:
                try:
                    raw_img_bytes = getattr(image_file, "data", b"") or b""
                    pil_img = getattr(image_file, "image", None)
                    if pil_img is None:
                        continue
                    w, h = pil_img.size
                    if len(raw_img_bytes) <= _MIN_PDF_IMAGE_OPT_BYTES and max(w, h) <= MAX_PDF_IMAGE_DIMENSION:
                        continue
                    if pil_img.mode in ("RGBA", "LA", "PA"):
                        continue

                    opt_img = pil_img
                    if max(w, h) > MAX_PDF_IMAGE_DIMENSION:
                        opt_img = pil_img.copy()
                        opt_img.thumbnail((MAX_PDF_IMAGE_DIMENSION, MAX_PDF_IMAGE_DIMENSION), resampling)
                    elif opt_img.mode not in ("RGB", "L"):
                        opt_img = opt_img.convert("RGB")

                    image_file.replace(opt_img, quality=82)
                except Exception:
                    logger.debug("Embedded PDF image replacement skipped", exc_info=True)

        if hasattr(writer, "compress_identical_objects"):
            try:
                writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
            except Exception:
                logger.debug("compress_identical_objects skipped", exc_info=True)

        if reader.metadata:
            try:
                writer.add_metadata(dict(reader.metadata))
            except Exception:
                pass

        out_buf = io.BytesIO()
        writer.write(out_buf)
        compressed = out_buf.getvalue()
        if compressed and compressed.startswith(b"%PDF-") and len(compressed) < len(data):
            return compressed
    except Exception:
        logger.debug("PDF compression failed; keeping original bytes", exc_info=True)

    return data


def optimize_file(data: bytes, ext: str, content_type: str) -> tuple[bytes, str, str]:
    """Dispatch PDFs and images to quality-preserving compression; pass others unchanged."""
    ext_low = (ext or "").lower()
    ct_low = (content_type or "").lower()
    if ct_low == "application/pdf" or ext_low == ".pdf":
        return compress_pdf(data), ".pdf", "application/pdf"
    if ct_low.startswith("image/") or ext_low in (".jpg", ".jpeg", ".png", ".webp"):
        return compress_image(data, ext_low, content_type)
    return data, ext_low, content_type
