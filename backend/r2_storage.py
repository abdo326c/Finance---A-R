"""Cloudflare R2 (S3-compatible) private object storage helper for student attachments."""
from __future__ import annotations

import logging
import os
from functools import lru_cache

logger = logging.getLogger(__name__)


class R2NotConfiguredError(RuntimeError):
    """Raised when Cloudflare R2 environment variables are not configured."""


class R2ObjectNotFoundError(FileNotFoundError):
    """Raised when the requested object does not exist in Cloudflare R2."""


class R2StorageError(RuntimeError):
    """Raised when an R2 S3 operation fails."""


def _normalize_endpoint(raw: str, bucket: str) -> str:
    endpoint = raw.strip().rstrip("/")
    if not endpoint:
        return ""
    low = endpoint.lower()
    if low.startswith("https://"):
        endpoint = "https://" + endpoint[8:]
    elif low.startswith("http://"):
        endpoint = "http://" + endpoint[7:]
    else:
        endpoint = "https://" + endpoint
    if bucket and endpoint.lower().endswith(f"/{bucket.lower()}"):
        endpoint = endpoint[: -(len(bucket) + 1)].rstrip("/")
    return endpoint


def _read_r2_config() -> tuple[str, str, str, str]:
    account_id = os.getenv("R2_ACCOUNT_ID", "").strip()
    access_key = os.getenv("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.getenv("R2_BUCKET_NAME", "").strip()
    raw_endpoint = os.getenv("R2_ENDPOINT_URL", "").strip()
    endpoint = _normalize_endpoint(raw_endpoint, bucket)
    if not endpoint and account_id:
        if account_id.lower().startswith(("http://", "https://")):
            endpoint = _normalize_endpoint(account_id, bucket)
        else:
            endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
    return endpoint, access_key, secret_key, bucket


def is_r2_configured() -> bool:
    """Return True when all required Cloudflare R2 environment variables are set."""
    endpoint, access_key, secret_key, bucket = _read_r2_config()
    return bool(endpoint and access_key and secret_key and bucket)


@lru_cache(maxsize=4)
def _cached_s3_client(endpoint: str, access_key: str, secret_key: str):
    import boto3
    from botocore.config import Config

    try:
        cfg = Config(
            signature_version="s3v4",
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
    except TypeError:
        cfg = Config(signature_version="s3v4")

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=cfg,
    )


def _get_client():
    endpoint, access_key, secret_key, bucket = _read_r2_config()
    if not (endpoint and access_key and secret_key and bucket):
        raise R2NotConfiguredError(
            "Cloudflare R2 is not configured. Set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, and R2_BUCKET_NAME."
        )
    return _cached_s3_client(endpoint, access_key, secret_key), bucket


def _is_not_found_client_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if not isinstance(resp, dict):
        return False
    err_code = str((resp.get("Error") or {}).get("Code", "")).strip()
    http_status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return err_code in ("NoSuchKey", "404", "NotFound") or http_status == 404


def _format_s3_error(op: str, exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        err = resp.get("Error") or {}
        code = str(err.get("Code") or "").strip()
        msg = str(err.get("Message") or "").strip()
        if code or msg:
            return f"R2 {op} failed ({code or 'Error'}): {msg or 'Storage request rejected.'}"
    return f"R2 {op} failed ({type(exc).__name__}): {exc}"


def upload_object(key: str, data: bytes, content_type: str) -> None:
    """Upload raw bytes to Cloudflare R2 under the given object key."""
    try:
        client, bucket = _get_client()
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
    except R2NotConfiguredError:
        raise
    except Exception as exc:
        logger.warning("R2 upload failed for key=%s: %s", key, exc)
        raise R2StorageError(_format_s3_error("upload", exc)) from exc


def download_object(key: str) -> tuple[bytes, str]:
    """Download object bytes and content-type from Cloudflare R2."""
    try:
        client, bucket = _get_client()
        resp = client.get_object(Bucket=bucket, Key=key)
        body = resp["Body"].read()
    except R2NotConfiguredError:
        raise
    except Exception as exc:
        if _is_not_found_client_error(exc):
            raise R2ObjectNotFoundError(f"Attachment object '{key}' was not found in R2.") from exc
        logger.warning("R2 download failed for key=%s: %s", key, exc)
        raise R2StorageError(_format_s3_error("download", exc)) from exc
    content_type = str(resp.get("ContentType") or "application/octet-stream")
    return body, content_type


def delete_object(key: str) -> None:
    """Delete an object from Cloudflare R2 (ignores missing objects)."""
    try:
        client, bucket = _get_client()
        client.delete_object(Bucket=bucket, Key=key)
    except R2NotConfiguredError:
        raise
    except Exception as exc:
        if _is_not_found_client_error(exc):
            return
        logger.warning("R2 delete failed for key=%s: %s", key, exc)
        raise R2StorageError(_format_s3_error("delete", exc)) from exc
