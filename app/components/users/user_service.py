import asyncio
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.common.constants.app_constants import STAFF_ROLES, CandidateType, UserRole
from app.common.constants.messages import ErrorMessages
from app.common.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from app.common.response_models.user_responses import AdminUserResponse, CandidateProfileResponse
from app.common.utils import (
    build_pagination_meta,
    email_query,
    normalize_email,
    paginate_query,
    safe_regex,
    serialize_doc,
    serialize_docs,
    utcnow,
)
from app.components.auth.auth_service import hash_password, revoke_user_tokens, verify_password
from app.core import user_cache
from app.core.logging import logger

_REGEX = "$regex"
_OPTIONS = "$options"

# ---------------------------------------------------------------------------
# Inclusion-based field projections — only fetch what the response models need.
# Never use exclusion projections ({field: 0}) for sensitive fields; use these
# allowlists instead so new fields are not accidentally exposed.
# ---------------------------------------------------------------------------
_ADMIN_USER_PROJECTION = {
    "first_name": 1,
    "last_name": 1,
    "email": 1,
    "role": 1,
    "is_active": 1,
    "workspace_ids": 1,
    "default_workspace_id": 1,
    "created_at": 1,
}
_CANDIDATE_PROFILE_PROJECTION = {
    "first_name": 1,
    "last_name": 1,
    "email": 1,
    "phone": 1,
    "gender": 1,
    "dob": 1,
    "institution": 1,
    "location": 1,
    "candidate_type": 1,
    "created_at": 1,
}


async def create_admin_user(db: AsyncIOMotorDatabase, data: dict) -> AdminUserResponse:
    """Create an admin or super_admin user and sync their workspace memberships.

    Super admins do not require workspace assignment.
    Workspace references are stored under admin_data.workspaces.

    Raises:
        ConflictException: If the email is already registered.
        ForbiddenException: If the role is not super_admin and no valid workspace is provided.
    """
    data["email"] = normalize_email(data["email"])
    if await db.users.find_one({"email": email_query(data["email"])}, {"_id": 1}):
        raise ConflictException(ErrorMessages.EMAIL_TAKEN)

    role = data.get("role", UserRole.ADMIN)
    workspace_ids = data.get("workspace_ids") or []
    workspaces = []

    if role != UserRole.SUPER_ADMIN:
        for wid in workspace_ids:
            ws = await db.workspaces.find_one({"_id": ObjectId(wid)}, {"_id": 1})
            if ws:
                workspaces.append(ws)
        if not workspaces:
            raise ForbiddenException("At least one valid workspace must be assigned")

    now = utcnow()
    ws_ids_list = [str(ws["_id"]) for ws in workspaces]
    first_ws_id = ws_ids_list[0] if ws_ids_list else None

    doc = {
        "first_name": data["first_name"],
        "last_name": data.get("last_name") or "",
        "email": data["email"],
        "password_hash": await asyncio.to_thread(hash_password, data["password"]),
        "role": role,
        "is_active": True,
        "email_verified": False,
        "workspace_ids": ws_ids_list,
        "default_workspace_id": first_ws_id,
        "created_at": now,
        "updated_at": now,
    }
    result = await db.users.insert_one(doc)
    doc["_id"] = result.inserted_id
    logger.info(f"Admin user created: {data['email']} role={role}")
    # Re-fetch using the allowlist projection so we never return internal fields
    created = await db.users.find_one({"_id": doc["_id"]}, _ADMIN_USER_PROJECTION)
    return AdminUserResponse.model_validate(serialize_doc(created))


async def create_candidate_from_admin(
    db: AsyncIOMotorDatabase, data: dict, created_by: str | None = None
) -> CandidateProfileResponse:
    """Create a candidate account from an admin action (e.g. Schedule Wizard).

    Generates a secure random password so the candidate can later log in.
    Returns only the public candidate profile fields.

    Raises:
        ConflictException: If the email is already registered as a non-candidate.
    """
    import secrets as _secrets
    import string as _string

    email = normalize_email(data["email"])
    if await db.users.find_one({"email": email_query(email)}, {"_id": 1}):
        # Return the existing candidate instead of erroring — admin may be re-scheduling
        existing = await db.users.find_one(
            {"email": email_query(email), "role": UserRole.CANDIDATE},
            _CANDIDATE_PROFILE_PROJECTION,
        )
        if existing:
            return CandidateProfileResponse.model_validate(serialize_doc(existing))
        raise ConflictException("An account with this email already exists but is not a candidate.")

    # Auto-generate a 16-char password — candidate must reset via email in production
    alphabet = _string.ascii_letters + _string.digits + "!@#$"
    temp_password = "".join(_secrets.choice(alphabet) for _ in range(16))

    now = utcnow()
    doc = {
        "first_name": data["first_name"],
        "last_name": data.get("last_name") or "",
        "email": email,
        "password_hash": await asyncio.to_thread(hash_password, temp_password),
        "role": UserRole.CANDIDATE,
        "is_active": True,
        "email_verified": False,
        "workspace_ids": [],
        "default_workspace_id": None,
        "candidate_type": CandidateType.STUDENT,
        "google_id": None,
        "phone": data.get("phone"),
        "dob": data.get("dob"),
        "gender": data.get("gender"),
        "institution": data.get("institution"),
        "location": data.get("location"),
        "created_by": ObjectId(created_by) if created_by else None,
        "created_at": now,
        "updated_at": now,
    }
    result = await db.users.insert_one(doc)
    logger.info("Admin-created candidate: email=%s", email)
    created = await db.users.find_one({"_id": result.inserted_id}, _CANDIDATE_PROFILE_PROJECTION)
    return CandidateProfileResponse.model_validate(serialize_doc(created))


async def search_candidates_by_email(
    db: AsyncIOMotorDatabase,
    email: str,
) -> CandidateProfileResponse | None:
    """Find a single candidate by exact email match. Returns None if not found."""
    doc = await db.users.find_one(
        {"email": email_query(email), "role": UserRole.CANDIDATE},
        _CANDIDATE_PROFILE_PROJECTION,
    )
    return CandidateProfileResponse.model_validate(serialize_doc(doc)) if doc else None


async def list_users(
    db: AsyncIOMotorDatabase,
    current_user_id: str,
    role_filter: str | None = None,
    is_active_filter: bool | None = None,
) -> list[AdminUserResponse]:
    """Return all admin/super_admin users, optionally filtered by role or active status."""
    query: dict = {"role": {"$in": STAFF_ROLES}, "_id": {"$ne": ObjectId(current_user_id)}}
    if role_filter:
        query["role"] = role_filter
    if is_active_filter is not None:
        query["is_active"] = is_active_filter
    docs = await db.users.find(query, _ADMIN_USER_PROJECTION).to_list(500)
    return [AdminUserResponse.model_validate(d) for d in serialize_docs(docs)]


async def get_user(db: AsyncIOMotorDatabase, user_id: str) -> AdminUserResponse:
    """Fetch a single admin/super_admin user by ID.

    Raises:
        NotFoundException: If the user does not exist.
    """
    doc = await db.users.find_one({"_id": ObjectId(user_id)}, _ADMIN_USER_PROJECTION)
    if not doc:
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)
    return AdminUserResponse.model_validate(serialize_doc(doc))


async def _candidate_scope(db: AsyncIOMotorDatabase, admin: dict | None) -> dict | None:
    """Mongo filter limiting candidates to those the admin may see.

    A non-super admin sees candidates who have a submission on an assessment in one of the
    admin's workspaces, plus candidates that admin created themselves (e.g. via the
    Schedule Wizard, before any submission exists).  ``None`` = unrestricted (super admin
    or an internal caller that passes no admin).
    """
    if admin is None or admin.get("role") == UserRole.SUPER_ADMIN.value:
        return None
    ws_oids = [ObjectId(w) for w in (admin.get("workspace_ids") or []) if ObjectId.is_valid(w)]
    assessment_ids = [
        a["_id"]
        for a in await db.assessments.find({"workspace_id": {"$in": ws_oids}}, {"_id": 1}).to_list(
            5000
        )
    ]
    candidate_ids = await db.assessment_submissions.distinct(
        "candidate_id", {"assessment_id": {"$in": assessment_ids}}
    )
    conditions: list[dict] = [{"_id": {"$in": candidate_ids}}]
    if admin.get("_id"):
        conditions.append({"created_by": ObjectId(str(admin["_id"]))})
    return {"$or": conditions}


async def _ensure_candidate_visible(
    db: AsyncIOMotorDatabase, user_id: str, admin: dict | None
) -> None:
    """404 unless the candidate is within the admin's scope."""
    scope = await _candidate_scope(db, admin)
    if scope is None:
        return
    if not await db.users.find_one(
        {"$and": [{"_id": ObjectId(user_id), "role": UserRole.CANDIDATE}, scope]}, {"_id": 1}
    ):
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)


async def list_candidates(
    db: AsyncIOMotorDatabase,
    search: str | None = None,
    is_active: bool | None = None,
    candidate_type: str | None = None,
    page: int = 1,
    page_size: int = 20,
    scope_user: dict | None = None,
) -> dict:
    """Return a paginated list of candidates, optionally filtered by search, status, or type.

    ``scope_user`` (the calling admin) restricts non-super admins to their own workspaces'
    candidates.
    """
    query: dict = {"role": UserRole.CANDIDATE}
    scope = await _candidate_scope(db, scope_user)
    if scope is not None:
        query = {"$and": [query, scope]}
    extra: dict = {}
    if search:
        pattern = safe_regex(search)
        extra["$or"] = [
            {"first_name": {_REGEX: pattern, _OPTIONS: "i"}},
            {"last_name": {_REGEX: pattern, _OPTIONS: "i"}},
            {"email": {_REGEX: pattern, _OPTIONS: "i"}},
        ]
    if is_active is not None:
        extra["is_active"] = is_active
    if candidate_type:
        extra["candidate_type"] = candidate_type
    if extra:
        query = {"$and": [query, extra]}

    skip, limit = paginate_query(page, page_size)
    total = await db.users.count_documents(query)
    docs = (
        await db.users.find(query, _CANDIDATE_PROFILE_PROJECTION)
        .sort("created_at", -1)
        .skip(skip)
        .limit(limit)
        .to_list(limit)
    )
    candidates = [CandidateProfileResponse.model_validate(d) for d in serialize_docs(docs)]
    return {
        "candidates": [c.model_dump() for c in candidates],
        "pagination": build_pagination_meta(total, page, page_size),
    }


async def get_candidate(
    db: AsyncIOMotorDatabase, user_id: str, scope_user: dict | None = None
) -> CandidateProfileResponse:
    """Fetch a single candidate by ID.

    Raises:
        NotFoundException: If the user does not exist, is not a candidate, or is outside the
            calling admin's scope.
    """
    await _ensure_candidate_visible(db, user_id, scope_user)
    doc = await db.users.find_one(
        {"_id": ObjectId(user_id), "role": UserRole.CANDIDATE},
        _CANDIDATE_PROFILE_PROJECTION,
    )
    if not doc:
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)
    return CandidateProfileResponse.model_validate(serialize_doc(doc))


async def delete_candidate(
    db: AsyncIOMotorDatabase, user_id: str, scope_user: dict | None = None
) -> None:
    """Soft-delete a candidate by setting is_active=False and revoke their sessions.

    Raises:
        NotFoundException: If the candidate does not exist or is outside the admin's scope.
    """
    await _ensure_candidate_visible(db, user_id, scope_user)
    result = await db.users.update_one(
        {"_id": ObjectId(user_id), "role": UserRole.CANDIDATE},
        {"$set": {"is_active": False, "updated_at": utcnow()}},
    )
    user_cache.invalidate(user_id)
    await revoke_user_tokens(db, user_id)
    if result.matched_count == 0:
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)


async def get_candidate_submission_history(
    db: AsyncIOMotorDatabase, user_id: str, scope_user: dict | None = None
) -> list:
    """Return all active submissions for a candidate, joined with assessment name.

    A non-super admin only sees submissions on assessments in their own workspaces.
    """
    await _ensure_candidate_visible(db, user_id, scope_user)
    match: dict[str, Any] = {"candidate_id": ObjectId(user_id), "is_active": {"$ne": False}}
    if scope_user is not None and scope_user.get("role") != UserRole.SUPER_ADMIN.value:
        ws_oids = [
            ObjectId(w) for w in (scope_user.get("workspace_ids") or []) if ObjectId.is_valid(w)
        ]
        match["assessment_id"] = {
            "$in": [
                a["_id"]
                for a in await db.assessments.find(
                    {"workspace_id": {"$in": ws_oids}}, {"_id": 1}
                ).to_list(5000)
            ]
        }
    pipeline: list[dict[str, Any]] = [
        {"$match": match},
        {
            "$lookup": {
                "from": "assessments",
                "localField": "assessment_id",
                "foreignField": "_id",
                "as": "assessment",
            }
        },
        {"$unwind": {"path": "$assessment", "preserveNullAndEmptyArrays": True}},
        {
            "$project": {
                "assessment_name": "$assessment.name",
                "assessment_id": 1,
                "workspace_id": "$assessment.workspace_id",
                "status": 1,
                "percentage": 1,
                "started_at": 1,
                "completed_at": 1,
            }
        },
        {"$sort": {"started_at": -1}},
    ]
    docs = await db.assessment_submissions.aggregate(pipeline).to_list(200)
    return serialize_docs(docs)


async def update_candidate(
    db: AsyncIOMotorDatabase, user_id: str, data: dict, scope_user: dict | None = None
) -> CandidateProfileResponse:
    """Super admin or admin update of a candidate's profile and candidate_data.

    Role and admin_data cannot be changed through this endpoint.

    Raises:
        NotFoundException: If the candidate does not exist.
        ConflictException: If a new email is already taken.
    """
    await _ensure_candidate_visible(db, user_id, scope_user)
    user = await db.users.find_one({"_id": ObjectId(user_id), "role": UserRole.CANDIDATE})
    if not user:
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)

    _validate_super_admin_constraints(user, data)
    update: dict = {}

    if data.get("first_name") is not None:
        update["first_name"] = data["first_name"]
    if data.get("last_name") is not None:
        update["last_name"] = data["last_name"]
    if data.get("email") is not None:
        await _apply_email_update(db, user_id, user, data["email"], update)
    if data.get("is_active") is not None:
        update["is_active"] = data["is_active"]

    candidate_data = data.get("candidate_data") or {}
    if isinstance(candidate_data, dict):
        cd = candidate_data
    else:
        cd = (
            candidate_data.model_dump(exclude_none=True)
            if hasattr(candidate_data, "model_dump")
            else {}
        )
    for field in ("candidate_type", "phone", "dob", "gender", "institution", "location"):
        if cd.get(field) is not None:
            update[field] = cd[field]

    if update:
        update["updated_at"] = utcnow()
        await db.users.update_one({"_id": ObjectId(user_id)}, {"$set": update})
        user_cache.invalidate(user_id)
        if update.get("is_active") is False:
            await revoke_user_tokens(db, user_id)

    refreshed = await db.users.find_one({"_id": ObjectId(user_id)}, _CANDIDATE_PROFILE_PROJECTION)
    return CandidateProfileResponse.model_validate(serialize_doc(refreshed))


def _validate_super_admin_constraints(user: dict, data: dict) -> None:
    if user["role"] != UserRole.SUPER_ADMIN:
        return
    if data.get("role") is not None:
        raise ForbiddenException("Super admin role cannot be changed")
    if data.get("is_active") is not None:
        raise ForbiddenException("Super admin status cannot be changed")
    if data.get("workspace_ids") is not None:
        raise ForbiddenException("Super admin has access to all workspaces")


async def _apply_email_update(
    db: AsyncIOMotorDatabase, user_id: str, user: dict, new_email: str, update: dict
) -> None:
    new_email = normalize_email(new_email)
    if new_email == normalize_email(user["email"]):
        if new_email != user["email"]:
            update["email"] = new_email  # canonicalise a legacy mixed-case address
        return
    if await db.users.find_one(
        {"email": email_query(new_email), "_id": {"$ne": ObjectId(user_id)}}, {"_id": 1}
    ):
        raise ConflictException(ErrorMessages.EMAIL_TAKEN)
    update["email"] = new_email
    # A changed address is unverified until proven otherwise.
    update["email_verified"] = False


async def _sync_workspace_memberships(
    db: AsyncIOMotorDatabase, user: dict, workspace_ids: list, update: dict
) -> None:
    existing = await db.workspaces.find(
        {"_id": {"$in": [ObjectId(wid) for wid in workspace_ids]}}, {"_id": 1}
    ).to_list(len(workspace_ids))
    valid_ids = [str(ws["_id"]) for ws in existing]

    update["workspace_ids"] = valid_ids
    current_default = user.get("default_workspace_id")
    if current_default not in valid_ids:
        update["default_workspace_id"] = valid_ids[0] if valid_ids else None


def _needs_session_revocation(update: dict, user: dict) -> bool:
    """Credentials, privileges or status changed: existing sessions must not survive."""
    return (
        "password_hash" in update
        or update.get("is_active") is False
        or ("role" in update and update["role"] != user.get("role"))
    )


async def update_user(db: AsyncIOMotorDatabase, user_id: str, data: dict) -> AdminUserResponse:
    """Super admin update of any user's profile, status, role, email, password, or workspaces.

    Workspace membership in the workspaces collection is kept in sync automatically.
    Super admin status/workspaces cannot be changed.

    Raises:
        NotFoundException: If the user does not exist.
        ForbiddenException: If trying to change super admin status or workspaces.
        ConflictException: If a new email is already taken.
    """
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)

    _validate_super_admin_constraints(user, data)
    update: dict = {}

    if data.get("first_name") is not None:
        update["first_name"] = data["first_name"]
    if data.get("last_name") is not None:
        update["last_name"] = data["last_name"]

    if data.get("email") is not None:
        await _apply_email_update(db, user_id, user, data["email"], update)

    if data.get("role") is not None:
        update["role"] = data["role"]
        await db.workspaces.update_many(
            {"members.user_id": ObjectId(user_id)},
            {"$set": {"members.$[m].role": data["role"]}},
            array_filters=[{"m.user_id": ObjectId(user_id)}],
        )

    if data.get("password") is not None:
        update["password_hash"] = await asyncio.to_thread(hash_password, data["password"])
        logger.info(f"Super admin reset password for user: {user.get('email')}")

    if data.get("is_active") is not None:
        update["is_active"] = data["is_active"]

    if data.get("workspace_ids") is not None:
        await _sync_workspace_memberships(db, user, data["workspace_ids"], update)

    if data.get("default_workspace_id") is not None:
        requested_default = data["default_workspace_id"]
        current_ws_ids = update.get("workspace_ids", user.get("workspace_ids", []))
        if requested_default in current_ws_ids:
            update["default_workspace_id"] = requested_default

    if update:
        update["updated_at"] = utcnow()
        await db.users.update_one({"_id": ObjectId(user_id)}, {"$set": update})
        user_cache.invalidate(user_id)
        if _needs_session_revocation(update, user):
            await revoke_user_tokens(db, user_id)

    refreshed = await db.users.find_one({"_id": ObjectId(user_id)}, _ADMIN_USER_PROJECTION)
    return AdminUserResponse.model_validate(serialize_doc(refreshed))


async def _apply_password_change(user: dict, data: dict, update: dict) -> None:
    current_pw = data.get("current_password")
    if not current_pw:
        raise ValidationException("Current password is required to change password")
    if not await asyncio.to_thread(verify_password, current_pw, user.get("password_hash", "")):
        raise UnauthorizedException("Current password is incorrect")
    update["password_hash"] = await asyncio.to_thread(hash_password, data["password"])


async def _apply_default_workspace(
    db: AsyncIOMotorDatabase, user: dict, workspace_id: str, update: dict
) -> None:
    if not await db.workspaces.find_one({"_id": ObjectId(workspace_id)}):
        raise NotFoundException("Workspace not found")
    if user.get("role") != UserRole.SUPER_ADMIN:
        if workspace_id not in user.get("workspace_ids", []):
            raise ForbiddenException("You are not a member of this workspace")
    update["default_workspace_id"] = workspace_id


def _apply_candidate_data(data: dict, update: dict) -> None:
    raw = data.get("candidate_data") or {}
    if isinstance(raw, dict):
        cd = raw
    elif hasattr(raw, "model_dump"):
        cd = raw.model_dump(exclude_none=True)
    else:
        cd = {}
    for field in ("candidate_type", "phone", "dob", "gender", "institution", "location"):
        if cd.get(field) is not None:
            update[field] = cd[field]


async def update_me(db: AsyncIOMotorDatabase, user_id: str, data: dict) -> dict:
    """Allow an authenticated user to update their own profile, email, password, or candidate data.

    Raises:
        NotFoundException: If the user or workspace does not exist.
        ForbiddenException: If not a member of the requested workspace (non-super_admin).
        UnauthorizedException: If current_password is wrong when changing password.
        ValidationException: If new password is provided without current_password.
        ConflictException: If the new email is already taken.
    """
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise NotFoundException(ErrorMessages.USER_NOT_FOUND)

    update: dict = {}

    if data.get("first_name"):
        update["first_name"] = data["first_name"]
    if data.get("last_name") is not None:
        update["last_name"] = data["last_name"]

    if data.get("email") is not None:
        await _apply_email_update(db, user_id, user, data["email"], update)

    if data.get("password"):
        await _apply_password_change(user, data, update)

    if data.get("default_workspace_id"):
        await _apply_default_workspace(db, user, data["default_workspace_id"], update)

    _apply_candidate_data(data, update)

    if update:
        update["updated_at"] = utcnow()
        await db.users.update_one({"_id": ObjectId(user_id)}, {"$set": update})
        user_cache.invalidate(user_id)
        if "password_hash" in update:
            await revoke_user_tokens(db, user_id)

    return serialize_doc(await db.users.find_one({"_id": ObjectId(user_id)}, {"password_hash": 0}))
