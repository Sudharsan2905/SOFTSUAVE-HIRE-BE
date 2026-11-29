"""New-assessment approval ("access requests").

A candidate who already has (or had) assessments cannot open a NEW one until an admin
approves it. The gate runs first on both candidate entry points (assessment details and
start), before any link-expiry or link-restriction check.

Collections
-----------
``assessment_access_requests``  one row per (candidate, assessment), unique:
    status ``pending`` -> ``approved``. ``expires_at`` is created+TTL while pending and is
    pushed to approved_at+TTL on approval; the reaper cron deletes every row past it, so an
    unused grant disappears after the same period. Rejection DELETES the row.
``assessment_access_cooldowns``  written on rejection; blocks a new request for the
    cooldown period (Mongo TTL index + a read-time check, so correctness never depends on
    the sweep).

Notifications about a request carry ``ref_type``/``ref_id`` so the first decision can expire
them for every other admin.
"""

from datetime import timedelta
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.common.constants.app_constants import AccessGateStatus, AccessRequestStatus
from app.common.constants.messages import ErrorMessages
from app.common.exceptions import NotFoundException
from app.common.utils import (
    build_pagination_meta,
    paginate_query,
    safe_regex,
    serialize_doc,
    utcnow,
)
from app.components.notifications import notification_service
from app.components.websocket.connection_manager import admin_manager
from app.core.config import settings
from app.core.logging import logger

# Notifications reuse the existing "assessment" type (the UI only knows the four built-in
# types); ref_type/ref_id is what ties them to a request so they can be expired together.
REF_TYPE = "access_request"
NOTIFICATION_TYPE = "assessment"


def _notification_link(workspace_id: Any) -> str:
    """Frontend route of the workspace's Access Requests page."""
    return f"/workspaces/{workspace_id}/access-requests"


PENDING = AccessRequestStatus.PENDING
APPROVED = AccessRequestStatus.APPROVED


def _ttl() -> timedelta:
    return timedelta(days=settings.ACCESS_REQUEST_TTL_DAYS)


def _public(doc: dict) -> dict:
    """The candidate-facing view of a request (no internal ids)."""
    return {
        "status": AccessGateStatus(doc["status"]).value,
        "requested_at": doc["created_at"].isoformat(),
        "expires_at": doc["expires_at"].isoformat(),
    }


# ---------------------------------------------------------------------------
# Candidate gate
# ---------------------------------------------------------------------------


async def evaluate_gate(
    db: AsyncIOMotorDatabase, assessment: dict, candidate_id: str
) -> dict | None:
    """Return None when the candidate may continue, otherwise the blocking state.

    The returned dict is ``{"status": "pending"|"cooldown", ...}`` and is what the candidate
    endpoints answer instead of the assessment details.
    """
    if not settings.ACCESS_APPROVAL_ENABLED:
        return None

    candidate_oid = ObjectId(candidate_id)
    assessment_oid = assessment["_id"]
    now = utcnow()

    # 1. Already has a submission for THIS assessment: resume path, unchanged.
    if await db.assessment_submissions.find_one(
        {"assessment_id": assessment_oid, "candidate_id": candidate_oid}, {"_id": 1}
    ):
        return None

    # 2. An unexpired admin approval for this assessment.
    if await db.assessment_access_requests.find_one(
        {
            "candidate_id": candidate_oid,
            "assessment_id": assessment_oid,
            "status": APPROVED,
            "expires_at": {"$gt": now},
        },
        {"_id": 1},
    ):
        return None

    # 3. Rejected recently: must wait out the cooldown.
    cooldown = await db.assessment_access_cooldowns.find_one(
        {"candidate_id": candidate_oid, "assessment_id": assessment_oid, "expires_at": {"$gt": now}}
    )
    if cooldown:
        return {
            "status": AccessGateStatus.COOLDOWN.value,
            "retry_at": cooldown["expires_at"].isoformat(),
        }

    # 4. Their very first assessment is free.
    prior = await db.assessment_submissions.count_documents(
        {
            "candidate_id": candidate_oid,
            "assessment_id": {"$ne": assessment_oid},
            "is_active": {"$ne": False},
        },
        limit=50,
    )
    if prior == 0:
        return None

    # 5. A new assessment for a candidate with history: capture (or reuse) the request.
    return _public(await _get_or_create_pending(db, assessment, candidate_oid, prior))


async def _get_or_create_pending(
    db: AsyncIOMotorDatabase, assessment: dict, candidate_oid: ObjectId, prior: int
) -> dict:
    now = utcnow()
    pair = {"candidate_id": candidate_oid, "assessment_id": assessment["_id"]}

    # Lazily drop a stale row so a lapsed request can be re-raised straight away.
    await db.assessment_access_requests.delete_one({**pair, "expires_at": {"$lte": now}})
    existing = await db.assessment_access_requests.find_one(pair)
    if existing:
        return dict(existing)

    candidate = await db.users.find_one(
        {"_id": candidate_oid}, {"first_name": 1, "last_name": 1, "email": 1}
    )
    name = " ".join(
        p for p in [(candidate or {}).get("first_name"), (candidate or {}).get("last_name")] if p
    )
    doc = {
        "_id": ObjectId(),
        **pair,
        "workspace_id": assessment.get("workspace_id"),
        "candidate_name": name or "Candidate",
        "candidate_email": (candidate or {}).get("email", ""),
        "assessment_name": assessment.get("name", ""),
        "prior_assessment_count": prior,
        "status": PENDING,
        "created_at": now,
        "expires_at": now + _ttl(),
        "decided_by": None,
        "decided_at": None,
    }
    try:
        await db.assessment_access_requests.insert_one(doc)
    except DuplicateKeyError:
        # A concurrent request for the same pair won the race: reuse it, notify only once.
        return dict(await db.assessment_access_requests.find_one(pair) or doc)

    logger.info(
        "Access request created: id={} candidate_id={} assessment_id={}",
        doc["_id"],
        candidate_oid,
        assessment["_id"],
    )
    await _notify_admins_new_request(db, doc)
    return doc


async def get_candidate_status(
    db: AsyncIOMotorDatabase, assessment: dict, candidate_id: str
) -> dict:
    """Read-only state for the candidate's waiting screen. Never creates a request."""
    if not settings.ACCESS_APPROVAL_ENABLED:
        return {"status": AccessGateStatus.NOT_REQUIRED.value}
    candidate_oid = ObjectId(candidate_id)
    pair = {"candidate_id": candidate_oid, "assessment_id": assessment["_id"]}
    now = utcnow()
    doc = await db.assessment_access_requests.find_one({**pair, "expires_at": {"$gt": now}})
    if doc:
        return _public(doc)
    cooldown = await db.assessment_access_cooldowns.find_one({**pair, "expires_at": {"$gt": now}})
    if cooldown:
        return {
            "status": AccessGateStatus.COOLDOWN.value,
            "retry_at": cooldown["expires_at"].isoformat(),
        }
    return {"status": AccessGateStatus.NONE.value}


# ---------------------------------------------------------------------------
# Notifications / real time
# ---------------------------------------------------------------------------


async def _admin_recipient_ids(db: AsyncIOMotorDatabase, workspace_id: Any) -> list[str]:
    """Workspace admins of the assessment's workspace plus every super admin."""
    query = {
        "is_active": {"$ne": False},
        "$or": [
            {"role": "super_admin"},
            {"role": "admin", "workspace_ids": str(workspace_id)},
        ],
    }
    return [str(u["_id"]) async for u in db.users.find(query, {"_id": 1})]


async def _notify_admins_new_request(db: AsyncIOMotorDatabase, req: dict) -> None:
    """Best effort: a failure here must never block the candidate's request."""
    try:
        recipients = await _admin_recipient_ids(db, req.get("workspace_id"))
        await notification_service.create_notifications(
            db,
            recipients,
            NOTIFICATION_TYPE,
            "New assessment access request",
            f"{req['candidate_name']} requested access to {req['assessment_name']}.",
            link=_notification_link(req.get("workspace_id")),
            ref_type=REF_TYPE,
            ref_id=str(req["_id"]),
        )
        await admin_manager.broadcast_event(
            {"type": "access_request_created", "request_id": str(req["_id"])},
            str(req.get("workspace_id")),
        )
    except Exception as exc:
        logger.warning("Access request notification failed: {}", exc)


async def _expire_for_everyone(db: AsyncIOMotorDatabase, req: dict, outcome: str) -> None:
    """The first decision wins: remove the request's notifications for every admin and tell
    open admin pages to drop it. Best effort (the decision itself already committed)."""
    try:
        await notification_service.delete_by_ref(db, REF_TYPE, [str(req["_id"])])
        await admin_manager.broadcast_event(
            {"type": "access_request_resolved", "request_id": str(req["_id"]), "outcome": outcome},
            str(req.get("workspace_id")),
        )
    except Exception as exc:
        logger.warning("Access request resolve cleanup failed: {}", exc)


# ---------------------------------------------------------------------------
# Admin / super admin operations
# ---------------------------------------------------------------------------


def _scope(workspace_id: str) -> dict:
    """Requests are managed per workspace. Access to ``workspace_id`` itself is enforced by the
    router's ``WorkspaceGuard`` (members and super admins only)."""
    return {"workspace_id": ObjectId(workspace_id)}


def _admin_view(doc: dict) -> dict:
    out = serialize_doc(doc)
    out["requested_at"] = out.pop("created_at", None)
    return out


async def list_requests(
    db: AsyncIOMotorDatabase,
    workspace_id: str,
    status: str = PENDING,
    assessment_id: str | None = None,
    candidate_id: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    query: dict[str, Any] = {**_scope(workspace_id), "expires_at": {"$gt": utcnow()}}
    if status in (PENDING, APPROVED):
        query["status"] = status
    for field, value in (("assessment_id", assessment_id), ("candidate_id", candidate_id)):
        if value:
            if not ObjectId.is_valid(value):
                return {
                    "requests": [],
                    "pagination": build_pagination_meta(0, page, page_size),
                }
            query[field] = ObjectId(value)
    if search:
        rx = {"$regex": safe_regex(search), "$options": "i"}
        query["$or"] = [{"candidate_name": rx}, {"candidate_email": rx}, {"assessment_name": rx}]

    skip, limit = paginate_query(page, page_size)
    total = await db.assessment_access_requests.count_documents(query)
    # Oldest first: those are the closest to expiring.
    docs = (
        await db.assessment_access_requests.find(query)
        .sort("created_at", 1 if status == PENDING else DESCENDING)
        .skip(skip)
        .limit(limit)
        .to_list(limit)
    )
    return {
        "requests": [_admin_view(d) for d in docs],
        "pagination": build_pagination_meta(total, page, page_size),
    }


async def count_pending(db: AsyncIOMotorDatabase, workspace_id: str) -> dict:
    count = await db.assessment_access_requests.count_documents(
        {**_scope(workspace_id), "status": PENDING, "expires_at": {"$gt": utcnow()}}
    )
    return {"count": count}


def _oid_or_404(request_id: str) -> ObjectId:
    if not ObjectId.is_valid(request_id):
        raise NotFoundException(ErrorMessages.ACCESS_REQUEST_NOT_FOUND)
    return ObjectId(request_id)


async def approve(
    db: AsyncIOMotorDatabase, admin_id: str, workspace_id: str, request_id: str
) -> dict:
    """Atomically approve a pending request. Only the first decision can succeed."""
    oid = _oid_or_404(request_id)
    now = utcnow()
    live = {"_id": oid, "status": PENDING, "expires_at": {"$gt": now}, **_scope(workspace_id)}

    req = await db.assessment_access_requests.find_one(live)
    if not req:
        raise NotFoundException(ErrorMessages.ACCESS_REQUEST_NOT_FOUND)
    if not await db.assessments.find_one(
        {"_id": req["assessment_id"], "is_active": True}, {"_id": 1}
    ):
        # The assessment was deleted meanwhile: nothing left to approve.
        await db.assessment_access_requests.delete_one({"_id": oid})
        await _expire_for_everyone(db, req, "assessment_removed")
        raise NotFoundException(ErrorMessages.ACCESS_REQUEST_NOT_FOUND)

    updated = await db.assessment_access_requests.find_one_and_update(
        live,
        {
            "$set": {
                "status": APPROVED,
                "decided_by": ObjectId(admin_id),
                "decided_at": now,
                # The grant lives for the same period, then the cron deletes it.
                "expires_at": now + _ttl(),
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:  # another admin decided between the read and the write
        raise NotFoundException(ErrorMessages.ACCESS_REQUEST_NOT_FOUND)

    logger.info("Access request approved: id={} by={}", oid, admin_id)
    await _expire_for_everyone(db, updated, APPROVED)
    return _admin_view(updated)


async def reject(
    db: AsyncIOMotorDatabase, admin_id: str, workspace_id: str, request_id: str
) -> dict:
    """Atomically reject (delete) a pending request and start the candidate's cooldown."""
    oid = _oid_or_404(request_id)
    now = utcnow()
    req = await db.assessment_access_requests.find_one_and_delete(
        {"_id": oid, "status": PENDING, "expires_at": {"$gt": now}, **_scope(workspace_id)}
    )
    if not req:
        raise NotFoundException(ErrorMessages.ACCESS_REQUEST_NOT_FOUND)

    await db.assessment_access_cooldowns.update_one(
        {"candidate_id": req["candidate_id"], "assessment_id": req["assessment_id"]},
        {
            "$set": {
                "created_at": now,
                "expires_at": now + timedelta(minutes=settings.ACCESS_REQUEST_COOLDOWN_MINUTES),
                "rejected_by": ObjectId(admin_id),
            }
        },
        upsert=True,
    )
    logger.info("Access request rejected: id={} by={}", oid, admin_id)
    await _expire_for_everyone(db, req, "rejected")
    return {"id": str(oid), "status": "rejected"}


# ---------------------------------------------------------------------------
# Reaper cron step
# ---------------------------------------------------------------------------


async def purge_expired(db: AsyncIOMotorDatabase) -> int:
    """Delete every request past ``expires_at``: pending ones after 15 days, approved grants
    15 days after approval. Also clears their notifications and lapsed cooldowns.
    Returns how many requests were removed."""
    now = utcnow()
    batch = max(1, settings.REAPER_BATCH_SIZE)
    removed = 0
    while True:
        ids = [
            d["_id"]
            async for d in db.assessment_access_requests.find(
                {"expires_at": {"$lte": now}}, {"_id": 1}
            ).limit(batch)
        ]
        if not ids:
            break
        res = await db.assessment_access_requests.delete_many(
            {"_id": {"$in": ids}, "expires_at": {"$lte": now}}
        )
        await notification_service.delete_by_ref(db, REF_TYPE, [str(i) for i in ids])
        removed += res.deleted_count
        if len(ids) < batch:
            break
    await db.assessment_access_cooldowns.delete_many({"expires_at": {"$lte": now}})
    return removed
