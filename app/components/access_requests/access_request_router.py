"""Workspace-level endpoints for new-assessment access requests (admins and super admins).

Mounted at ``/workspaces/{workspace_id}/access-requests`` like the other workspace resources;
``WorkspaceGuard`` limits it to the workspace's members and super admins.
"""

from typing import Annotated

from fastapi import Query

from app.common.constants.messages import SuccessMessages
from app.common.response_models.access_request_responses import (
    AccessRequestCountResponse,
    AccessRequestListResponse,
    AccessRequestRejectedResponse,
    AccessRequestResponse,
)
from app.common.responses import ApiResponse, success_response
from app.common.router import DefaultResponseRouter
from app.components.access_requests import access_request_service
from app.components.assessment.access import WorkspaceGuard
from app.components.auth.auth_dependencies import AdminUser
from app.core.dependencies import DB

router = DefaultResponseRouter(prefix="/workspaces/{workspace_id}/access-requests")


@router.get(
    "/count",
    response_model=ApiResponse[AccessRequestCountResponse],
    dependencies=[WorkspaceGuard],
)
async def get_pending_count(workspace_id: str, db: DB, current_user: AdminUser) -> dict:
    result = await access_request_service.count_pending(db, workspace_id)
    return success_response(SuccessMessages.ACCESS_REQUEST_COUNT_RETRIEVED, result)


@router.get(
    "",
    response_model=ApiResponse[AccessRequestListResponse],
    dependencies=[WorkspaceGuard],
)
async def list_access_requests(
    workspace_id: str,
    db: DB,
    current_user: AdminUser,
    status: Annotated[str, Query(pattern="^(pending|approved|all)$")] = "pending",
    assessment_id: Annotated[str | None, Query()] = None,
    candidate_id: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    result = await access_request_service.list_requests(
        db, workspace_id, status, assessment_id, candidate_id, search, page, page_size
    )
    return success_response(SuccessMessages.ACCESS_REQUESTS_RETRIEVED, result)


@router.post(
    "/{request_id}/approve",
    response_model=ApiResponse[AccessRequestResponse],
    dependencies=[WorkspaceGuard],
)
async def approve_access_request(
    workspace_id: str, request_id: str, db: DB, current_user: AdminUser
) -> dict:
    result = await access_request_service.approve(db, current_user["_id"], workspace_id, request_id)
    return success_response(SuccessMessages.ACCESS_REQUEST_APPROVED, result)


@router.post(
    "/{request_id}/reject",
    response_model=ApiResponse[AccessRequestRejectedResponse],
    dependencies=[WorkspaceGuard],
)
async def reject_access_request(
    workspace_id: str, request_id: str, db: DB, current_user: AdminUser
) -> dict:
    result = await access_request_service.reject(db, current_user["_id"], workspace_id, request_id)
    return success_response(SuccessMessages.ACCESS_REQUEST_REJECTED, result)
