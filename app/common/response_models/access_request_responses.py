from datetime import datetime

from pydantic import BaseModel

from app.common.constants.app_constants import AccessGateStatus, AccessRequestStatus
from app.common.schemas.pagination import PaginationMeta


class AccessRequestResponse(BaseModel):
    id: str
    candidate_id: str
    candidate_name: str
    candidate_email: str
    assessment_id: str
    assessment_name: str
    workspace_id: str | None = None
    status: AccessRequestStatus
    prior_assessment_count: int = 0
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None


class AccessRequestListResponse(BaseModel):
    requests: list[AccessRequestResponse]
    pagination: PaginationMeta


class AccessRequestCountResponse(BaseModel):
    count: int


class AccessRequestRejectedResponse(BaseModel):
    id: str
    status: str


class CandidateAccessStateResponse(BaseModel):
    """What the candidate's waiting screen needs (never exposes internal ids)."""

    status: AccessGateStatus
    requested_at: str | None = None
    expires_at: str | None = None
    retry_at: str | None = None
