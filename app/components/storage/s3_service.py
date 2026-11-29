"""
AWS S3 service using aioboto3 (async boto3).

Provides upload, pre-signed URL generation, and delete operations.
All functions are async and share ONE long-lived S3 client (opened lazily, closed on
shutdown via ``close()``) so TLS connections are pooled instead of re-created per call.
"""

import asyncio
from contextlib import AsyncExitStack
from typing import Any

import aioboto3
from botocore.config import Config

from app.core.config import settings

# ---------------------------------------------------------------------------
# Module-level session singleton
# ---------------------------------------------------------------------------
_session = aioboto3.Session(
    aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
    aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
    region_name=settings.AWS_REGION,
)

_client: Any = None
_stack: AsyncExitStack | None = None
_client_lock = asyncio.Lock()
_S3_CONFIG = Config(
    max_pool_connections=100,
    connect_timeout=5,
    read_timeout=30,
    retries={"max_attempts": 3, "mode": "standard"},
)


async def _get_client() -> Any:
    """Return the shared S3 client, creating it on first use."""
    global _client, _stack
    if _client is not None:
        return _client
    async with _client_lock:
        if _client is None:
            stack = AsyncExitStack()
            _client = await stack.enter_async_context(_session.client("s3", config=_S3_CONFIG))
            _stack = stack
    return _client


async def close() -> None:
    """Close the shared client (called from the app lifespan on shutdown)."""
    global _client, _stack
    if _stack is not None:
        await _stack.aclose()
    _client = None
    _stack = None


# ---------------------------------------------------------------------------
# S3 key prefix constants
# ---------------------------------------------------------------------------
S3_PREFIX_SCREENSHOTS = "screenshots"
S3_PREFIX_EVIDENCE = "evidence"
S3_PREFIX_QUESTION_IMAGES = "question-images"


# ---------------------------------------------------------------------------
# S3 key naming helpers
# ---------------------------------------------------------------------------


def make_screenshot_key(
    submission_id: str,
    round_n: int,
    ts: str,
    ext: str = ".jpg",
) -> str:
    """
    Build an S3 key for a periodic screenshot.

    Pattern: screenshots/<submission_id>/round_<round_n>/<ts><ext>

    Args:
        submission_id: Unique identifier for the candidate submission.
        round_n:       Interview round number.
        ts:            Timestamp string (e.g. ISO-8601 or Unix epoch).
        ext:           File extension including the leading dot (default ".jpg").

    Returns:
        A slash-delimited S3 object key string.
    """
    return f"{S3_PREFIX_SCREENSHOTS}/{submission_id}/round_{round_n}/{ts}{ext}"


def make_evidence_key(
    submission_id: str,
    round_n: int,
    malpractice_type: str,
    media_type: str,
    ts: str,
    ext: str = "",
) -> str:
    """
    Build an S3 key for a malpractice evidence artifact.

    Pattern: evidence/<submission_id>/round_<round_n>/<malpractice_type>/<media_type>_<ts><ext>

    Args:
        submission_id:     Unique identifier for the candidate submission.
        round_n:           Interview round number.
        malpractice_type:  Category of malpractice (e.g. "tab_switch", "face_absent").
        media_type:        Artifact kind — one of "screen", "face", "clip", "audio".
        ts:                Timestamp string (e.g. ISO-8601 or Unix epoch).
        ext:               File extension including the leading dot (e.g. ".mp4").

    Returns:
        A slash-delimited S3 object key string.
    """
    return (
        f"{S3_PREFIX_EVIDENCE}/{submission_id}/round_{round_n}"
        f"/{malpractice_type}/{media_type}_{ts}{ext}"
    )


def make_question_image_key(category_id: str, ext: str = ".jpg") -> str:
    """
    Build an S3 key for a question/option image uploaded from the question bank.

    Pattern: question-images/<category_id>/<uuid4><ext>

    Args:
        category_id: Question category this image belongs to.
        ext:         File extension including the leading dot (default ".jpg").

    Returns:
        A slash-delimited S3 object key string.
    """
    import uuid

    return f"{S3_PREFIX_QUESTION_IMAGES}/{category_id}/{uuid.uuid4()}{ext}"


# ---------------------------------------------------------------------------
# Core S3 operations
# ---------------------------------------------------------------------------


async def upload(
    file_bytes: bytes,
    s3_key: str,
    content_type: str = "image/jpeg",
) -> str:
    """
    Upload raw bytes to S3 and return the object key.

    Args:
        file_bytes:   Binary content to upload.
        s3_key:       Destination key inside the configured S3 bucket.
        content_type: MIME type for the stored object (default "image/jpeg").

    Returns:
        The s3_key that was used for the upload.
    """
    s3 = await _get_client()
    await s3.put_object(
        Bucket=settings.S3_BUCKET_NAME,
        Key=s3_key,
        Body=file_bytes,
        ContentType=content_type,
    )
    return s3_key


async def get_presigned_url(s3_key: str, expires_in: int = 3600) -> str:
    """
    Generate a pre-signed GET URL for an S3 object.

    Args:
        s3_key:     Key of the object inside the configured S3 bucket.
        expires_in: URL validity duration in seconds (default 3600 = 1 hour).

    Returns:
        A pre-signed HTTPS URL string that allows unauthenticated GET access
        for the specified duration.
    """
    s3 = await _get_client()
    url: str = await s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={
            "Bucket": settings.S3_BUCKET_NAME,
            "Key": s3_key,
        },
        ExpiresIn=expires_in,
    )
    return url


async def delete(s3_key: str) -> None:
    """
    Delete an object from S3.

    Args:
        s3_key: Key of the object to remove from the configured S3 bucket.
    """
    s3 = await _get_client()
    await s3.delete_object(
        Bucket=settings.S3_BUCKET_NAME,
        Key=s3_key,
    )


# ---------------------------------------------------------------------------
# Direct-to-S3 uploads (browser PUTs straight to S3; the API never sees the bytes)
# ---------------------------------------------------------------------------


async def create_presigned_put(
    s3_key: str,
    content_type: str,
    size: int,
    sha256_b64: str,
    expires_in: int = 300,
) -> str:
    """Pre-signed PUT URL bound to an exact content type, size and SHA-256.

    ContentLength and ChecksumSHA256 are part of the signature, so S3 itself rejects any
    body whose size or digest differs from what the API approved.
    """
    s3 = await _get_client()
    url: str = await s3.generate_presigned_url(
        ClientMethod="put_object",
        Params={
            "Bucket": settings.S3_BUCKET_NAME,
            "Key": s3_key,
            "ContentType": content_type,
            "ContentLength": size,
            "ChecksumSHA256": sha256_b64,
        },
        ExpiresIn=expires_in,
    )
    return url


async def head(s3_key: str) -> dict | None:
    """Object metadata (size + stored SHA-256), or None if the object does not exist."""
    s3 = await _get_client()
    try:
        res: dict = await s3.head_object(
            Bucket=settings.S3_BUCKET_NAME, Key=s3_key, ChecksumMode="ENABLED"
        )
    except s3.exceptions.ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise
    return res


async def get_head_bytes(s3_key: str, n: int = 16) -> bytes:
    """First ``n`` bytes of an object (for magic-byte sniffing)."""
    s3 = await _get_client()
    res = await s3.get_object(Bucket=settings.S3_BUCKET_NAME, Key=s3_key, Range=f"bytes=0-{n - 1}")
    data: bytes = await res["Body"].read()
    return data
