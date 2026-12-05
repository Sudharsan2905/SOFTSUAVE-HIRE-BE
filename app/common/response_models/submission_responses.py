from datetime import datetime

from pydantic import BaseModel

from app.common.constants.app_constants import (
    MalpracticeType,
    SubmissionResult,
    SubmissionStatus,
)
from app.common.response_models.user_responses import CandidateProfileResponse


class QuestionOptionResponse(BaseModel):
    id: str
    text: str
    is_correct: bool | None = None
    image_url: str | None = None


class QuestionAnswerResponse(BaseModel):
    question_id: str
    question_text: str
    question_type: str
    image_url: str | None = None
    options: list[QuestionOptionResponse] = []
    candidate_answer: list[str] = []
    is_correct: bool | None = None


class RoundDataResponse(BaseModel):
    round_number: int
    score: int = 0
    percentage: float = 0.0
    started_at: datetime | None = None
    completed_at: datetime | None = None
    question_answers: list[QuestionAnswerResponse] = []


class MalpracticeEventResponse(BaseModel):
    type: MalpracticeType
    timestamp: datetime
    round: int
    description: str = ""
    screen_image_url: str | None = None
    face_image_url: str | None = None
    screen_video_url: str | None = None
    audio_clip_url: str | None = None
    is_terminal: bool = False
    counted: bool = True


class ScreenshotResponse(BaseModel):
    url: str
    round: int
    taken_at: datetime


class VersionSummaryResponse(BaseModel):
    version: int
    status: str
    percentage: float
    started_at: datetime | None = None
    completed_at: datetime | None = None
    reaccess_reason: str | None = None


class MonitoringDetailsResponse(BaseModel):
    tab_monitoring: bool = False
    audio_monitoring: bool = False
    video_monitoring: bool = False
    screenshot_enabled: bool = False
    screenshot_mode: str = "time_interval"
    screenshot_interval_seconds: int | None = None
    screenshot_count: int | None = None
    start_time: str | None = None
    end_time: str | None = None


class CandidateSubmissionResponse(BaseModel):
    candidate: CandidateProfileResponse
    submission_id: str
    status: SubmissionStatus
    score: int
    percentage: float
    pass_percentage: int | None = None
    result: SubmissionResult | None = None
    malpractice_count: int
    reaccess_count: int
    started_at: datetime | None = None
    completed_at: datetime | None = None
    current_version: int
    available_versions: list[VersionSummaryResponse]
    rounds: list[RoundDataResponse]
    malpractice_events: list[MalpracticeEventResponse]
    screenshots: list[ScreenshotResponse]
    screenshot_count: int = 0
    monitoring_details: MonitoringDetailsResponse | None = None
