"""Cloudflare R2 (S3-compatible) private object storage helper for student attachments."""
from __future__ import annotations

import os
from functools import lru_cache


class R2NotConfiguredError(RuntimeError):
    """Raised when Cloudflare R2 environment variables are not configured."""


class R2ObjectNotFoundError(FileNotFoundError):
    """Raised when the requested object does not exist in Cloudflare R2."""


def _read_r2_config() -> tuple[str, str, str, str]:
    account_id = os.getenv("R2_ACCOUNT_ID", "").strip()
    access_key = os.getenv("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.getenv("R2_BUCKET_NAME", "").strip()
    endpoint = os.getenv("R2_ENDPOINT_URL", "").strip()
    if not endpoint and account_id:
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

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(signature_version="s3v4"),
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


def upload_object(key: str, data: bytes, content_type: str) -> None:
    """Upload raw bytes to Cloudflare R2 under the given object key."""
    client, bucket = _get_client()
    client.put_object(
        Bucket=bucket,
        Key=key,
        Body=data,
        ContentType=content_type,
    )


def download_object(key: str) -> tuple[bytes, str]:
    """Download object bytes and content-type from Cloudflare R2."""
    client, bucket = _get_client()
    try:
        resp = client.get_object(Bucket=bucket, Key=key)
    except Exception as exc:
        if _is_not_found_client_error(exc):
            raise R2ObjectNotFoundError(f"Attachment object '{key}' was not found in R2.") from exc
        raise
    body = resp["Body"].read()
    content_type = str(resp.get("ContentType") or "application/octet-stream")
    return body, content_type


def delete_object(key: str) -> None:
    """Delete an object from Cloudflare R2 (ignores missing objects)."""
    client, bucket = _get_client()
    try:
        client.delete_object(Bucket=bucket, Key=key)
    except Exception as exc:
        if _is_not_found_client_error(exc):
            return
        raise
