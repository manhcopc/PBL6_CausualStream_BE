import logging

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.database.session import get_db
from app.models.caption import CaptionEventModel, CaptionModel
from app.models.prediction import PredictionModel
from app.models.session import SessionModel
from app.models.video_analysis import VideoJobModel
from app.repositories.predictions import PredictionRepository
from app.repositories.sessions import SessionRepository
from app.schemas.contracts import (
    AdvanceDemoRequest,
    BackendReadinessResponse,
    CaptionEventListResponse,
    CaptionEventResponse,
    CaptionListResponse,
    CaptionResponse,
    CompletionResponse,
    HealthResponse,
    ModelCatalogResponse,
    ModelInfoResponse,
    PredictionListResponse,
    PredictionResponse,
    SessionCreateRequest,
    SessionListResponse,
    SessionMode,
    SessionResponse,
    SessionStatus,
    SystemStatusResponse,
)
from app.services.ai_client import AIServiceClient
from app.services.auth import current_user
from app.services.demo import DEMO_MODEL_VERSION, DEMO_SCENARIOS, event_response
from app.services.demo import advance_demo as advance_local_demo
from app.services.edge_actions import EDGE_ACTIONS
from app.services.finalization import finalize_live_session
from app.services.model_benchmarks import MODEL_LATENCY_BENCHMARKS
from app.services.validation import validate_session_request, validate_upload

SELECTABLE_MODEL_IDS = frozenset({"full075", "scratch110k", "causal_edge_live"})

router = APIRouter()
logger = logging.getLogger(__name__)


def get_ai_client(settings: Settings = Depends(get_settings)) -> AIServiceClient:
    return AIServiceClient(settings)


def owned_session(db: Session, session_id: str, user_id: str | None) -> SessionModel:
    session = SessionRepository(db).get(session_id)
    if session is None or (user_id is not None and session.owner_id != user_id):
        raise AppError("SESSION_NOT_FOUND", "Session was not found.", 404)
    return session


def require_interactive_session(db: Session, session: SessionModel) -> None:
    if db.scalar(select(VideoJobModel.id).where(VideoJobModel.session_id == session.id)):
        raise AppError("VIDEO_JOB_MANAGED", "Backend processes this video.", 409)


def session_to_response(session: SessionModel) -> SessionResponse:
    return SessionResponse(
        session_id=session.id,
        source=session.source,
        mode=session.mode,
        status=session.status,
        model_version=session.model_version,
        model_id=session.model_id,
        target_actions=session.target_actions,
        frame_interval_ms=session.frame_interval_ms,
        is_demo=session.mode == SessionMode.DEMO,
        created_at=session.created_at,
        started_at=session.started_at,
        ended_at=session.ended_at,
        last_frame_index=session.last_frame_index,
        demo_cursor=session.demo_cursor,
        finalization_pending=session.finalization_pending,
    )


def prediction_to_response(prediction: PredictionModel) -> PredictionResponse:
    return PredictionResponse(
        prediction_id=prediction.id,
        session_id=prediction.session_id,
        frame_index=prediction.frame_index,
        timestamp_ms=prediction.timestamp_ms,
        action_id=prediction.action_id,
        action_label=prediction.action_label,
        confidence=prediction.confidence,
        decision=prediction.decision,
        message=prediction.message,
        previous_prediction_id=prediction.previous_prediction_id,
        model_version=prediction.model_version,
        inference_time_ms=prediction.inference_time_ms,
        is_demo=prediction.is_demo,
        created_at=prediction.created_at,
    )


@router.post("/api/v1/sessions", response_model=SessionResponse)
async def create_session(
    payload: SessionCreateRequest,
    db: Session = Depends(get_db),
    ai: AIServiceClient = Depends(get_ai_client),
    user_id: str | None = Depends(current_user),
) -> SessionResponse:
    if payload.target_actions is not None and (
        payload.model_id != "causal_edge_live"
        or len(set(payload.target_actions)) != len(payload.target_actions)
        or any(action not in EDGE_ACTIONS for action in payload.target_actions)
    ):
        raise AppError("INVALID_TARGET_ACTIONS", "Danh sách hành động Edge không hợp lệ.", 422)
    if payload.mode == SessionMode.DEMO:
        validate_session_request(payload, False)
        if payload.scenario_id not in DEMO_SCENARIOS:
            raise AppError("INVALID_SCENARIO", "Demo scenario is not available.", 422)
        return session_to_response(SessionRepository(db).create(payload, DEMO_MODEL_VERSION, user_id))

    if payload.model_id:
        if payload.model_id not in SELECTABLE_MODEL_IDS:
            raise AppError("UNKNOWN_MODEL", "Selected model is not in the catalog.", 422)
        catalog = await ai.get_models()
        selected = next((item for item in catalog.items if item.model_id == payload.model_id), None)
        if selected is None:
            raise AppError("UNKNOWN_MODEL", "Selected model is not in the catalog.", 422)
        if not selected.available:
            raise AppError("MODEL_NOT_INSTALLED", "Selected model files are missing.", 503)
        validate_session_request(payload, selected.streaming_ready)
        initial_version = payload.model_id
    else:
        model_info = await ai.get_model_info()
        if model_info.model_version.startswith("pbl6:"):
            raise AppError("UNKNOWN_MODEL", "Selected model is not in the catalog.", 422)
        validate_session_request(payload, SessionMode.LIVE in model_info.supported_modes)
        initial_version = model_info.model_version
    repo = SessionRepository(db)
    session = repo.create(payload, initial_version, user_id)
    try:
        created = await ai.create_session(session.id, payload.mode, payload.scenario_id, payload.model_id)
    except AppError:
        repo.update_status(session, SessionStatus.FAILED)
        raise
    session.model_version = created["model_version"]
    session.model_id = created.get("model_id") or payload.model_id
    session.frame_interval_ms = created.get("frame_interval_ms", 500)
    db.add(session)
    db.commit()
    return session_to_response(session)


@router.get("/api/v1/sessions", response_model=SessionListResponse)
async def list_sessions(
    status: SessionStatus | None = None,
    mode: SessionMode | None = None,
    model_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user_id: str | None = Depends(current_user),
) -> SessionListResponse:
    items, total = SessionRepository(db).list(status, mode, limit, offset, model_id, user_id)
    return SessionListResponse(
        items=[session_to_response(item) for item in items], total=total, limit=limit, offset=offset
    )


@router.get("/api/v1/sessions/{session_id}", response_model=SessionResponse)
async def get_session(session_id: str, db: Session = Depends(get_db), user_id: str | None = Depends(current_user)) -> SessionResponse:
    session = owned_session(db, session_id, user_id)
    return session_to_response(session)


@router.post("/api/v1/sessions/{session_id}/advance", response_model=CaptionEventResponse)
async def advance_demo(
    session_id: str,
    payload: AdvanceDemoRequest,
    db: Session = Depends(get_db),
    user_id: str | None = Depends(current_user),
) -> CaptionEventResponse:
    session = owned_session(db, session_id, user_id)
    return advance_local_demo(db, session, payload.expected_cursor)


@router.post("/api/v1/sessions/{session_id}/frames", response_model=PredictionResponse)
async def infer_frame(
    session_id: str,
    frame_index: int = Form(..., ge=0),
    timestamp_ms: int = Form(..., ge=0),
    frame: UploadFile = File(...),
    db: Session = Depends(get_db),
    ai: AIServiceClient = Depends(get_ai_client),
    settings: Settings = Depends(get_settings),
    user_id: str | None = Depends(current_user),
) -> PredictionResponse:
    session_repo = SessionRepository(db)
    session = owned_session(db, session_id, user_id)
    require_interactive_session(db, session)
    if session.status != SessionStatus.ACTIVE:
        raise AppError("SESSION_NOT_ACTIVE", "Session is not active.", 409)
    if session.mode != SessionMode.LIVE:
        raise AppError("INVALID_SESSION_MODE", "Only LIVE sessions accept frames.", 409)
    payload = await frame.read()
    validate_upload(frame.content_type, len(payload), settings.max_frame_size_mb)
    if session.last_frame_index is not None and frame_index <= session.last_frame_index:
        raise AppError("FRAME_OUT_OF_ORDER", "Frame index must increase.", 409)
    prediction = await ai.infer_frame(
        session_id,
        payload,
        frame.filename or "frame",
        frame.content_type or "application/octet-stream",
        frame_index,
        timestamp_ms,
    )
    record = PredictionRepository(db).create_from_response(prediction)
    session_repo.update_last_frame(session, prediction.frame_index)
    return prediction_to_response(record)


@router.post("/api/v1/sessions/{session_id}/pause", response_model=SessionResponse)
async def pause_session(
    session_id: str,
    db: Session = Depends(get_db),
    ai: AIServiceClient = Depends(get_ai_client),
    user_id: str | None = Depends(current_user),
) -> SessionResponse:
    repo = SessionRepository(db)
    session = owned_session(db, session_id, user_id)
    require_interactive_session(db, session)
    if session.status != SessionStatus.ACTIVE:
        raise AppError("INVALID_STATE_TRANSITION", "Only ACTIVE sessions can be paused.", 409)
    if session.mode != SessionMode.DEMO:
        await ai.pause_session(session_id)
    return session_to_response(repo.update_status(session, SessionStatus.PAUSED))


@router.post("/api/v1/sessions/{session_id}/resume", response_model=SessionResponse)
async def resume_session(
    session_id: str,
    db: Session = Depends(get_db),
    ai: AIServiceClient = Depends(get_ai_client),
    user_id: str | None = Depends(current_user),
) -> SessionResponse:
    repo = SessionRepository(db)
    session = owned_session(db, session_id, user_id)
    require_interactive_session(db, session)
    if session.status != SessionStatus.PAUSED:
        raise AppError("INVALID_STATE_TRANSITION", "Only PAUSED sessions can be resumed.", 409)
    if session.mode != SessionMode.DEMO:
        await ai.resume_session(session_id)
    return session_to_response(repo.update_status(session, SessionStatus.ACTIVE))


@router.delete("/api/v1/sessions/{session_id}", response_model=CompletionResponse)
async def delete_session(
    session_id: str,
    db: Session = Depends(get_db),
    ai: AIServiceClient = Depends(get_ai_client),
    user_id: str | None = Depends(current_user),
) -> CompletionResponse:
    repo = SessionRepository(db)
    session = owned_session(db, session_id, user_id)
    require_interactive_session(db, session)
    if session.mode == SessionMode.DEMO:
        if session.status != SessionStatus.COMPLETED:
            repo.update_status(session, SessionStatus.COMPLETED)
        return CompletionResponse(session_id=session_id, message="Session completed.")
    if session.status == SessionStatus.COMPLETED and not session.finalization_pending:
        return CompletionResponse(session_id=session_id, message="Session completed.")
    if not session.finalization_pending:
        session.finalization_pending = True
        repo.update_status(session, SessionStatus.COMPLETED)
    try:
        await finalize_live_session(db, session, ai)
    except AppError as exc:
        if exc.code == "SESSION_NOT_FOUND":
            session.finalization_pending = False
            repo.update_status(session, SessionStatus.FAILED)
            raise AppError("AI_FINALIZATION_LOST", "AI session ended before its final events could be retrieved.", 502) from exc
        logger.warning("AI finalization pending for session %s: %s", session_id, exc.code)
        return CompletionResponse(completed=False, session_id=session_id,
                                  message="Session stopped; final AI events are pending.", finalization_pending=True)
    return CompletionResponse(session_id=session_id, message="Session completed.")


@router.get("/api/v1/sessions/{session_id}/predictions", response_model=PredictionListResponse)
async def list_predictions(
    session_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user_id: str | None = Depends(current_user),
) -> PredictionListResponse:
    owned_session(db, session_id, user_id)
    items, total = PredictionRepository(db).list_for_session(session_id, limit, offset)
    return PredictionListResponse(
        items=[prediction_to_response(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/api/v1/sessions/{session_id}/caption-events", response_model=CaptionEventListResponse)
async def list_caption_events(
    session_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user_id: str | None = Depends(current_user),
) -> CaptionEventListResponse:
    owned_session(db, session_id, user_id)
    query = select(CaptionEventModel).where(CaptionEventModel.session_id == session_id)
    total = (
        db.scalar(
            select(func.count())
            .select_from(CaptionEventModel)
            .where(CaptionEventModel.session_id == session_id)
        )
        or 0
    )
    events = db.scalars(
        query.order_by(CaptionEventModel.event_index).limit(limit).offset(offset)
    ).all()
    return CaptionEventListResponse(
        items=[event_response(item) for item in events], total=total, limit=limit, offset=offset
    )


@router.get("/api/v1/sessions/{session_id}/captions", response_model=CaptionListResponse)
async def list_captions(session_id: str, db: Session = Depends(get_db), user_id: str | None = Depends(current_user)) -> CaptionListResponse:
    owned_session(db, session_id, user_id)
    items = db.scalars(
        select(CaptionModel)
        .where(CaptionModel.session_id == session_id)
        .order_by(CaptionModel.created_at, CaptionModel.id)
    ).all()
    return CaptionListResponse(
        items=[
            CaptionResponse(
                caption_id=item.id,
                session_id=item.session_id,
                current_text=item.current_text,
                version=item.version,
                status=item.status,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
            for item in items
        ]
    )


@router.get("/api/v1/models/current", response_model=ModelInfoResponse)
async def current_model(ai: AIServiceClient = Depends(get_ai_client)) -> ModelInfoResponse:
    return await ai.get_model_info()


@router.get("/api/v1/models", response_model=ModelCatalogResponse)
async def available_models(ai: AIServiceClient = Depends(get_ai_client)) -> ModelCatalogResponse:
    catalog = await ai.get_models()
    catalog.items = [model for model in catalog.items if model.model_id in SELECTABLE_MODEL_IDS]
    for model in catalog.items:
        model.latency_benchmark = MODEL_LATENCY_BENCHMARKS.get(model.model_id)
    return catalog


@router.get("/api/v1/system/status", response_model=SystemStatusResponse)
async def system_status(
    db: Session = Depends(get_db),
    ai: AIServiceClient = Depends(get_ai_client),
) -> SystemStatusResponse:
    ai_online = await ai.health_check()
    ai_status = await ai.system_status() if ai_online else {"status": "OFFLINE"}
    active_sessions = SessionRepository(db).list(SessionStatus.ACTIVE, None, 1, 0)[1]
    return SystemStatusResponse(
        backend={"status": "ONLINE"},
        ai_service=ai_status,
        active_sessions=active_sessions,
    )


@router.get("/healthz", response_model=HealthResponse)
async def healthz() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/readyz", response_model=BackendReadinessResponse)
async def readyz(
    db: Session = Depends(get_db), ai: AIServiceClient = Depends(get_ai_client)
) -> BackendReadinessResponse:
    db.execute(select(1))
    ai_online = await ai.health_check()
    return BackendReadinessResponse(
        status="ready",
        backend="ONLINE",
        ai_service="ONLINE" if ai_online else "OFFLINE",
    )
