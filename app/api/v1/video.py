import asyncio
import shutil
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.routes import SELECTABLE_MODEL_IDS, get_ai_client, owned_session
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.database.session import get_db
from app.models.session import SessionModel
from app.models.video_analysis import (
    ActionEventModel,
    AnalysisWindowModel,
    EvidenceImageModel,
    ProvisionalCaptionModel,
    VideoJobModel,
)
from app.schemas.contracts import SessionMode, SessionSource, SessionStatus, ensure_utc
from app.services.ai_client import AIServiceClient
from app.services.analysis_windows import WINDOW_MS
from app.services.auth import current_user
from app.services.edge_actions import EDGE_ACTIONS
from app.services.video_media import CHUNK_BYTES, MAX_BYTES, read_evidence, video_path
from app.services.video_worker import RETENTION

router = APIRouter(prefix="/api/v1")


class VideoRequest(BaseModel):
    model_id: str
    total_bytes: int = Field(gt=0, le=MAX_BYTES)
    target_actions: list[str] | None = Field(default=None, max_length=len(EDGE_ACTIONS))


@router.get("/video-actions")
def list_video_actions():
    return {"items": [{"id": action_id, "name": name} for action_id, name in EDGE_ACTIONS.items()]}


def job_data(job: VideoJobModel) -> dict:
    return {
        "id": job.id,
        "session_id": job.session_id,
        "status": job.status,
        "total_bytes": job.total_bytes,
        "uploaded_bytes": job.uploaded_bytes,
        "duration_ms": job.duration_ms,
        "target_actions": job.target_actions,
        "progress_ms": job.progress_ms,
        "error": job.error_message,
        "can_retry": bool(
            job.status == "FAILED"
            and job.temp_file_key
            and job.total_bytes
            and job.total_bytes == job.uploaded_bytes
        ),
        "file_deleted_at": (
            ensure_utc(job.file_deleted_at) if job.file_deleted_at is not None else None
        ),
    }


def owned_job(db: Session, job_id: str, owner: str | None, *, lock: bool = False) -> VideoJobModel:
    query = select(VideoJobModel).join(SessionModel).where(VideoJobModel.id == job_id)
    if owner is not None:
        query = query.where(SessionModel.owner_id == owner)
    if lock:
        query = query.with_for_update(of=VideoJobModel)
    job = db.scalar(query)
    if job is None:
        raise AppError("VIDEO_JOB_NOT_FOUND", "Không tìm thấy phiên video.", 404)
    return job


@router.post("/video-jobs", status_code=201)
async def create_video_job(
    payload: VideoRequest,
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
    ai: AIServiceClient = Depends(get_ai_client),
    settings: Settings = Depends(get_settings),
):
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "cwebp")):
        raise AppError(
            "VIDEO_DECODER_UNAVAILABLE", "Backend cần FFmpeg và cwebp để phân tích video.", 503
        )
    if payload.model_id not in SELECTABLE_MODEL_IDS:
        raise AppError("UNKNOWN_MODEL", "Mô hình không có trong danh sách.", 422)
    if payload.target_actions is not None and (
        payload.model_id != "causal_edge_live"
        or len(set(payload.target_actions)) != len(payload.target_actions)
        or any(action not in EDGE_ACTIONS for action in payload.target_actions)
    ):
        raise AppError("INVALID_TARGET_ACTIONS", "Danh sách hành động Edge không hợp lệ.", 422)
    catalog = await ai.get_models()
    if not any(
        item.model_id == payload.model_id and item.available and item.streaming_ready
        for item in catalog.items
    ):
        raise AppError("MODEL_NOT_AVAILABLE", "Mô hình chưa sẵn sàng.", 409)
    now = datetime.now(UTC)
    session = SessionModel(
        id=str(uuid4()),
        owner_id=owner,
        source=SessionSource.VIDEO,
        mode=SessionMode.LIVE,
        status=SessionStatus.CREATED,
        model_id=payload.model_id,
        model_version=payload.model_id,
        created_at=now,
    )
    job_id = str(uuid4())
    upload_dir = video_path(settings, job_id).parent
    upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if shutil.disk_usage(upload_dir).free < payload.total_bytes + MAX_BYTES:
        raise AppError("VIDEO_STORAGE_FULL", "Không đủ dung lượng cho video tạm.", 507)
    job = VideoJobModel(
        id=job_id,
        session_id=session.id,
        total_bytes=payload.total_bytes,
        target_actions=payload.target_actions or None,
        temp_file_key=job_id,
        cleanup_after=now + RETENTION,
    )
    db.add(session)
    db.flush()
    db.add(job)
    db.commit()
    return job_data(job)


@router.put("/video-jobs/{job_id}/chunk")
async def upload_video_chunk(
    job_id: str,
    request: Request,
    offset: int = Query(ge=0),
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
    settings: Settings = Depends(get_settings),
):
    chunk = bytearray()
    async for data in request.stream():
        if len(chunk) + len(data) > CHUNK_BYTES:
            raise AppError("CHUNK_TOO_LARGE", "Mỗi phần tải lên phải từ 8 MiB trở xuống.", 413)
        chunk.extend(data)
    if not chunk:
        raise AppError("EMPTY_CHUNK", "Phần tải lên không có dữ liệu.", 422)
    job = owned_job(db, job_id, owner, lock=True)
    end = offset + len(chunk)
    if job.status != "UPLOADING" or job.temp_file_key is None:
        raise AppError("UPLOAD_CLOSED", "Phiên này đã ngừng nhận dữ liệu.", 409)
    if end <= job.uploaded_bytes:
        return job_data(job)  # A successful chunk whose HTTP response was lost.
    if offset != job.uploaded_bytes or end > job.total_bytes:
        raise AppError("INVALID_UPLOAD_OFFSET", "Vị trí phần tải lên không hợp lệ.", 409)
    path = video_path(settings, job.temp_file_key)
    if shutil.disk_usage(path.parent).free < len(chunk) + CHUNK_BYTES:
        raise AppError("VIDEO_STORAGE_FULL", "Không đủ dung lượng cho video tạm.", 507)
    with path.open("r+b" if path.exists() else "wb") as handle:
        handle.seek(offset)
        handle.write(chunk)
        handle.truncate(end)
    job.uploaded_bytes = end
    job.cleanup_after = datetime.now(UTC) + RETENTION
    db.commit()
    return job_data(job)


@router.post("/video-jobs/{job_id}/queue")
def queue_video(
    job_id: str,
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
    settings: Settings = Depends(get_settings),
):
    job = owned_job(db, job_id, owner, lock=True)
    if job.status == "UPLOADING":
        path = video_path(settings, job.temp_file_key)
        if (
            not job.total_bytes
            or job.uploaded_bytes != job.total_bytes
            or (not path.exists() or path.stat().st_size != job.total_bytes)
        ):
            raise AppError("UPLOAD_INCOMPLETE", "Video chưa tải lên đầy đủ.", 409)
        job.status = "QUEUED"
        job.cleanup_after = datetime.now(UTC) + RETENTION
        db.commit()
    return job_data(job)


@router.get("/video-jobs/{job_id}")
def get_video_job(
    job_id: str,
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
):
    return job_data(owned_job(db, job_id, owner))


def _load_window_actions(
    db: Session, session_id: str, windows: list[AnalysisWindowModel]
) -> tuple[dict[str, dict], dict[int, list[str]]]:
    actions: dict[str, dict] = {}
    ids_by_window: dict[int, list[str]] = {window.window_index: [] for window in windows}
    if not windows:
        return actions, ids_by_window
    rows = db.scalars(
        select(ActionEventModel)
        .where(
            ActionEventModel.session_id == session_id,
            ActionEventModel.start_ms < windows[-1].end_ms,
        )
        .order_by(ActionEventModel.start_ms, ActionEventModel.id)
    )
    for action in rows:
        first = action.start_ms // WINDOW_MS
        last = min(windows[-1].window_index, max(action.start_ms, action.end_ms - 1) // WINDOW_MS)
        for index in range(first, last + 1):
            if index in ids_by_window:
                ids_by_window[index].append(action.id)
        actions[action.id] = {
            "id": action.id,
            "caption": action.caption,
            "start_ms": action.start_ms,
            "end_ms": action.end_ms,
            "track_id": action.track_id,
            "action_label": action.action_label,
            "live_action_label": action.live_action_label,
            "action_conf": action.action_conf,
            "images": [],
        }
    images = db.scalars(
        select(EvidenceImageModel)
        .join(ActionEventModel)
        .where(ActionEventModel.session_id == session_id)
        .order_by(EvidenceImageModel.frame_timestamp_ms)
    )
    for image in images:
        if image.action_event_id in actions:
            actions[image.action_event_id]["images"].append(
                {"id": image.id, "timestamp_ms": image.frame_timestamp_ms}
            )
    return actions, ids_by_window


@router.get("/sessions/{session_id}/analysis-windows")
def get_windows(
    session_id: str,
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
) -> dict:
    session = owned_session(db, session_id, owner)
    job = db.scalar(select(VideoJobModel).where(VideoJobModel.session_id == session.id))
    provisional = (
        []
        if not job or job.status == "COMPLETED"
        else [
            {
                "id": event.id,
                "at_ms": event.at_ms,
                "caption": event.caption,
                "track_id": event.track_id,
            }
            for event in db.scalars(
                select(ProvisionalCaptionModel)
                .where(ProvisionalCaptionModel.session_id == session.id)
                .order_by(ProvisionalCaptionModel.at_ms, ProvisionalCaptionModel.id)
            )
        ]
    )
    windows = list(
        db.scalars(
            select(AnalysisWindowModel)
            .where(AnalysisWindowModel.session_id == session.id)
            .order_by(AnalysisWindowModel.window_index)
        ).all()
    )
    # Batch reads by session so a long action costs no extra queries per window.
    actions, ids_by_window = _load_window_actions(db, session.id, windows)
    items = [
        {
            "id": window.id,
            "start_ms": window.start_ms,
            "end_ms": window.end_ms,
            "status": window.status,
            "summary_text": window.summary_text,
            "summary_people": window.summary_people,
            "review_status": window.review_status,
            "review_text": window.review_text,
            "review_changed": window.review_changed,
            "action_ids": ids_by_window[window.window_index],
        }
        for window in windows
    ]
    return {
        "job": job_data(job) if job else None,
        "items": items,
        "actions": actions,
        "provisional": provisional,
    }


@router.get("/sessions/{session_id}/evidence/{image_id}")
async def get_image(
    session_id: str,
    image_id: str,
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
    settings: Settings = Depends(get_settings),
):
    owned_session(db, session_id, owner)
    image = db.scalar(
        select(EvidenceImageModel)
        .join(ActionEventModel)
        .where(
            EvidenceImageModel.id == image_id,
            ActionEventModel.session_id == session_id,
        )
    )
    if not image:
        raise AppError("EVIDENCE_NOT_FOUND", "Không tìm thấy ảnh minh chứng.", 404)
    try:
        content = await asyncio.to_thread(read_evidence, settings, image.object_key)
    except FileNotFoundError as exc:
        raise AppError("EVIDENCE_NOT_FOUND", "Không tìm thấy ảnh minh chứng.", 404) from exc
    return Response(
        content, media_type="image/webp", headers={"Cache-Control": "private, no-store"}
    )


@router.post("/video-jobs/{job_id}/retry", status_code=201)
def retry_video(
    job_id: str,
    db: Session = Depends(get_db),
    owner: str | None = Depends(current_user),
    settings: Settings = Depends(get_settings),
):
    previous = owned_job(db, job_id, owner, lock=True)
    key = previous.temp_file_key
    if (
        previous.status != "FAILED"
        or not key
        or not previous.total_bytes
        or previous.total_bytes != previous.uploaded_bytes
        or not video_path(settings, key).is_file()
    ):
        raise AppError("RETRY_UNAVAILABLE", "Video tạm không còn để thử lại.", 409)
    previous_session = db.get(SessionModel, previous.session_id)
    now = datetime.now(UTC)
    session = SessionModel(
        id=str(uuid4()),
        owner_id=previous_session.owner_id,
        source=SessionSource.VIDEO,
        mode=SessionMode.LIVE,
        status=SessionStatus.CREATED,
        model_id=previous_session.model_id,
        model_version=previous_session.model_version,
        created_at=now,
    )
    job = VideoJobModel(
        id=str(uuid4()),
        session_id=session.id,
        total_bytes=previous.total_bytes,
        uploaded_bytes=previous.uploaded_bytes,
        target_actions=previous.target_actions,
        status="QUEUED",
        temp_file_key=key,
        cleanup_after=now + RETENTION,
    )
    # Transfer the file reference to the new attempt in the same transaction.
    previous.temp_file_key = None
    db.add(session)
    db.flush()
    db.add(job)
    db.commit()
    return job_data(job)
