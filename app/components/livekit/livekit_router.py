"""LiveKit token endpoints for admin live monitoring."""

from typing import Annotated

from bson import ObjectId
from fastapi import Body

from app.common.constants.messages import SuccessMessages
from app.common.exceptions import NotFoundException
from app.common.response_models.livekit_responses import LiveKitTokenResponse
from app.common.responses import ApiResponse, success_response
from app.common.router import DefaultResponseRouter
from app.components.assessment.access import can_access_workspace
from app.components.auth.auth_dependencies import AdminUser
from app.components.livekit import livekit_service
from app.core.dependencies import DB

livekit_router = DefaultResponseRouter()


@livekit_router.post(
    "/live-interviews/livekit-token", response_model=ApiResponse[LiveKitTokenResponse]
)
async def get_admin_livekit_token(
    db: DB,
    current_user: AdminUser,
    submission_id: Annotated[str, Body(embed=True)],
) -> dict:
    """Generate a LiveKit token for an admin to watch one candidate's screen."""
    if not ObjectId.is_valid(submission_id):
        raise NotFoundException("Submission not found")
    workspace_id = await livekit_service.resolve_workspace_id(db, submission_id)
    if not can_access_workspace(current_user, workspace_id):
        raise NotFoundException("Submission not found")
    result = livekit_service.generate_admin_token(current_user["_id"], submission_id)
    return success_response(SuccessMessages.LIVEKIT_TOKEN_GENERATED, result)
