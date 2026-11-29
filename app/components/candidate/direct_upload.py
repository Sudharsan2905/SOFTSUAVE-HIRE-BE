"""Direct-to-S3 upload tickets for screenshots and malpractice evidence clips.

Flow: the browser asks for a ticket (declaring size + SHA-256), PUTs the file straight to
S3 with the returned URL, then confirms. The ticket is single-use (deleted on confirm) and
short-lived. At confirm the API re-checks size and checksum on the stored object and sniffs
its magic bytes, so the anti-tamper guarantees of the old multipart path still hold. The
SHA-256 is persisted next to the key.
"""

import base64
import binascii
import uuid
from datetime import timedelta

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.common import uploads
from app.common.constants.app_constants import SubmissionStatus
from app.common.constants.messages import ErrorMessages
from app.common.exceptions import AppException, NotFoundException, ValidationException
from app.common.utils import utcnow
from app.components.candidate import candidate_service
from app.components.storage import s3_service
from app.core.logging import logger

TICKET_TTL_SECONDS = 300
_ACTIVE = [SubmissionStatus.IN_PROGRESS, SubmissionStatus.ON_HOLD]

# kind -> (allowed sniffed types, max bytes)
_KINDS: dict[str, tuple[set[str], int]] = {
    "screenshot": ({uploads.MIME_JPEG, uploads.MIME_PNG}, 2 * 1024 * 1024),
    "video_chunk": ({uploads.MIME_WEBM, uploads.MIME_MP4}, 50 * 1024 * 1024),
    "audio_clip": ({uploads.MIME_WEBM, uploads.MIME_OGG, uploads.MIME_MP3}, 10 * 1024 * 1024),
}
_EVENT_FIELDS = {"video_chunk": "screen_video_s3_key", "audio_clip": "audio_clip_s3_key"}


def _validate_sha256(sha256_b64: str) -> None:
    try:
        ok = len(base64.b64decode(sha256_b64, validate=True)) == 32
    except (binascii.Error, ValueError):
        ok = False
    if not ok:
        raise ValidationException("sha256 must be a base64-encoded SHA-256 digest")


async def _load_submission(
    db: AsyncIOMotorDatabase, submission_id: str, candidate_id: str, projection: dict
) -> dict:
    if not ObjectId.is_valid(submission_id):
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)
    sub = await db.assessment_submissions.find_one(
        {"_id": ObjectId(submission_id), "candidate_id": ObjectId(candidate_id)}, projection
    )
    if not sub:
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)
    return dict(sub)


async def _issue(
    db: AsyncIOMotorDatabase,
    *,
    kind: str,
    submission_id: str,
    candidate_id: str,
    key: str,
    content_type: str,
    size: int,
    sha256: str,
    event_index: int | None = None,
) -> dict:
    ticket_id = uuid.uuid4().hex
    now = utcnow()
    await db.upload_tickets.insert_one(
        {
            "_id": ticket_id,
            "kind": kind,
            "submission_id": ObjectId(submission_id),
            "candidate_id": ObjectId(candidate_id),
            "s3_key": key,
            "content_type": content_type,
            "size": size,
            "sha256": sha256,
            "event_index": event_index,
            "expires_at": now + timedelta(seconds=TICKET_TTL_SECONDS),
        }
    )
    url = await s3_service.create_presigned_put(
        key, content_type, size, sha256, expires_in=TICKET_TTL_SECONDS
    )
    return {
        "ticket_id": ticket_id,
        "upload_url": url,
        "headers": {
            "Content-Type": content_type,
            "x-amz-checksum-sha256": sha256,
        },
        "expires_in": TICKET_TTL_SECONDS,
    }


def _check_declared(kind: str, size: int, content_type: str) -> None:
    allowed, max_bytes = _KINDS[kind]
    if size <= 0 or size > max_bytes:
        raise ValidationException(f"{kind} must be between 1 byte and {max_bytes // 1024} KB")
    if content_type not in allowed:
        raise ValidationException(f"{kind} has an unsupported file type")


async def request_screenshot_ticket(
    db: AsyncIOMotorDatabase,
    submission_id: str,
    candidate_id: str,
    size: int,
    content_type: str,
    sha256: str,
) -> dict:
    _check_declared("screenshot", size, content_type)
    _validate_sha256(sha256)
    if not ObjectId.is_valid(submission_id):
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)
    sub = await db.assessment_submissions.find_one(
        {
            "_id": ObjectId(submission_id),
            "candidate_id": ObjectId(candidate_id),
            "status": {"$in": _ACTIVE},
            f"screenshots.{candidate_service.MAX_SCREENSHOTS_PER_SESSION - 1}": {"$exists": False},
        },
        {"current_round": 1},
    )
    if not sub:
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)
    ext = ".png" if content_type == uploads.MIME_PNG else ".jpg"
    key = s3_service.make_screenshot_key(
        submission_id,
        sub.get("current_round", 1),
        f"{utcnow().isoformat()}-{uuid.uuid4().hex[:8]}",
        ext,
    )
    return await _issue(
        db,
        kind="screenshot",
        submission_id=submission_id,
        candidate_id=candidate_id,
        key=key,
        content_type=content_type,
        size=size,
        sha256=sha256,
    )


async def request_media_ticket(
    db: AsyncIOMotorDatabase,
    submission_id: str,
    event_index: int,
    candidate_id: str,
    kind: str,
    size: int,
    content_type: str,
    sha256: str,
) -> dict:
    if kind not in _EVENT_FIELDS:
        raise ValidationException("kind must be 'video_chunk' or 'audio_clip'")
    _check_declared(kind, size, content_type)
    _validate_sha256(sha256)
    sub = await _load_submission(
        db,
        submission_id,
        candidate_id,
        {"malpractice_events": 1, "current_round": 1},
    )
    events = sub.get("malpractice_events") or []
    if event_index < 0 or event_index >= len(events):
        raise AppException(f"Invalid event_index: {event_index}")
    event = events[event_index]
    if event.get(_EVENT_FIELDS[kind]):
        raise AppException("Evidence already attached to this event", 409)
    key = s3_service.make_evidence_key(
        submission_id,
        event.get("round", sub.get("current_round", 1)),
        event.get("type", "unknown"),
        kind,
        f"{utcnow().isoformat()}-{uuid.uuid4().hex[:8]}",
    )
    return await _issue(
        db,
        kind=kind,
        submission_id=submission_id,
        candidate_id=candidate_id,
        key=key,
        content_type=content_type,
        size=size,
        sha256=sha256,
        event_index=event_index,
    )


async def _consume_and_verify(
    db: AsyncIOMotorDatabase, ticket_id: str, submission_id: str, candidate_id: str, kind: str
) -> dict:
    """Atomically burn the ticket, then verify the stored object matches what was approved."""
    ticket = await db.upload_tickets.find_one_and_delete(
        {
            "_id": ticket_id,
            "kind": kind,
            "submission_id": ObjectId(submission_id),
            "candidate_id": ObjectId(candidate_id),
            "expires_at": {"$gt": utcnow()},
        }
    )
    if not ticket:
        raise NotFoundException("Upload ticket is invalid, expired or already used")
    meta = await s3_service.head(ticket["s3_key"])
    if meta is None:
        raise ValidationException("Upload not found in storage")
    if (
        meta.get("ContentLength") != ticket["size"]
        or meta.get("ChecksumSHA256") != ticket["sha256"]
    ):
        await s3_service.delete(ticket["s3_key"])
        raise ValidationException("Uploaded file does not match its declared size/checksum")
    allowed, _ = _KINDS[kind]
    if uploads.sniff_mime(await s3_service.get_head_bytes(ticket["s3_key"])) not in allowed:
        await s3_service.delete(ticket["s3_key"])
        raise ValidationException("Uploaded file has an unsupported file type")
    return dict(ticket)


async def confirm_screenshot(
    db: AsyncIOMotorDatabase, submission_id: str, candidate_id: str, ticket_id: str
) -> None:
    ticket = await _consume_and_verify(db, ticket_id, submission_id, candidate_id, "screenshot")
    sub = await _load_submission(db, submission_id, candidate_id, {"current_round": 1})
    result = await db.assessment_submissions.update_one(
        {"_id": sub["_id"], "status": {"$in": _ACTIVE}},
        {
            "$push": {
                "screenshots": {
                    "s3_key": ticket["s3_key"],
                    "round": sub.get("current_round", 1),
                    "taken_at": utcnow(),
                    "sha256": ticket["sha256"],
                }
            }
        },
    )
    if not result.modified_count:
        await s3_service.delete(ticket["s3_key"])
        return
    logger.info(f"Screenshot confirmed: submission_id={submission_id} s3_key={ticket['s3_key']}")


async def confirm_media(
    db: AsyncIOMotorDatabase, submission_id: str, candidate_id: str, ticket_id: str, kind: str
) -> None:
    ticket = await _consume_and_verify(db, ticket_id, submission_id, candidate_id, kind)
    sub = await _load_submission(db, submission_id, candidate_id, {"malpractice_events": 1})
    events = sub.get("malpractice_events") or []
    event = events[ticket["event_index"]]
    field = _EVENT_FIELDS[kind]
    identity = (
        {"timestamp": event["timestamp"]}
        if event.get("timestamp") is not None
        else {"type": event.get("type", "unknown"), "round": event.get("round")}
    )
    # Write-once: only an empty slot can be claimed, so evidence can never be swapped.
    result = await db.assessment_submissions.update_one(
        {"_id": sub["_id"], "malpractice_events": {"$elemMatch": {**identity, field: None}}},
        {
            "$set": {
                f"malpractice_events.$.{field}": ticket["s3_key"],
                f"malpractice_events.$.{field}_sha256": ticket["sha256"],
                "updated_at": utcnow(),
            }
        },
    )
    if not result.modified_count:
        await s3_service.delete(ticket["s3_key"])
        raise AppException("Evidence already attached to this event", 409)
