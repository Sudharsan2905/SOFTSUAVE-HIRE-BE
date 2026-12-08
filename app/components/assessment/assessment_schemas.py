from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.common.constants.app_constants import (
    AssessmentAccessibility,
    ReaccessReasonCategory,
    RestrictionMode,
)

_ERR_RESTRICTION_MODE_REQUIRED = (
    "restriction_mode is required when restrict_candidate_access is true"
)
_ERR_RESTRICTED_EMAILS_REQUIRED = (
    "restricted_emails cannot be empty when restrict_candidate_access is true"
)


class MonitoringConfig(BaseModel):
    tab_monitoring: bool = True
    audio_monitoring: bool = True
    video_monitoring: bool = True
    screenshot_enabled: bool = True
    screenshot_mode: str = Field("time_interval", pattern="^(time_interval|count)$")
    screenshot_interval_seconds: int | None = Field(None, ge=20)
    screenshot_count: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def validate_screenshot_config(self) -> "MonitoringConfig":
        # Only enforce when screenshot_mode was explicitly provided by the caller.
        if "screenshot_mode" not in self.model_fields_set:
            return self
        if self.screenshot_mode == "time_interval" and self.screenshot_interval_seconds is None:
            raise ValueError(
                "screenshot_interval_seconds is required when screenshot_mode is 'time_interval'"
            )
        if self.screenshot_mode == "count" and self.screenshot_count is None:
            raise ValueError("screenshot_count is required when screenshot_mode is 'count'")
        return self


class CandidateMonitoringOverrides(BaseModel):
    """Partial monitoring config — only provided fields override the assessment defaults."""

    tab_monitoring: bool | None = None
    audio_monitoring: bool | None = None
    video_monitoring: bool | None = None
    screenshot_enabled: bool | None = None
    screenshot_mode: str | None = Field(None, pattern="^(time_interval|count)$")
    screenshot_interval_seconds: int | None = Field(None, ge=20)
    screenshot_count: int | None = Field(None, ge=1)


class RoundConfig(BaseModel):
    round_number: int = Field(..., ge=1)
    question_count: int = Field(..., ge=1)
    max_duration_minutes: int = Field(..., ge=1)
    question_ids: list[str] = []


class CreateAssessmentRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=200)
    description: str | None = Field(None, max_length=1000)
    rounds: list[RoundConfig] = Field(..., min_length=1)
    accessibility: AssessmentAccessibility = AssessmentAccessibility.NORMAL
    monitoring_config: MonitoringConfig | None = None
    expected_candidates: int | None = Field(None, ge=1)
    # Overall percentage a candidate must reach to pass. Optional: defaults to 50 when omitted.
    pass_percentage: int | None = Field(None, ge=1, le=100)


class UpdateAssessmentRequest(BaseModel):
    name: str | None = Field(None, min_length=2, max_length=200)
    description: str | None = None
    rounds: list[RoundConfig] | None = None
    accessibility: AssessmentAccessibility | None = None
    monitoring_config: MonitoringConfig | None = None
    expected_candidates: int | None = Field(None, ge=1)
    pass_percentage: int | None = Field(None, ge=1, le=100)


class CreateBatchRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, v: object) -> object:
        return v.strip() if isinstance(v, str) else v


class GenerateExpirableLinkRequest(BaseModel):
    assessment_id: str
    start_time: str  # ISO 8601
    end_time: str  # ISO 8601


# ─── Re-access ────────────────────────────────────────────────────────────────


class ReaccessRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)
    reason_category: ReaccessReasonCategory = ReaccessReasonCategory.OTHER


class TerminateSubmissionRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


# ─── Share System ─────────────────────────────────────────────────────────────


class CreateShareRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=100)
    monitoring_overrides: CandidateMonitoringOverrides | None = None
    start_time: str | None = None  # ISO 8601 — optional; triggers time-bounded link
    end_time: str | None = None  # ISO 8601 — required when start_time is provided
    restrict_candidate_access: bool = False
    restriction_mode: RestrictionMode | None = None
    restricted_emails: list[str] = Field(default_factory=list)

    @field_validator("restricted_emails", mode="before")
    @classmethod
    def normalise_emails(cls, v: list[str]) -> list[str]:
        """Lowercase, strip whitespace, remove empty values, and deduplicate."""
        seen: set[str] = set()
        result: list[str] = []
        for raw in v:
            email = raw.strip().lower()
            if email and email not in seen:
                seen.add(email)
                result.append(email)
        return result

    @model_validator(mode="after")
    def validate_fields(self) -> "CreateShareRequest":
        from datetime import UTC
        from datetime import datetime as _dt

        if self.start_time and not self.end_time:
            raise ValueError("end_time is required when start_time is provided")
        if self.start_time and self.end_time:
            try:
                s = _dt.fromisoformat(self.start_time).replace(tzinfo=UTC)
                e = _dt.fromisoformat(self.end_time).replace(tzinfo=UTC)
            except ValueError as err:
                raise ValueError(
                    "start_time and end_time must be valid ISO 8601 timestamps"
                ) from err
            if e <= s:
                raise ValueError("end_time must be after start_time")

        if self.restrict_candidate_access:
            if self.restriction_mode is None:
                raise ValueError(_ERR_RESTRICTION_MODE_REQUIRED)
            if not self.restricted_emails:
                raise ValueError(_ERR_RESTRICTED_EMAILS_REQUIRED)

        return self


class UpdateShareRequest(BaseModel):
    label: str | None = Field(None, min_length=1, max_length=100)
    start_time: str | None = None  # ISO 8601
    end_time: str | None = None  # ISO 8601
    restrict_candidate_access: bool | None = None
    restriction_mode: RestrictionMode | None = None
    restricted_emails: list[str] | None = None

    @field_validator("restricted_emails", mode="before")
    @classmethod
    def normalise_emails(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        seen: set[str] = set()
        result: list[str] = []
        for raw in v:
            email = raw.strip().lower()
            if email and email not in seen:
                seen.add(email)
                result.append(email)
        return result

    @model_validator(mode="after")
    def validate_fields(self) -> "UpdateShareRequest":
        from datetime import UTC
        from datetime import datetime as _dt

        if self.start_time and self.end_time:
            try:
                s = _dt.fromisoformat(self.start_time).replace(tzinfo=UTC)
                e = _dt.fromisoformat(self.end_time).replace(tzinfo=UTC)
            except ValueError as err:
                raise ValueError(
                    "start_time and end_time must be valid ISO 8601 timestamps"
                ) from err
            if e <= s:
                raise ValueError("end_time must be after start_time")

        if self.restrict_candidate_access:
            if self.restriction_mode is None:
                raise ValueError(_ERR_RESTRICTION_MODE_REQUIRED)
            if not self.restricted_emails:
                raise ValueError(_ERR_RESTRICTED_EMAILS_REQUIRED)

        return self


class UpdatePermanentLinkRestrictionRequest(BaseModel):
    restrict_candidate_access: bool = False
    restriction_mode: RestrictionMode | None = None
    restricted_emails: list[str] = Field(default_factory=list)

    @field_validator("restricted_emails", mode="before")
    @classmethod
    def normalise_emails(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for raw in v:
            email = raw.strip().lower()
            if email and email not in seen:
                seen.add(email)
                result.append(email)
        return result

    @model_validator(mode="after")
    def validate_restriction(self) -> "UpdatePermanentLinkRestrictionRequest":
        if self.restrict_candidate_access:
            if self.restriction_mode is None:
                raise ValueError(_ERR_RESTRICTION_MODE_REQUIRED)
            if not self.restricted_emails:
                raise ValueError(_ERR_RESTRICTED_EMAILS_REQUIRED)
        return self


class SendInviteRequest(BaseModel):
    """HR invitation mail: which template (track) and the To / Bcc recipients."""

    track: Literal["java", "python"]
    to: list[EmailStr] = Field(default_factory=list, max_length=100)
    bcc: list[EmailStr] = Field(default_factory=list, max_length=100)
    link: str = Field(..., min_length=10, max_length=500)
    from_email: EmailStr | None = None

    @model_validator(mode="after")
    def need_a_recipient(self) -> "SendInviteRequest":
        if not self.to and not self.bcc:
            raise ValueError("Add at least one recipient")
        if len(self.to) + len(self.bcc) > 100:
            raise ValueError("At most 100 recipients per email")
        return self


class AssignInterviewersRequest(BaseModel):
    """Full replacement of the interviewers assigned to an assessment."""

    interviewer_ids: list[str] = Field(default_factory=list, max_length=200)
