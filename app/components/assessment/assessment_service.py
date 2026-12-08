import asyncio
import uuid
from datetime import UTC, timedelta
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.common.constants.app_constants import (
    DEFAULT_PASS_PERCENTAGE,
    QuestionType,
    SubmissionStatus,
)
from app.common.constants.messages import ErrorMessages
from app.common.exceptions import ConflictException, ForbiddenException, NotFoundException
from app.common.services import email_service, email_templates
from app.common.utils import (
    build_pagination_meta,
    decode_sharelink,
    encode_permanent_sharelink,
    list_paginated,
    paginate_query,
    safe_regex,
    serialize_doc,
    serialize_docs,
    utcnow,
)
from app.common.validators import is_valid_question_image_key
from app.components.assessment.result import (
    effective_pass_percentage,
    evaluate_result,
    result_query,
)
from app.components.candidate import timing
from app.components.storage import s3_service
from app.core.config import settings
from app.core.logging import logger

_MATCH = "$match"
_LOOKUP = "$lookup"
_UNWIND = "$unwind"
_REGEX = "$regex"
_OPTIONS = "$options"
_CANDIDATE_FIRST_NAME = "candidate.first_name"
_CANDIDATE_EMAIL = "candidate.email"
_CANDIDATE_SORT_MAP = {
    "first_name": _CANDIDATE_FIRST_NAME,
    "email": _CANDIDATE_EMAIL,
}


def _build_rounds(rounds_data: list) -> list:
    result = []
    for r in rounds_data:
        if hasattr(r, "model_dump"):
            r = r.model_dump()
        result.append(
            {
                "round_number": r["round_number"],
                "question_count": r["question_count"],
                "max_duration_minutes": r["max_duration_minutes"],
                "question_ids": [ObjectId(qid) for qid in r.get("question_ids", [])],
            }
        )
    return result


DEFAULT_BATCH_NAME = "Batch-1"


def _new_batch(name: str) -> dict:
    return {"bName": name, "bId": uuid.uuid4().hex}


async def ensure_default_batch(db: AsyncIOMotorDatabase, assessment: dict) -> dict:
    """Lazily give a pre-batch assessment its default Batch-1 and assign existing submissions.

    No-op when the assessment already has batches. Mutates and returns ``assessment``.
    """
    if assessment.get("batch"):
        return assessment
    default = _new_batch(DEFAULT_BATCH_NAME)
    # Only set when still empty, so concurrent callers cannot create two defaults.
    claimed = await db.assessments.update_one(
        {"_id": assessment["_id"], "$or": [{"batch": {"$exists": False}}, {"batch": []}]},
        {"$set": {"batch": [default]}},
    )
    if claimed.modified_count:
        assessment["batch"] = [default]
    else:
        fresh = await db.assessments.find_one({"_id": assessment["_id"]}, {"batch": 1})
        assessment["batch"] = (fresh or {}).get("batch") or [default]
    await db.assessment_submissions.update_many(
        {"assessment_id": assessment["_id"], "batch": {"$exists": False}},
        {"$set": {"batch": assessment["batch"][0]["bId"]}},
    )
    return assessment


async def create_batch(
    db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str, name: str
) -> dict:
    """Append a new batch to an assessment; later participants join the newest batch.

    Raises:
        NotFoundException: If the assessment does not exist in the workspace.
        ConflictException: If a batch with the same name (case-insensitive) already exists.
    """
    assessment = await db.assessments.find_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id), "is_active": True}
    )
    if not assessment:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)
    await ensure_default_batch(db, assessment)

    name = name.strip()
    if any(b["bName"].casefold() == name.casefold() for b in assessment["batch"]):
        raise ConflictException(ErrorMessages.BATCH_NAME_EXISTS)

    batch = _new_batch(name)
    await db.assessments.update_one(
        {"_id": assessment["_id"]},
        {"$push": {"batch": batch}, "$set": {"updated_at": utcnow()}},
    )
    logger.info(f"Batch created: '{name}' assessment_id={assessment_id}")
    return batch


async def create_assessment(
    db: AsyncIOMotorDatabase, workspace_id: str, data: dict, user_id: str
) -> dict:
    """Create a new assessment with rounds and a unique tamper-proof share link."""
    monitoring: Any = data.get("monitoring_config")
    if monitoring is not None and hasattr(monitoring, "model_dump"):
        monitoring = monitoring.model_dump()

    now = utcnow()
    doc = {
        "workspace_id": ObjectId(workspace_id),
        "name": data["name"],
        "description": data.get("description", ""),
        "rounds": _build_rounds(data.get("rounds", [])),
        "accessibility": data["accessibility"],
        "monitoring_config": monitoring,
        "expected_candidates": data.get("expected_candidates"),
        "pass_percentage": data.get("pass_percentage") or DEFAULT_PASS_PERCENTAGE,
        "batch": [_new_batch(DEFAULT_BATCH_NAME)],
        "created_by": ObjectId(user_id),
        "is_active": True,
        "created_at": now,
        "updated_at": now,
    }
    result = await db.assessments.insert_one(doc)
    assessment_id = str(result.inserted_id)
    share_link = encode_permanent_sharelink(assessment_id)
    await db.assessments.update_one(
        {"_id": result.inserted_id}, {"$set": {"share_link": share_link}}
    )
    doc["share_link"] = share_link
    doc["_id"] = result.inserted_id
    logger.info(f"Assessment created: '{data['name']}' in workspace_id={workspace_id}")
    return serialize_doc(doc)


async def get_assessment_stats(db: AsyncIOMotorDatabase, workspace_id: str) -> dict:
    """Return dashboard summary stats for assessments in a workspace."""
    workspace_oid = ObjectId(workspace_id)
    base_match = {"workspace_id": workspace_oid, "is_active": True}
    cutoff = utcnow() - timedelta(days=30)

    async def _counts() -> dict[str, int]:
        out: dict[str, int] = {}
        async for doc in db.assessments.aggregate(
            [{"$match": base_match}, {"$group": {"_id": "$accessibility", "count": {"$sum": 1}}}]
        ):
            out[doc["_id"]] = doc["count"]
        return out

    async def _submission_figures() -> tuple[int, int, int]:
        """(submissions_30d, active_now, avg_completion) for the workspace's assessments."""
        assessment_ids = await db.assessments.distinct("_id", base_match)
        in_ws = {"$in": assessment_ids}

        async def _avg() -> int:
            async for doc in db.assessment_submissions.aggregate(
                [
                    {"$match": {"assessment_id": in_ws, "status": "completed"}},
                    {"$group": {"_id": None, "avg_pct": {"$avg": "$percentage"}}},
                ]
            ):
                return round(doc.get("avg_pct") or 0)
            return 0

        # Independent queries — run together instead of one round trip after another.
        recent, active_ids, avg = await asyncio.gather(
            db.assessment_submissions.count_documents(
                {"assessment_id": in_ws, "created_at": {"$gte": cutoff}}
            ),
            # Candidates actively taking a test right now: IN_PROGRESS only (same definition as
            # the live-monitoring list); ON_HOLD, PENDING and finished states are excluded.
            db.assessment_submissions.distinct(
                "candidate_id",
                {"assessment_id": in_ws, "status": SubmissionStatus.IN_PROGRESS},
            ),
            _avg(),
        )
        return recent, len(active_ids), avg

    counts, (submissions_30d, active_now, avg_completion) = await asyncio.gather(
        _counts(), _submission_figures()
    )
    total = sum(counts.values())

    return {
        "total": total,
        "monitoring": counts.get("monitoring", 0),
        "standard": counts.get("normal", 0),
        "active_now": active_now,
        "submissions_30d": submissions_30d,
        "avg_completion": avg_completion,
    }


async def get_submission_stats(db: AsyncIOMotorDatabase, assessment_id: str) -> dict:
    """Return aggregated submission counts and average percentage for one assessment."""
    assessment_oid = ObjectId(assessment_id)

    result: dict[str, Any] = {
        "total": 0,
        "completed": 0,
        "on_hold": 0,
        "malpractice": 0,
        "avg_percentage": 0.0,
    }

    async for doc in db.assessment_submissions.aggregate(
        [
            {"$match": {"assessment_id": assessment_oid, "is_active": {"$ne": False}}},
            {
                "$group": {
                    "_id": None,
                    "total": {"$sum": 1},
                    "completed": {"$sum": {"$cond": [{"$eq": ["$status", "completed"]}, 1, 0]}},
                    "on_hold": {"$sum": {"$cond": [{"$eq": ["$status", "on_hold"]}, 1, 0]}},
                    "malpractice": {"$sum": {"$cond": [{"$eq": ["$status", "malpractice"]}, 1, 0]}},
                    "avg_percentage": {"$avg": "$percentage"},
                }
            },
        ]
    ):
        result = {
            "total": doc["total"],
            "completed": doc["completed"],
            "on_hold": doc["on_hold"],
            "malpractice": doc["malpractice"],
            "avg_percentage": round(doc.get("avg_percentage") or 0.0, 1),
        }

    # Pass / fail counts are derived from the assessment's current pass mark.
    pass_percentage = effective_pass_percentage(
        await db.assessments.find_one({"_id": assessment_oid}, {"pass_percentage": 1})
    )
    base = {"assessment_id": assessment_oid, "is_active": {"$ne": False}}
    result["pass_percentage"] = pass_percentage
    result["passed"], result["failed"] = await asyncio.gather(
        db.assessment_submissions.count_documents(
            {**base, **result_query(pass_percentage, passed=True)}
        ),
        db.assessment_submissions.count_documents(
            {**base, **result_query(pass_percentage, passed=False)}
        ),
    )

    return result


async def get_assessments(
    db: AsyncIOMotorDatabase,
    workspace_id: str,
    search: str | None,
    sort_by: str,
    sort_order: str,
    page: int,
    page_size: int,
    accessibility: str | None = None,
    interviewer_id: str | None = None,
) -> dict:
    """Return a paginated list of assessments in a workspace, with submission counts.

    With ``interviewer_id`` only the assessments assigned to that interviewer are returned.
    """
    skip, limit = paginate_query(page, page_size)
    query: dict = {"workspace_id": ObjectId(workspace_id), "is_active": True}
    if interviewer_id:
        query["assigned_interviewer_ids"] = interviewer_id
    if search:
        query["name"] = {_REGEX: safe_regex(search), _OPTIONS: "i"}
    if accessibility:
        query["accessibility"] = accessibility

    sort_dir = 1 if sort_order == "asc" else -1
    total, docs = await list_paginated(
        db.assessments,
        query,
        sort_by,
        sort_dir,
        skip,
        limit,
        ["name", "created_at", "updated_at"],
    )

    # One grouped query for the whole page instead of one count per assessment.
    counts: dict[Any, int] = {}
    if docs:
        async for row in db.assessment_submissions.aggregate(
            [
                {"$match": {"assessment_id": {"$in": [d["_id"] for d in docs]}}},
                {"$group": {"_id": "$assessment_id", "n": {"$sum": 1}}},
            ]
        ):
            counts[row["_id"]] = row["n"]
    for doc in docs:
        doc["submission_count"] = counts.get(doc["_id"], 0)
        doc["pass_percentage"] = effective_pass_percentage(doc)

    return {
        "assessments": serialize_docs(docs),
        "pagination": build_pagination_meta(total, page, page_size),
    }


async def get_assessment(db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str) -> dict:
    """Fetch a single assessment by workspace and assessment ID.

    Raises:
        NotFoundException: If the assessment does not exist in the workspace.
    """
    doc = await db.assessments.find_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id), "is_active": True}
    )
    if not doc:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)
    await ensure_default_batch(db, doc)
    doc["pass_percentage"] = effective_pass_percentage(doc)
    return serialize_doc(doc)


async def update_assessment(
    db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str, data: dict
) -> dict:
    """Update an assessment's name, description, rounds, accessibility, or monitoring config.

    Raises:
        NotFoundException: If the assessment does not exist in the workspace.
    """
    if not await db.assessments.find_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id), "is_active": True}
    ):
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)

    update: dict = {"updated_at": utcnow()}
    if data.get("name"):
        update["name"] = data["name"]
    if data.get("description") is not None:
        update["description"] = data["description"]
    if data.get("rounds"):
        update["rounds"] = _build_rounds(data["rounds"])
    if data.get("accessibility"):
        update["accessibility"] = data["accessibility"]
    if data.get("monitoring_config"):
        mc = data["monitoring_config"]
        update["monitoring_config"] = mc.model_dump() if hasattr(mc, "model_dump") else mc
    if data.get("expected_candidates") is not None:
        update["expected_candidates"] = data["expected_candidates"]
    if data.get("pass_percentage") is not None:
        update["pass_percentage"] = data["pass_percentage"]

    await db.assessments.update_one({"_id": ObjectId(assessment_id)}, {"$set": update})
    updated = await db.assessments.find_one({"_id": ObjectId(assessment_id), "is_active": True})
    if updated:
        updated["pass_percentage"] = effective_pass_percentage(updated)
    return serialize_doc(updated)


async def delete_assessment(
    db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str
) -> None:
    """Soft-delete an assessment by setting is_active=False.

    Raises:
        NotFoundException: If the assessment does not exist or is already deleted.
    """
    result = await db.assessments.update_one(
        {
            "_id": ObjectId(assessment_id),
            "workspace_id": ObjectId(workspace_id),
            "is_active": True,
        },
        {"$set": {"is_active": False, "updated_at": utcnow()}},
    )
    if result.matched_count == 0:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)
    logger.info(f"Assessment soft-deleted: assessment_id={assessment_id}")


async def validate_sharelink(db: AsyncIOMotorDatabase, encoded_link: str) -> dict:
    """Validate a share link.

    Returns dict with: is_expirable, is_expired, can_allow,
    start_time, end_time, message.

    Handles three link formats:
    * New unified links (payload has ``"n"`` key) — always resolved via
      assessment_shares; time bounds read from the stored document.
    """
    from app.common.exceptions import ValidationException

    try:
        decoded = decode_sharelink(encoded_link)
    except ValidationException:
        return {
            "can_allow": False,
            "is_expired": False,
            "is_expirable": False,
            "start_time": None,
            "end_time": None,
            "message": ErrorMessages.SHARE_LINK_NOT_VALID,
        }

    assessment_id = decoded["a"]
    try:
        doc = await db.assessments.find_one(
            {"_id": ObjectId(assessment_id), "is_active": True}, {"_id": 1}
        )
    except Exception:
        doc = None

    if not doc:
        return {
            "can_allow": False,
            "is_expired": True,
            "is_expirable": False,
            "start_time": None,
            "end_time": None,
            "message": ErrorMessages.SHARE_LINK_NOT_VALID,
        }

    # New unified share link (nonce present) — always resolved via assessment_shares.
    if "n" in decoded:
        share_doc = await db.assessment_shares.find_one(
            {"share_link": encoded_link, "is_active": True},
            {"_id": 1, "start_time": 1, "end_time": 1},
        )
        if not share_doc:
            return {
                "can_allow": False,
                "is_expired": True,
                "is_expirable": False,
                "start_time": None,
                "end_time": None,
                "message": ErrorMessages.SHARE_LINK_REVOKED_CONTACT,
            }

        start = share_doc.get("start_time")
        end = share_doc.get("end_time")

        if start and end:
            from datetime import datetime as _dt

            now = utcnow().replace(tzinfo=UTC)
            start_dt = _dt.fromisoformat(start).replace(tzinfo=UTC)
            end_dt = _dt.fromisoformat(end).replace(tzinfo=UTC)

            if now < start_dt:
                return {
                    "can_allow": False,
                    "is_expired": False,
                    "is_expirable": True,
                    "start_time": start,
                    "end_time": end,
                    "message": ErrorMessages.SHARE_LINK_NOT_ACTIVE,
                }
            if now > end_dt:
                return {
                    "can_allow": False,
                    "is_expired": True,
                    "is_expirable": True,
                    "start_time": start,
                    "end_time": end,
                    "message": ErrorMessages.SHARE_LINK_SESSION_UNAVAILABLE,
                }
            return {
                "can_allow": True,
                "is_expired": False,
                "is_expirable": True,
                "start_time": start,
                "end_time": end,
                "message": ErrorMessages.ALLOW_TO_INTERVIEW,
            }

        return {
            "can_allow": True,
            "is_expired": False,
            "is_expirable": False,
            "start_time": None,
            "end_time": None,
            "message": ErrorMessages.ALLOW_TO_INTERVIEW,
        }

    return {
        "can_allow": True,
        "is_expired": False,
        "is_expirable": False,
        "start_time": None,
        "end_time": None,
        "message": ErrorMessages.ALLOW_TO_INTERVIEW,
    }


async def _backfill_batches(db: AsyncIOMotorDatabase, assessment_id: str) -> None:
    assessment = await db.assessments.find_one({"_id": ObjectId(assessment_id)})
    if assessment:
        await ensure_default_batch(db, assessment)


async def get_submissions(
    db: AsyncIOMotorDatabase,
    assessment_id: str,
    search: str | None,
    sort_by: str,
    sort_order: str,
    page: int,
    page_size: int,
    status: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    result: str | None = None,
    batch: str | None = None,
) -> dict:
    """Return paginated submissions for an assessment, joined with candidate user data.

    ``result`` ("passed" / "failed") keeps only completed, fully scored submissions on that side of
    the assessment's pass mark; it combines with the other filters.

    Uses an aggregation pipeline so candidate name/email can be searched.
    Question bodies are excluded from the response for performance.
    """
    skip, limit = paginate_query(page, page_size)
    sort_dir = 1 if sort_order == "asc" else -1
    sort_field = _CANDIDATE_SORT_MAP.get(sort_by, "started_at")

    pass_percentage = effective_pass_percentage(
        await db.assessments.find_one({"_id": ObjectId(assessment_id)}, {"pass_percentage": 1})
    )
    match_query: dict = {"assessment_id": ObjectId(assessment_id), "is_active": {"$ne": False}}
    if status:
        match_query["status"] = status
    if batch:
        # Backfill legacy submissions so they show up under Batch-1.
        await _backfill_batches(db, assessment_id)
        match_query["batch"] = batch
    if result:
        match_query = {
            "$and": [match_query, result_query(pass_percentage, passed=result == "passed")]
        }

    pipeline: list[Any] = [
        {_MATCH: match_query},
        {
            _LOOKUP: {
                "from": "users",
                "localField": "candidate_id",
                "foreignField": "_id",
                "as": "candidate",
            }
        },
        {_UNWIND: {"path": "$candidate", "preserveNullAndEmptyArrays": True}},
        {
            "$project": {
                "candidate.password_hash": 0,
                "rounds_data.questions": 0,
                "rounds_data.answers": 0,
                "rounds_data.question_results": 0,
            }
        },
    ]
    if search:
        escaped = safe_regex(search)
        pipeline.append(
            {
                _MATCH: {
                    "$or": [
                        {_CANDIDATE_FIRST_NAME: {_REGEX: escaped, _OPTIONS: "i"}},
                        {"candidate.last_name": {_REGEX: escaped, _OPTIONS: "i"}},
                        {_CANDIDATE_EMAIL: {_REGEX: escaped, _OPTIONS: "i"}},
                    ]
                }
            }
        )

    from datetime import datetime as _dt

    date_match: dict = {}
    if from_date:
        try:
            date_match["$gte"] = _dt.fromisoformat(from_date)
        except ValueError:
            pass
    if to_date:
        try:
            end_dt = _dt.fromisoformat(to_date).replace(hour=23, minute=59, second=59)
            date_match["$lte"] = end_dt
        except ValueError:
            pass
    if date_match:
        pipeline.append({"$match": {"started_at": date_match}})

    count_res = await db.assessment_submissions.aggregate(pipeline + [{"$count": "total"}]).to_list(
        1
    )
    total = count_res[0]["total"] if count_res else 0

    pipeline += [{"$sort": {sort_field: sort_dir}}, {"$skip": skip}, {"$limit": limit}]
    docs = await db.assessment_submissions.aggregate(pipeline).to_list(limit)

    for d in docs:
        d["result"] = evaluate_result(d, pass_percentage)
        d["violation_summary"] = summarize_violations(d.get("malpractice_events") or [])

    return {
        "pass_percentage": pass_percentage,
        "submissions": serialize_docs(docs),
        "pagination": build_pagination_meta(total, page, page_size),
    }


_VIDEO_VIOLATIONS = {"multiple_faces", "face_absence", "eye_direction"}
_NOISE_VIOLATIONS = {"background_noise", "audio_violation", "speaking"}


def summarize_violations(events: list) -> dict:
    """Admin-facing violation tally: every recorded event, split into counted and evidence-only."""
    video = sum(1 for e in events if e.get("type") in _VIDEO_VIOLATIONS)
    noise = sum(1 for e in events if e.get("type") in _NOISE_VIOLATIONS)
    total = len(events)
    return {"total": total, "counted": total - video - noise, "video": video, "noise": noise}


def _enrich_question_from_map(q: dict, answers: dict, original_map: dict) -> None:
    """Augment a question dict in-place using a pre-fetched map of original question documents."""
    qid = q["id"]
    raw_answer = answers.get(qid, [])
    candidate_answer = [raw_answer] if isinstance(raw_answer, str) else raw_answer

    original = original_map.get(qid)
    mcq_types = (QuestionType.MCQ_SINGLE, QuestionType.MCQ_MULTI)
    if original and original.get("question_type") in mcq_types:
        correct_ids = [str(o["id"]) for o in original.get("options", []) if o.get("is_correct")]
        q["correct_option_ids"] = correct_ids
        q["is_correct"] = bool(candidate_answer) and set(candidate_answer) == set(correct_ids)
    else:
        q["correct_option_ids"] = []
        q["is_correct"] = None

    if original and not q.get("options"):
        q["options"] = [
            {
                "id": str(o.get("id", "")),
                "text": o.get("text", ""),
                "is_correct": o.get("is_correct", False),
                "image_key": o.get("image_key"),
            }
            for o in original.get("options", [])
        ]
    if original and not q.get("question_text"):
        q["question_text"] = original.get("question_text", "")
        q["image_key"] = original.get("image_key")
    if original and not q.get("question_type"):
        q["question_type"] = original.get("question_type", "")

    q["candidate_answer"] = candidate_answer


async def _resolve_image_url(image_key: str | None) -> str | None:
    """Return a presigned URL for an S3 image key, or None if absent/on error."""
    if not image_key or not is_valid_question_image_key(image_key):
        return None
    try:
        return await s3_service.get_presigned_url(image_key)
    except Exception:
        return None


async def _resolve_question_images(q: dict) -> None:
    """Replace image_key with a presigned image_url in-place for a question and its options."""
    q["image_url"] = await _resolve_image_url(q.pop("image_key", None))
    for opt in q.get("options", []):
        opt["image_url"] = await _resolve_image_url(opt.pop("image_key", None))


async def get_submission_detail(db: AsyncIOMotorDatabase, submission_id: str) -> dict:
    """Fetch a single submission enriched with correct-answer data for admin review.

    Each question in rounds_data is augmented with:
    - candidate_answer: list of option IDs (MCQ) or essay text string the candidate submitted
    - correct_option_ids: list of option IDs marked correct in the question bank (MCQ only)
    - is_correct: True/False for MCQ questions, None for essay

    Uses a single batched DB fetch for all question originals (3 total DB calls regardless
    of question count).

    Raises:
        NotFoundException: If the submission does not exist.
    """
    sub = await db.assessment_submissions.find_one({"_id": ObjectId(submission_id)})
    if not sub:
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)

    candidate = await db.users.find_one({"_id": sub["candidate_id"]}, {"password_hash": 0})
    result = serialize_doc(sub)
    result["candidate"] = serialize_doc(candidate)

    pass_percentage = effective_pass_percentage(
        await db.assessments.find_one({"_id": sub.get("assessment_id")}, {"pass_percentage": 1})
    )
    result["pass_percentage"] = pass_percentage
    result["result"] = evaluate_result(sub, pass_percentage)

    all_qids = [
        ObjectId(q["id"])
        for rd in result.get("rounds_data", [])
        for q in rd.get("questions", [])
        if q.get("id")
    ]
    if all_qids:
        originals = await db.questions.find({"_id": {"$in": all_qids}}).to_list(len(all_qids))
        original_map = {str(o["_id"]): o for o in originals}
    else:
        original_map = {}

    for rd in result.get("rounds_data", []):
        answers = rd.get("answers", {})
        for q in rd.get("questions", []):
            _enrich_question_from_map(q, answers, original_map)
            await _resolve_question_images(q)

    return result


async def grant_reaccess(
    db: AsyncIOMotorDatabase,
    submission_id: str,
    admin_id: str = "",
    reason: str = "",
    reason_category: str = "other",
) -> None:
    """Archive current attempt and reset submission to PENDING with reshuffled questions.

    Raises:
        NotFoundException: If the submission does not exist.
        ForbiddenException: If MAX_REACCESS_COUNT has been reached.
    """
    from app.components.version_history import version_service

    await version_service.grant_reaccess_with_archive(
        db, submission_id, admin_id, reason, reason_category
    )
    logger.info(f"Re-access granted with archive: submission_id={submission_id}")


async def admin_resume_interview(
    db: AsyncIOMotorDatabase,
    submission_id: str,
    admin_id: str,
) -> None:
    """Resume an ON_HOLD session and push a WebSocket event to the candidate if online.

    Transitions:  ON_HOLD → IN_PROGRESS

    Raises:
        NotFoundException: If the submission is not found.
        ForbiddenException: If the submission is not currently ON_HOLD.
    """
    sub = await db.assessment_submissions.find_one({"_id": ObjectId(submission_id)})
    if not sub:
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)
    if sub.get("status") != SubmissionStatus.ON_HOLD:
        raise ForbiddenException(
            f"Cannot resume a submission with status '{sub.get('status')}'. "
            "Only ON_HOLD submissions can be resumed."
        )

    now = utcnow()
    set_fields: dict = {
        "status": SubmissionStatus.IN_PROGRESS,
        "resumed_at": now,
        "updated_at": now,
    }
    # The round clock is frozen while ON_HOLD: push the deadline out by the paused time.
    paused_at = timing.aware(sub.get("paused_at"))
    deadline = timing.effective_deadline(sub)
    if paused_at is not None and deadline is not None:
        set_fields["current_deadline_at"] = deadline + (now - paused_at)
    await db.assessment_submissions.update_one(
        {"_id": sub["_id"], "status": SubmissionStatus.ON_HOLD},
        {"$set": set_fields, "$unset": {"paused_at": ""}},
    )
    from app.components.candidate import candidate_service

    candidate_service.invalidate_answer_ctx(submission_id)
    logger.info("Interview resumed: submission_id=%s admin_id=%s", submission_id, admin_id)

    try:
        from app.components.websocket.connection_manager import manager

        await manager.send_json(
            submission_id,
            {
                "type": "resume_approved",
                "remaining_seconds": timing.remaining_seconds(
                    {**sub, **set_fields, "paused_at": None}
                ),
                "current_question_idx": sub.get("current_question_idx", 0),
            },
        )
    except Exception as exc:
        logger.warning("Could not push resume_approved WS event: %s", exc)


async def export_submissions(
    db: AsyncIOMotorDatabase,
    assessment_id: str,
    status: str | None = None,
    search: str | None = None,
    sort_by: str = "started_at",
    sort_order: str = "desc",
    from_date: str | None = None,
    to_date: str | None = None,
    result: str | None = None,
    batch: str | None = None,
) -> list:
    """Return filtered submissions for an assessment in a flat format suitable for Excel export.

    Filters: status, search (name/email), from_date, to_date, result (passed/failed).
    Sorted by sort_by/sort_order.
    """
    from datetime import datetime as _dt

    sort_field = _CANDIDATE_SORT_MAP.get(sort_by, "started_at")
    sort_dir = 1 if sort_order == "asc" else -1

    match_query: dict = {"assessment_id": ObjectId(assessment_id), "is_active": {"$ne": False}}
    if status:
        match_query["status"] = status
    if batch:
        await _backfill_batches(db, assessment_id)
        match_query["batch"] = batch

    date_match: dict = {}
    if from_date:
        try:
            date_match["$gte"] = _dt.fromisoformat(from_date)
        except ValueError:
            pass
    if to_date:
        try:
            end_dt = _dt.fromisoformat(to_date).replace(hour=23, minute=59, second=59)
            date_match["$lte"] = end_dt
        except ValueError:
            pass
    if date_match:
        match_query["started_at"] = date_match

    pass_percentage = effective_pass_percentage(
        await db.assessments.find_one({"_id": ObjectId(assessment_id)}, {"pass_percentage": 1})
    )
    if result:
        match_query = {
            "$and": [match_query, result_query(pass_percentage, passed=result == "passed")]
        }

    pipeline: list[Any] = [
        {_MATCH: match_query},
        {
            _LOOKUP: {
                "from": "users",
                "localField": "candidate_id",
                "foreignField": "_id",
                "as": "candidate",
            }
        },
        {_UNWIND: "$candidate"},
    ]

    if search:
        escaped = safe_regex(search)
        pipeline.append(
            {
                _MATCH: {
                    "$or": [
                        {_CANDIDATE_FIRST_NAME: {_REGEX: escaped, _OPTIONS: "i"}},
                        {"candidate.last_name": {_REGEX: escaped, _OPTIONS: "i"}},
                        {_CANDIDATE_EMAIL: {_REGEX: escaped, _OPTIONS: "i"}},
                    ]
                }
            }
        )

    pipeline.append(
        {
            "$project": {
                "name": {
                    "$concat": [
                        "$candidate.first_name",
                        " ",
                        {"$ifNull": ["$candidate.last_name", ""]},
                    ]
                },
                "email": "$candidate.email",
                "phone": "$candidate.phone",
                "percentage": 1,
                "status": 1,
                "scoring_status": 1,
                "scoring_completed_at": 1,
                # only each round's score is needed, to tell whether every round is scored
                "rounds_data": {
                    "$map": {"input": "$rounds_data", "as": "rd", "in": {"score": "$$rd.score"}}
                },
                "started_at": 1,
                "completed_at": 1,
                "rounds": {
                    "$map": {
                        "input": "$rounds_data",
                        "as": "rd",
                        "in": {
                            "round_number": "$$rd.round_number",
                            "percentage": {"$ifNull": ["$$rd.percentage", 0]},
                        },
                    }
                },
            }
        }
    )
    pipeline.append({"$sort": {sort_field: sort_dir}})

    docs = await db.assessment_submissions.aggregate(pipeline).to_list(10000)

    for d in docs:
        d["result"] = evaluate_result(d, pass_percentage)
        for internal in ("scoring_status", "scoring_completed_at", "rounds_data"):
            d.pop(internal, None)
    return serialize_docs(docs)


async def delete_submission(
    db: AsyncIOMotorDatabase,
    assessment_id: str,
    submission_id: str,
) -> None:
    """Soft-delete a submission by setting is_active=False.

    Raises:
        NotFoundException: If the submission does not exist or belongs to a different assessment.
    """
    result = await db.assessment_submissions.update_one(
        {
            "_id": ObjectId(submission_id),
            "assessment_id": ObjectId(assessment_id),
            "is_active": {"$ne": False},
        },
        {"$set": {"is_active": False, "updated_at": utcnow()}},
    )
    if result.matched_count == 0:
        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)


async def update_permanent_link_restriction(
    db: AsyncIOMotorDatabase,
    workspace_id: str,
    assessment_id: str,
    data: dict,
) -> None:
    """Store candidate access restriction settings on the assessment document.

    These fields are checked by ``start_assessment`` when the link is a permanent
    (non-custom) share link that has no matching ``assessment_shares`` document.

    Raises:
        NotFoundException: If the assessment does not exist in this workspace.
    """
    result = await db.assessments.update_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id), "is_active": True},
        {
            "$set": {
                "restrict_candidate_access": data.get("restrict_candidate_access", False),
                "restriction_mode": data.get("restriction_mode"),
                "restricted_emails": data.get("restricted_emails", []),
                "updated_at": utcnow(),
            }
        },
    )
    if result.matched_count == 0:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)


async def list_assignable_interviewers(
    db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str
) -> list[dict]:
    """Active interviewers who are members of the workspace, with their assignment state."""
    assessment = await db.assessments.find_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id)},
        {"assigned_interviewer_ids": 1},
    )
    if not assessment:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)
    assigned = set(assessment.get("assigned_interviewer_ids") or [])
    users = await db.users.find(
        {"role": "interviewer", "is_active": {"$ne": False}, "workspace_ids": workspace_id},
        {"first_name": 1, "last_name": 1, "email": 1},
    ).to_list(500)
    return [
        {
            "id": str(u["_id"]),
            "first_name": u.get("first_name", ""),
            "last_name": u.get("last_name", ""),
            "email": u.get("email", ""),
            "role": "interviewer",
            "assigned": str(u["_id"]) in assigned,
        }
        for u in users
    ]


async def assign_interviewers(
    db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str, interviewer_ids: list[str]
) -> dict:
    """Replace the assessment's interviewers; only active interviewers of the workspace count."""
    try:
        oids = [ObjectId(i) for i in dict.fromkeys(interviewer_ids)]
    except Exception as exc:
        raise NotFoundException("Interviewer not found") from exc
    valid = await db.users.find(
        {
            "_id": {"$in": oids},
            "role": "interviewer",
            "is_active": {"$ne": False},
            "workspace_ids": workspace_id,
        },
        {"_id": 1},
    ).to_list(500)
    if len(valid) != len(oids):
        raise NotFoundException("Interviewer not found in this workspace")
    ids = [str(u["_id"]) for u in valid]
    result = await db.assessments.update_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id)},
        {"$set": {"assigned_interviewer_ids": ids, "updated_at": utcnow()}},
    )
    if not result.matched_count:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)
    return {"assigned_interviewer_ids": ids}


def _is_trusted_invite_link(link: str, share_link: str) -> bool:
    """The mailed link must be this assessment's permanent link on an origin we serve."""
    import re
    from urllib.parse import urlparse

    parsed = urlparse(link)
    if parsed.scheme not in ("http", "https") or parsed.path != f"/assessment/{share_link}":
        return False
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin in settings.CORS_ORIGINS:
        return True
    return bool(settings.CORS_ORIGIN_REGEX and re.fullmatch(settings.CORS_ORIGIN_REGEX, origin))


async def send_invite_mail(
    db: AsyncIOMotorDatabase,
    workspace_id: str,
    assessment_id: str,
    track: str,
    to_emails: list[str],
    bcc_emails: list[str],
    link: str,
    sender: dict,
    from_email: str | None = None,
) -> dict:
    """Mail the chosen track's template to the To / Bcc recipients, with the assessment link."""
    assessment = await db.assessments.find_one(
        {"_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id), "is_active": True},
        {"share_link": 1},
    )
    if not assessment:
        raise NotFoundException(ErrorMessages.ASSESSMENT_NOT_FOUND)
    if not _is_trusted_invite_link(link, assessment.get("share_link") or ""):
        raise ForbiddenException("Invalid assessment link")

    to_list = list(dict.fromkeys(e.strip().lower() for e in to_emails if e.strip()))
    bcc_list = [
        e
        for e in dict.fromkeys(e.strip().lower() for e in bcc_emails if e.strip())
        if e not in to_list
    ]
    sender_name = f"{sender.get('first_name', '')} {sender.get('last_name', '')}".strip() or "HR"
    subject, html_body, text_body = email_templates.render_assessment_invite(
        track, link, sender_name
    )
    logo = email_templates.load_logo_png()
    try:
        await email_service.send_bulk_email(
            to_list,
            bcc_list,
            subject,
            html_body,
            text_body,
            reply_to=from_email or sender.get("email"),
            from_email=from_email,
            inline_images={email_templates.LOGO_CID: logo} if logo else None,
        )
    except email_service.aiosmtplib.SMTPAuthenticationError as exc:
        logger.error(f"Invite mail login rejected: {exc.code}")
        raise ConflictException(
            "The mail server rejected the sender login. Update the SMTP password "
            "(a Gmail app password) in the backend mail settings."
        ) from exc
    except Exception as exc:
        logger.exception("Invite mail failed")
        raise ConflictException("Could not send the email. Check the mail settings.") from exc
    await db.invite_mail_logs.insert_one(
        {
            "assessment_id": ObjectId(assessment_id),
            "workspace_id": ObjectId(workspace_id),
            "track": track,
            "subject": subject,
            "from_email": from_email or settings.SMTP_USER,
            "to": to_list,
            "bcc": bcc_list,
            "sent_by": str(sender.get("_id", "")),
            "sent_by_name": sender_name,
            "sent_at": utcnow(),
        }
    )
    return {"sent_to": len(to_list) + len(bcc_list), "subject": subject}


async def list_sent_invites(
    db: AsyncIOMotorDatabase, workspace_id: str, assessment_id: str, limit: int = 20
) -> list[dict]:
    """Most recent invitation mails sent for this assessment, newest first."""
    docs = (
        await db.invite_mail_logs.find(
            {"assessment_id": ObjectId(assessment_id), "workspace_id": ObjectId(workspace_id)}
        )
        .sort("sent_at", -1)
        .to_list(limit)
    )
    return serialize_docs(docs)
