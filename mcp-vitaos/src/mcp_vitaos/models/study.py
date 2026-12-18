from typing import Literal

from pydantic import BaseModel, Field


class StudySessionInput(BaseModel):
    subject: str
    duration_minutes: int = 25


class StudySessionResult(BaseModel):
    session_id: str
    subject: str
    started_at: str
    ends_at: str
    duration_minutes: int


class StudyRecordInput(BaseModel):
    subject: str
    hours: float
    difficulty: int = Field(ge=1, le=10, description="Difficulty rating from 1 to 10")
    performance: int = Field(ge=0, le=100, description="Performance score from 0 to 100")
    activity: str = ""
    result: str = ""
    understood: str = ""
    not_understood: str = ""
    next_step: str = ""
    session_id: str | None = None


class StudyRecordDraft(BaseModel):
    staging_path: str
    filename: str
    content_preview: str
    target_vault_path: str
    message: str


class ConfirmStudyRecordInput(BaseModel):
    staging_path: str


class DiscardStudyRecordInput(BaseModel):
    staging_path: str


class StudyRecordDiscarded(BaseModel):
    staging_path: str
    status: Literal["discarded"] = "discarded"


class StudyRecordConfirmed(BaseModel):
    final_path: str
    filename: str
    status: Literal["confirmed"] = "confirmed"


class StudyRecordsListInput(BaseModel):
    subject: str | None = None
    period: str | None = None
    study: str | None = None
    limit: int = Field(default=50, ge=1, le=200)


class StudyRecordSummary(BaseModel):
    path: str
    date: str = ""
    study: str = ""
    period: str = ""
    subject: str = ""
    hours: float = 0.0
    difficulty: int | None = None
    performance: int | None = None


class StudyRecordsListResult(BaseModel):
    count: int
    total_hours: float
    avg_difficulty: float | None = None
    avg_performance: float | None = None
    active_sessions: list[StudySessionResult] = Field(default_factory=list)
    records: list[StudyRecordSummary] = Field(default_factory=list)
