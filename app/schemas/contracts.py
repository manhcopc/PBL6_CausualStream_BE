from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, Field


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]


class SessionSource(StrEnum):
    CAMERA = "CAMERA"
    VIDEO = "VIDEO"
    DEMO = "DEMO"


class SessionMode(StrEnum):
    DEMO = "DEMO"
    LIVE = "LIVE"


class SessionStatus(StrEnum):
    CREATED = "CREATED"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class Decision(StrEnum):
    WAIT = "WAIT"
    SPEAK = "SPEAK"
    UPDATE = "UPDATE"


class SessionCreateRequest(BaseModel):
    source: SessionSource
    mode: SessionMode
    scenario_id: str | None = None
    model_id: str | None = None
    target_actions: list[str] | None = Field(default=None, max_length=22)


class SessionResponse(BaseModel):
    session_id: str
    source: SessionSource
    mode: SessionMode
    status: SessionStatus
    model_version: str
    model_id: str | None = None
    target_actions: list[str] | None = None
    frame_interval_ms: int = 500
    is_demo: bool
    created_at: UtcDatetime
    started_at: UtcDatetime | None = None
    ended_at: UtcDatetime | None = None
    last_frame_index: int | None = None
    demo_cursor: int = 0
    finalization_pending: bool = False


class SessionListResponse(BaseModel):
    items: list[SessionResponse]
    total: int
    limit: int
    offset: int


class PredictionResponse(BaseModel):
    prediction_id: str
    session_id: str
    frame_index: int = Field(ge=0)
    timestamp_ms: int = Field(ge=0)
    action_id: str
    action_label: str
    confidence: float | None = Field(default=None, ge=0, le=1)
    decision: Decision
    message: str | None = None
    previous_prediction_id: str | None = None
    model_version: str
    inference_time_ms: float | None = None
    is_demo: bool
    created_at: UtcDatetime | None = None


class PredictionListResponse(BaseModel):
    items: list[PredictionResponse]
    total: int
    limit: int
    offset: int


class CaptionDecision(StrEnum):
    WAIT = "WAIT"
    EMIT = "EMIT"
    REVISE = "REVISE"
    WITHDRAW = "WITHDRAW"


class AdvanceDemoRequest(BaseModel):
    expected_cursor: int = Field(ge=0)


class CaptionEventResponse(BaseModel):
    event_id: str
    session_id: str
    event_index: int
    timestamp_ms: int
    decision: CaptionDecision
    caption_id: str | None = None
    text: str | None = None
    caption_version: int | None = None
    previous_event_id: str | None = None
    model_version: str
    is_demo: bool
    segment_status: str | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    model_id: str | None = None
    inference_ms: float | None = None
    processing_delay_ms: float | None = None
    is_mock: bool = False
    subject_track_id: str | None = None
    subject_generation: int | None = None
    created_at: UtcDatetime | None = None
    event_type: str | None = None
    event_payload: dict[str, Any] | None = None


class ModelLatencyBenchmark(BaseModel):
    cpu_median_ms: float = Field(ge=0)
    mps_median_ms: float = Field(ge=0)
    observations: int = Field(ge=1)
    measured_at: str
    hardware: str
    input_description: str
    mps_experimental: bool = False
    source: str


class ModelCatalogItem(BaseModel):
    model_id: str
    name: str
    available: bool
    loaded: bool
    streaming_ready: bool
    sample_frames: int
    frame_interval_ms: int
    window_ms: int
    inference_interval_ms: int
    output_types: list[str]
    latency_benchmark: ModelLatencyBenchmark | None = None
    training_evaluation: list[dict] = Field(default_factory=list)


class ModelCatalogResponse(BaseModel):
    items: list[ModelCatalogItem]


class CaptionEventListResponse(BaseModel):
    items: list[CaptionEventResponse]
    total: int
    limit: int
    offset: int


class CaptionResponse(BaseModel):
    caption_id: str
    session_id: str
    current_text: str | None
    version: int
    status: str
    created_at: UtcDatetime
    updated_at: UtcDatetime


class CaptionListResponse(BaseModel):
    items: list[CaptionResponse]


class CompletionResponse(BaseModel):
    completed: bool = True
    session_id: str
    message: str
    finalization_pending: bool = False


class ModelInfoResponse(BaseModel):
    provider: str
    provider_type: str
    model_name: str
    model_version: str
    real_model_ready: bool
    supported_modes: list[SessionMode]


class HealthResponse(BaseModel):
    status: str


class BackendReadinessResponse(BaseModel):
    status: str
    backend: str
    ai_service: str


class SystemStatusResponse(BaseModel):
    backend: dict[str, Any]
    ai_service: dict[str, Any]
    active_sessions: int
