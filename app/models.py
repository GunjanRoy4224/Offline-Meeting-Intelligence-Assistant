"""
Pydantic v2 models for data validation and API responses.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class JobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"


class Task(BaseModel):
    model_config = ConfigDict(extra="ignore")

    assignee: str = Field(..., description="Person assigned to task (or 'Unassigned')")
    task: str = Field(..., description="Actionable task description")
    deadline: str = Field(default="TBD", description="Due date or 'TBD'")
    confidence: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="LLM-reported heuristic quality score (0.0-1.0, not a calibrated probability)",
    )
    evidence: str = Field(default="", description="Supporting transcript excerpt")
    decision_maker: str = Field(default="Unknown", description="Person who assigned/decided if explicit, else 'Unknown'")
    timestamp_start: Optional[float] = Field(default=None, description="Approximate start timestamp in seconds")
    timestamp_end: Optional[float] = Field(default=None, description="Approximate end timestamp in seconds")
    status: str = Field(default="pending", description="pending | completed")

    @field_validator("assignee", "task")
    @classmethod
    def non_empty_strings(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Must not be empty")
        return v.strip()


class Decision(BaseModel):
    model_config = ConfigDict(extra="ignore")

    decision: str = Field(..., description="Decision text")
    decision_maker: str = "Unknown"
    evidence: str = ""
    timestamp_start: Optional[float] = None
    status: Literal["pending_review", "approved", "rejected"] = "pending_review"

    @field_validator("decision")
    @classmethod
    def non_empty_decision(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Decision must not be empty")
        return v.strip()


class UploadResponse(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    job_id: str
    status: JobStatus = JobStatus.QUEUED
    message: str = "File queued for processing"
    filename: str
    meeting_id: Optional[str] = None
    duplicate_of: Optional[str] = None


class StatusResponse(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    job_id: str
    status: JobStatus
    filename: str
    meeting_id: Optional[str] = None
    progress: Optional[str] = None
    language: Optional[str] = None
    output_language: Optional[str] = None
    audio_duration_sec: Optional[float] = None
    transcript: Optional[str] = None
    segments: Optional[list[dict[str, Any]]] = None
    tasks: Optional[list[Task]] = None
    summary: Optional[dict[str, Any]] = None
    minutes: Optional[dict[str, Any]] = None
    decisions: Optional[list[dict[str, Any]]] = None
    timings: Optional[dict[str, Any]] = None
    warnings: Optional[list[str]] = None
    user_edits: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None


class HealthCheckResponse(BaseModel):
    status: str = "ok"
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    services: Optional[dict[str, Any]] = None


class AskQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(..., min_length=2, max_length=1000)
    output_language: Optional[str] = Field(default=None, description="Optional target language for answer")


class SummaryReviewSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    executive_summary: Optional[str] = None
    key_points: Optional[list[str]] = None
    topics: Optional[list[str]] = None


class MinutesReviewSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    agenda: Optional[list[str]] = None
    discussion_points: Optional[list[str]] = None
    next_steps: Optional[list[str]] = None
    notes: Optional[str] = None


class ReviewUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: Optional[SummaryReviewSchema] = None
    minutes: Optional[MinutesReviewSchema] = None
    tasks: Optional[list[Task]] = None
    decisions: Optional[list[Decision]] = None


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_.-]+$")
    email: str = Field(..., min_length=5, max_length=120, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if not any(c.isalpha() for c in v) or not any(c.isdigit() for c in v):
            raise ValueError("Password must include at least one letter and one number")
        return v


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class UserProfileResponse(BaseModel):
    user_id: str
    username: str
    email: str
    single_user_mode: bool = False


class AuthResponse(BaseModel):
    user: UserProfileResponse
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    csrf_token: Optional[str] = None
