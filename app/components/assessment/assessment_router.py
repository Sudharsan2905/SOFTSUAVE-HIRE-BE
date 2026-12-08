from typing import Annotated, Literal

from bson import ObjectId
from fastapi import BackgroundTasks, Query, Request

from app.common.constants.messages import ErrorMessages, SuccessMessages
from app.common.masking import mask_pii
from app.common.response_models.assessment_responses import (
    AssessmentDetailResponse,
    AssessmentStatsResponse,
    BatchResponse,
    ScoreFilterResponse,
    ShareLinkResponse,
    SubmissionStatsResponse,
)
from app.common.responses import ApiResponse, success_response
from app.common.router import DefaultResponseRouter
from app.components.assessment import assessment_service, score_filter_service
from app.components.assessment.access import (
    AssessmentGuard,
    CandidateGuard,
    ShareGuard,
    SubmissionGuard,
    WorkspaceGuard,
    is_interviewer,
    verify_assessments_in_workspace,
)
from app.components.assessment.assessment_schemas import (
    AssignInterviewersRequest,
    CreateAssessmentRequest,
    CreateBatchRequest,
    CreateShareRequest,
    ReaccessRequest,
    SendInviteRequest,
    TerminateSubmissionRequest,
    UpdateAssessmentRequest,
    UpdatePermanentLinkRestrictionRequest,
    UpdateShareRequest,
)
from app.components.auth.auth_dependencies import AdminUser, StaffUser
from app.core.dependencies import DB
from app.core.limiter import limiter

router = DefaultResponseRouter(prefix="/workspaces/{workspace_id}/assessments")


@router.get(
    "/stats", response_model=ApiResponse[AssessmentStatsResponse], dependencies=[WorkspaceGuard]
)
async def get_assessment_stats(
    workspace_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    result = await assessment_service.get_assessment_stats(db, workspace_id)
    return success_response(SuccessMessages.ASSESSMENT_STATS_RETRIEVED, result)


# Declared before ``/{assessment_id}`` so this fixed path is not captured as an assessment id.
@router.get(
    "/score-filter",
    response_model=ApiResponse[ScoreFilterResponse],
    dependencies=[WorkspaceGuard],
)
async def get_score_filter(
    workspace_id: str,
    db: DB,
    current_user: AdminUser,
    assessment_ids: Annotated[list[str], Query(min_length=1, max_length=10)],
    pass_percentage: Annotated[float | None, Query(ge=0, le=100)] = None,
    result: Annotated[Literal["all", "passed", "failed", "incomplete"], Query()] = "all",
    search: Annotated[str | None, Query()] = None,
    sort_by: Annotated[Literal["percentage", "name"], Query()] = "percentage",
    sort_order: Annotated[Literal["asc", "desc"], Query()] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    from_date: Annotated[str | None, Query()] = None,
    to_date: Annotated[str | None, Query()] = None,
) -> dict:
    # Every id must be an active assessment of this workspace (all-or-nothing, else 404).
    assessment_oids = await verify_assessments_in_workspace(db, workspace_id, assessment_ids)
    data = await score_filter_service.get_score_filter(
        db,
        assessment_oids,
        pass_percentage,
        result,
        search,
        sort_by,
        sort_order,
        page,
        page_size,
        from_date,
        to_date,
    )
    return success_response(SuccessMessages.SCORE_FILTER_RETRIEVED, data)


# Same shape as ``/{assessment_id}/submissions/export``: every match, unpaged, as flat rows.
@router.get("/score-filter/export", dependencies=[WorkspaceGuard])
async def export_score_filter(
    workspace_id: str,
    db: DB,
    current_user: AdminUser,
    assessment_ids: Annotated[list[str], Query(min_length=1, max_length=10)],
    pass_percentage: Annotated[float | None, Query(ge=0, le=100)] = None,
    result: Annotated[Literal["all", "passed", "failed", "incomplete"], Query()] = "all",
    search: Annotated[str | None, Query()] = None,
    sort_by: Annotated[Literal["percentage", "name"], Query()] = "percentage",
    sort_order: Annotated[Literal["asc", "desc"], Query()] = "desc",
    from_date: Annotated[str | None, Query()] = None,
    to_date: Annotated[str | None, Query()] = None,
) -> dict:
    assessment_oids = await verify_assessments_in_workspace(db, workspace_id, assessment_ids)
    data = await score_filter_service.export_score_filter(
        db,
        assessment_oids,
        pass_percentage,
        result,
        search,
        sort_by,
        sort_order,
        from_date,
        to_date,
    )
    return success_response(SuccessMessages.EXPORT_READY, data)


@router.get("", dependencies=[WorkspaceGuard])
async def list_assessments(
    workspace_id: str,
    db: DB,
    current_user: StaffUser,
    search: Annotated[str | None, Query()] = None,
    sort_by: Annotated[str, Query()] = "created_at",
    sort_order: Annotated[str, Query()] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    accessibility: Annotated[str | None, Query()] = None,
) -> dict:
    result = await assessment_service.get_assessments(
        db,
        workspace_id,
        search,
        sort_by,
        sort_order,
        page,
        page_size,
        accessibility,
        interviewer_id=current_user["_id"] if is_interviewer(current_user) else None,
    )
    return success_response(SuccessMessages.ASSESSMENTS_RETRIEVED, result)


@router.post(
    "", response_model=ApiResponse[AssessmentDetailResponse], dependencies=[WorkspaceGuard]
)
async def create_assessment(
    workspace_id: str,
    request: CreateAssessmentRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    result = await assessment_service.create_assessment(
        db, workspace_id, request.model_dump(), current_user["_id"]
    )
    return success_response(SuccessMessages.ASSESSMENT_CREATED, result)


@router.get(
    "/{assessment_id}",
    response_model=ApiResponse[AssessmentDetailResponse],
    dependencies=[AssessmentGuard],
)
async def get_assessment(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: StaffUser,
) -> dict:
    result = await assessment_service.get_assessment(db, workspace_id, assessment_id)
    if is_interviewer(current_user):
        result = mask_pii(result)
    return success_response(SuccessMessages.ASSESSMENT_RETRIEVED, result)


@router.delete("/{assessment_id}", dependencies=[AssessmentGuard])
async def delete_assessment(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    await assessment_service.delete_assessment(db, workspace_id, assessment_id)
    return success_response(SuccessMessages.ASSESSMENT_DELETED)


@router.put(
    "/{assessment_id}",
    response_model=ApiResponse[AssessmentDetailResponse],
    dependencies=[AssessmentGuard],
)
async def update_assessment(
    workspace_id: str,
    assessment_id: str,
    request: UpdateAssessmentRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    result = await assessment_service.update_assessment(
        db, workspace_id, assessment_id, request.model_dump()
    )
    return success_response(SuccessMessages.ASSESSMENT_UPDATED, result)


@router.post(
    "/{assessment_id}/batches",
    response_model=ApiResponse[BatchResponse],
    dependencies=[AssessmentGuard],
)
async def create_batch(
    workspace_id: str,
    assessment_id: str,
    request: CreateBatchRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    result = await assessment_service.create_batch(db, workspace_id, assessment_id, request.name)
    return success_response(SuccessMessages.BATCH_CREATED, result)


@router.get("/{assessment_id}/submissions", dependencies=[AssessmentGuard])
async def list_submissions(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: StaffUser,
    search: Annotated[str | None, Query()] = None,
    sort_by: Annotated[str, Query()] = "created_at",
    sort_order: Annotated[str, Query()] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    status: Annotated[str | None, Query()] = None,
    from_date: Annotated[str | None, Query()] = None,
    to_date: Annotated[str | None, Query()] = None,
    result: Annotated[Literal["passed", "failed"] | None, Query()] = None,
    batch: Annotated[str | None, Query()] = None,
) -> dict:
    data = await assessment_service.get_submissions(
        db,
        assessment_id,
        search,
        sort_by,
        sort_order,
        page,
        page_size,
        status=status,
        from_date=from_date,
        to_date=to_date,
        result=result,
        batch=batch,
    )
    if is_interviewer(current_user):
        data = mask_pii(data)
    return success_response(SuccessMessages.SUBMISSIONS_RETRIEVED, data)


@router.get("/{assessment_id}/submissions/export", dependencies=[AssessmentGuard])
async def export_submission_list(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: AdminUser,
    status: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query()] = None,
    sort_by: Annotated[str, Query()] = "started_at",
    sort_order: Annotated[str, Query()] = "desc",
    from_date: Annotated[str | None, Query()] = None,
    to_date: Annotated[str | None, Query()] = None,
    result: Annotated[Literal["passed", "failed"] | None, Query()] = None,
    batch: Annotated[str | None, Query()] = None,
) -> dict:
    data = await assessment_service.export_submissions(
        db,
        assessment_id,
        status,
        search,
        sort_by,
        sort_order=sort_order,
        from_date=from_date,
        to_date=to_date,
        result=result,
        batch=batch,
    )
    return success_response(SuccessMessages.EXPORT_READY, data)


@router.get(
    "/{assessment_id}/submissions/stats",
    response_model=ApiResponse[SubmissionStatsResponse],
    dependencies=[AssessmentGuard],
)
async def get_submission_stats(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: StaffUser,
) -> dict:
    result = await assessment_service.get_submission_stats(db, assessment_id)
    return success_response(SuccessMessages.SUBMISSION_STATS_RETRIEVED, result)


@router.get("/{assessment_id}/submissions/{submission_id}", dependencies=[SubmissionGuard])
async def get_submission(
    workspace_id: str,
    assessment_id: str,
    submission_id: str,
    db: DB,
    current_user: StaffUser,
) -> dict:
    result = await assessment_service.get_submission_detail(db, submission_id)
    if is_interviewer(current_user):
        result = mask_pii(result)
    return success_response(SuccessMessages.SUBMISSION_RETRIEVED, result)


@router.post(
    "/{assessment_id}/submissions/{submission_id}/reaccess", dependencies=[SubmissionGuard]
)
async def grant_reaccess(
    workspace_id: str,
    assessment_id: str,
    submission_id: str,
    request: ReaccessRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    await assessment_service.grant_reaccess(
        db, submission_id, current_user["_id"], request.reason, request.reason_category
    )
    return success_response(SuccessMessages.REACCESS_GRANTED)


@router.delete("/{assessment_id}/submissions/{submission_id}", dependencies=[SubmissionGuard])
async def delete_submission(
    workspace_id: str,
    assessment_id: str,
    submission_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    await assessment_service.delete_submission(db, assessment_id, submission_id)
    return success_response(SuccessMessages.SUBMISSION_DELETED)


@router.post(
    "/{assessment_id}/submissions/{submission_id}/terminate", dependencies=[SubmissionGuard]
)
async def terminate_submission(
    workspace_id: str,
    assessment_id: str,
    submission_id: str,
    request: TerminateSubmissionRequest,
    db: DB,
    current_user: AdminUser,
    background_tasks: BackgroundTasks,
) -> dict:
    from app.components.candidate import candidate_service
    from app.components.scoring import scoring_tasks

    current_round = await candidate_service.put_session_terminated(
        db, submission_id, request.reason
    )
    background_tasks.add_task(
        scoring_tasks.calculate_and_store_score, db, submission_id, current_round
    )
    return success_response(SuccessMessages.SESSION_TERMINATED)


@router.post(
    "/{assessment_id}/submissions/{submission_id}/complete", dependencies=[SubmissionGuard]
)
async def force_complete_submission(
    workspace_id: str,
    assessment_id: str,
    submission_id: str,
    db: DB,
    current_user: AdminUser,
    background_tasks: BackgroundTasks,
) -> dict:
    from app.components.candidate import candidate_service
    from app.components.scoring import scoring_tasks

    current_round = await candidate_service.put_session_completed(db, submission_id)
    background_tasks.add_task(
        scoring_tasks.calculate_and_store_score, db, submission_id, current_round
    )
    return success_response(SuccessMessages.SESSION_COMPLETED)


@router.post("/{assessment_id}/submissions/{submission_id}/resume", dependencies=[SubmissionGuard])
async def resume_interview(
    workspace_id: str,
    assessment_id: str,
    submission_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    """Resume an ON_HOLD candidate session. Pushes a live WebSocket event if connected."""
    await assessment_service.admin_resume_interview(db, submission_id, current_user["_id"])
    return success_response(SuccessMessages.INTERVIEW_RESUMED)


@router.get(
    "/{assessment_id}/candidates/{candidate_id}/submission",
    dependencies=[CandidateGuard],
)
async def get_candidate_submission(
    workspace_id: str,
    assessment_id: str,
    candidate_id: str,
    db: DB,
    current_user: StaffUser,
    version: Annotated[str, Query()] = "current",
) -> dict:
    from app.components.version_history import version_service

    result = await version_service.get_candidate_submission(
        db, assessment_id, candidate_id, version
    )
    if is_interviewer(current_user):
        result = mask_pii(result)
    return success_response(SuccessMessages.SUBMISSION_RETRIEVED, result)


@router.get(
    "/{assessment_id}/candidates/{candidate_id}/submission/screenshots",
    dependencies=[CandidateGuard],
)
async def get_candidate_screenshots(
    workspace_id: str,
    assessment_id: str,
    candidate_id: str,
    db: DB,
    current_user: StaffUser,
    version: Annotated[str, Query()] = "current",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 24,
) -> dict:
    """One page of screenshots, loaded when the Screenshots tab is opened."""
    from app.components.version_history import version_service

    result = await version_service.get_candidate_screenshots(
        db, assessment_id, candidate_id, version, page, page_size
    )
    return success_response(SuccessMessages.SUBMISSION_RETRIEVED, result)


@router.get(
    "/{assessment_id}/candidates/{candidate_id}/versions",
    dependencies=[CandidateGuard],
)
async def get_candidate_versions(
    workspace_id: str,
    assessment_id: str,
    candidate_id: str,
    db: DB,
    current_user: StaffUser,
) -> dict:
    from app.components.version_history import version_service

    sub = await db.assessment_submissions.find_one(
        {
            "assessment_id": ObjectId(assessment_id),
            "candidate_id": ObjectId(candidate_id),
        }
    )
    if not sub:
        from app.common.exceptions import NotFoundException

        raise NotFoundException(ErrorMessages.SUBMISSION_NOT_FOUND)
    versions = await version_service.get_versions_list(db, str(sub["_id"]))
    return success_response(SuccessMessages.VERSIONS_RETRIEVED, {"versions": versions})


@router.get("/{assessment_id}/interviewers", dependencies=[AssessmentGuard])
async def list_assignable_interviewers(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    """Interviewers in this workspace, flagged with whether they hold this assessment."""
    result = await assessment_service.list_assignable_interviewers(db, workspace_id, assessment_id)
    return success_response("Interviewers retrieved", result)


@router.put("/{assessment_id}/interviewers", dependencies=[AssessmentGuard])
async def assign_interviewers(
    workspace_id: str,
    assessment_id: str,
    request: AssignInterviewersRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    result = await assessment_service.assign_interviewers(
        db, workspace_id, assessment_id, request.interviewer_ids
    )
    return success_response("Interviewers assigned", result)


@router.get("/{assessment_id}/mail-sender", dependencies=[AssessmentGuard])
async def get_mail_sender(
    workspace_id: str,
    assessment_id: str,
    current_user: AdminUser,
) -> dict:
    """The address invitation mails are sent from (shown in the compose popup)."""
    from app.core.config import settings

    return success_response("Mail sender", {"from": settings.SMTP_USER or None})


@router.get("/{assessment_id}/sent-invites", dependencies=[AssessmentGuard])
async def list_sent_invites(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    """Stored history of invitation mails (recipients, template, sender, time)."""
    result = await assessment_service.list_sent_invites(db, workspace_id, assessment_id)
    return success_response("Sent invitations retrieved", result)


@router.post("/{assessment_id}/send-invite", dependencies=[AssessmentGuard])
@limiter.limit("10/minute")
async def send_invite(
    request: Request,
    workspace_id: str,
    assessment_id: str,
    body: SendInviteRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    """Email the Java or Python invitation template to the given candidates (Bcc)."""
    result = await assessment_service.send_invite_mail(
        db,
        workspace_id,
        assessment_id,
        body.track,
        [str(e) for e in body.to],
        [str(e) for e in body.bcc],
        body.link,
        current_user,
        str(body.from_email) if body.from_email else None,
    )
    return success_response("Invitation sent", result)


@router.put("/{assessment_id}/permanent-restriction", dependencies=[AssessmentGuard])
async def update_permanent_restriction(
    workspace_id: str,
    assessment_id: str,
    request: UpdatePermanentLinkRestrictionRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    await assessment_service.update_permanent_link_restriction(
        db, workspace_id, assessment_id, request.model_dump()
    )
    return success_response(SuccessMessages.PERMANENT_RESTRICTION_UPDATED)


@router.post(
    "/{assessment_id}/shares",
    response_model=ApiResponse[ShareLinkResponse],
    dependencies=[AssessmentGuard],
)
async def create_share(
    workspace_id: str,
    assessment_id: str,
    request: CreateShareRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    from app.components.assessment import share_service

    result = await share_service.create_share(
        db, assessment_id, workspace_id, request.model_dump(), current_user["_id"]
    )
    return success_response(SuccessMessages.SHARE_LINK_CREATED, result)


@router.get("/{assessment_id}/shares", dependencies=[AssessmentGuard])
async def list_shares(
    workspace_id: str,
    assessment_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    from app.components.assessment import share_service

    result = await share_service.get_shares(db, assessment_id, workspace_id)
    return success_response(SuccessMessages.SHARES_RETRIEVED, result)


@router.put(
    "/{assessment_id}/shares/{share_id}",
    response_model=ApiResponse[ShareLinkResponse],
    dependencies=[ShareGuard],
)
async def update_share(
    workspace_id: str,
    assessment_id: str,
    share_id: str,
    request: UpdateShareRequest,
    db: DB,
    current_user: AdminUser,
) -> dict:
    from app.components.assessment import share_service

    result = await share_service.update_share(db, share_id, workspace_id, request.model_dump())
    return success_response(SuccessMessages.SHARE_UPDATED, result)


@router.delete("/{assessment_id}/shares/{share_id}", dependencies=[ShareGuard])
async def delete_share(
    workspace_id: str,
    assessment_id: str,
    share_id: str,
    db: DB,
    current_user: AdminUser,
) -> dict:
    from app.components.assessment import share_service

    await share_service.delete_share(db, share_id, workspace_id)
    return success_response(SuccessMessages.SHARE_REVOKED)


# Public router — no workspace prefix, no auth required
public_router = DefaultResponseRouter()


@public_router.get("/assessments/share/validate")
@limiter.limit("60/minute")
async def validate_share_link(
    request: Request,
    link: Annotated[str, Query()],
    db: DB,
) -> dict:
    result = await assessment_service.validate_sharelink(db, link)
    return success_response(SuccessMessages.SHARE_LINK_VALIDATED, result)
