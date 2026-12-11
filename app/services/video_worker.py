import asyncio
import base64
import logging
from bisect import bisect_left
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import delete, select, update

from app.core.config import Settings
from app.core.errors import AppError
from app.database.session import SessionLocal
from app.models.session import SessionModel
from app.models.video_analysis import (
    ActionEventModel,
    EvidenceImageModel,
    ProvisionalCaptionModel,
    VideoJobModel,
)
from app.schemas.contracts import SessionMode, SessionStatus
from app.schemas.streaming import (
    AnalysisEventMessage,
    CaptionMessage,
    FlushMessage,
    FrameMessage,
    ObservationMessage,
    SegmentBatchMessage,
    StreamErrorMessage,
    parse_stream_response,
)
from app.services.ai_client import AIServiceClient
from app.services.ai_stream import AIStreamClient
from app.services.analysis_windows import close_windows, store_action, store_provisional_caption
from app.services.edge_actions import edge_image_allowed
from app.services.video_media import (
    MAX_DURATION_MS,
    Box,
    jpeg_frames,
    sampled_frames,
    video_duration,
    video_path,
    write_webp,
)

logger = logging.getLogger(__name__)
RETENTION = timedelta(hours=24)


def set_state(job_id: str, status: str, error: str | None = None) -> None:
    with SessionLocal.begin() as db:
        job = db.get(VideoJobModel, job_id)
        session = db.get(SessionModel, job.session_id)
        job.status = status
        job.error_message = error
        now = datetime.now(UTC)
        if status == "QUEUED":
            session.status = SessionStatus.CREATED
        elif status == "FAILED":
            job.cleanup_after = now + RETENTION
            session.status = SessionStatus.FAILED
            session.ended_at = now
        elif status == "COMPLETED":
            job.cleanup_after = now
            session.status = SessionStatus.COMPLETED
            session.ended_at = now
            db.execute(delete(ProvisionalCaptionModel).where(
                ProvisionalCaptionModel.session_id == session.id
            ))


def cleanup_uploads(settings: Settings) -> None:
    now = datetime.now(UTC)
    with SessionLocal.begin() as db:
        jobs = db.scalars(
            select(VideoJobModel)
            .where(
                VideoJobModel.cleanup_after <= now,
                VideoJobModel.temp_file_key.is_not(None),
                VideoJobModel.status.in_(["UPLOADING", "QUEUED", "COMPLETED", "FAILED"]),
            )
            .with_for_update()
        ).all()
        for job in jobs:
            try:
                video_path(settings, job.temp_file_key).unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not remove temporary video %s", job.id)
                continue
            job.temp_file_key = None
            job.file_deleted_at = now
            if job.status in ("UPLOADING", "QUEUED"):
                job.status = "FAILED"
                job.error_message = "Phiên đã hết thời gian chờ."
                session = db.get(SessionModel, job.session_id)
                session.status = SessionStatus.FAILED
                session.ended_at = now


def claim_job() -> str | None:
    with SessionLocal.begin() as db:
        candidate = db.scalar(
            select(VideoJobModel.id)
            .where(
                VideoJobModel.status == "QUEUED",
            )
            .order_by(VideoJobModel.created_at)
            .limit(1)
        )
        if (
            candidate
            and db.execute(
                update(VideoJobModel)
                .where(
                    VideoJobModel.id == candidate,
                    VideoJobModel.status == "QUEUED",
                )
                .values(status="PROCESSING")
            ).rowcount
        ):
            return candidate
    return None


async def read_ai_response(socket, message):
    await socket.send(message.model_dump_json())
    observations, events = [], []
    async with asyncio.timeout(90):
        while True:
            response = parse_stream_response(await socket.recv())
            if isinstance(response, StreamErrorMessage):
                raise AppError(response.code, response.message, 502)
            if response.stream_id != message.stream_id:
                raise ValueError("AI response belongs to another session.")
            if not isinstance(response, CaptionMessage) and (
                response.frame_index != message.frame_index
                or response.timestamp_ms != message.timestamp_ms
            ):
                raise ValueError("AI response belongs to another frame.")
            if isinstance(response, ObservationMessage):
                observations.append(response)
                if response.caption:
                    events.append(response.caption)
                continue
            if isinstance(response, AnalysisEventMessage):
                events.append(response)
                continue
            if isinstance(response, SegmentBatchMessage):
                events.extend(response.segments)
            elif isinstance(response, CaptionMessage):
                events.append(response)
            if any(event.end_ms > message.timestamp_ms for event in events):
                raise ValueError("AI event is outside the processed video timeline.")
            return observations, events


def save_results(job_id: str, session_id: str, frame_index: int, at: int, events, *, final=False):
    with SessionLocal.begin() as db:
        session = db.get(SessionModel, session_id)
        for event in events:
            if event.stream_id != session.id or event.model_id != session.model_version:
                raise ValueError("AI event does not match this session and model.")
            if isinstance(event, AnalysisEventMessage):
                store_provisional_caption(db, session_id, event)
            store_action(db, session_id, event)
        close_windows(db, session_id, at, final=final)
        db.get(VideoJobModel, job_id).progress_ms = at
        session.last_frame_index = frame_index


async def write_evidence(
    settings: Settings, path: Path, session_id: str, interval: int, last_index: int, tracks
):
    targets = defaultdict(list)
    with SessionLocal() as db:
        session = db.get(SessionModel, session_id)
        job = db.scalar(select(VideoJobModel).where(VideoJobModel.session_id == session_id))
        is_edge = session.model_id == "causal_edge_live"
        for action in db.scalars(
            select(ActionEventModel).where(ActionEventModel.session_id == session_id)
        ):
            if is_edge and not edge_image_allowed(action.action_label, job.target_actions if job else None):
                continue
            middle_ms = (action.start_ms + action.end_ms) // 2
            box = None
            index = min(last_index, (middle_ms + interval // 2) // interval)
            if action.track_id:
                samples = tracks.get((action.track_id, action.track_generation), [])
                at = bisect_left(samples, middle_ms, key=lambda item: item[0])
                candidates = [
                    sample
                    for sample in samples[max(0, at - 1) : at + 1]
                    if action.start_ms <= sample[0] <= action.end_ms
                ]
                if candidates:
                    timestamp, box = min(candidates, key=lambda sample: abs(sample[0] - middle_ms))
                    index = timestamp // interval
            if is_edge and box is None:
                continue
            targets[index].append((action.id, box))
    if not targets:
        return
    last_target = max(targets)
    async with sampled_frames(path, interval, limit=last_target + 1) as reader:
        index = 0
        async for frame in jpeg_frames(reader):
            for action_id, box in targets.get(index, []):
                key = f"{session_id}/{action_id}-1.webp"
                size = await write_webp(settings, key, frame, box)
                with SessionLocal.begin() as db:
                    db.merge(
                        EvidenceImageModel(
                            id=str(uuid5(NAMESPACE_URL, key)),
                            action_event_id=action_id,
                            slot=1,
                            object_key=key,
                            frame_timestamp_ms=index * interval,
                            size_bytes=size,
                        )
                    )
            index += 1
        if index <= last_target:
            raise ValueError("Video kết thúc trước khung hình minh chứng.")


async def process_job(settings: Settings, job_id: str) -> None:
    ai = AIServiceClient(settings)
    with SessionLocal() as db:
        job = db.get(VideoJobModel, job_id)
        session = db.get(SessionModel, job.session_id)
        session_id, model_id = session.id, session.model_id
        path = video_path(settings, job.temp_file_key)
    upstream_open = False
    try:
        duration = await video_duration(path)
        try:
            created = await ai.create_session(
                session_id, SessionMode.LIVE, None, model_id, exclusive=True
            )
        except AppError as exc:
            if exc.code in {"MODEL_BUSY", "MAX_SESSIONS_REACHED", "AI_SERVICE_UNAVAILABLE"}:
                set_state(job_id, "QUEUED")
                return
            raise
        upstream_open = True
        interval = int(created["frame_interval_ms"])
        if not 50 <= interval <= 60_000:
            raise ValueError("Khoảng lấy mẫu từ AI không hợp lệ.")
        with SessionLocal.begin() as db:
            session = db.get(SessionModel, session_id)
            session.status = SessionStatus.ACTIVE
            session.started_at = datetime.now(UTC)
            session.ended_at = None
            session.model_version = created["model_version"]
            session.frame_interval_ms = interval
            db.get(VideoJobModel, job_id).duration_ms = duration
        tracks: dict[tuple[str, int | None], list[tuple[int, Box]]] = defaultdict(list)
        index = 0
        async with AIStreamClient(settings).connect(session_id) as socket:
            async with sampled_frames(
                path, interval, limit=(duration + interval - 1) // interval
            ) as reader:
                async for frame in jpeg_frames(reader):
                    timestamp = index * interval
                    if timestamp > MAX_DURATION_MS:
                        raise ValueError("Video vượt giới hạn thời lượng.")
                    observations, events = await read_ai_response(
                        socket,
                        FrameMessage(
                            stream_id=session_id,
                            frame_index=index,
                            timestamp_ms=timestamp,
                            image_b64=base64.b64encode(frame).decode("ascii"),
                        ),
                    )
                    for observation in observations:
                        for person in observation.persons:
                            if person.bbox_timestamp_ms == timestamp:
                                sample = (timestamp, person.bbox)
                                tracks[(person.track_id, person.generation)].append(sample)
                                tracks[(person.track_id, None)].append(sample)
                    if events or index == 0 or timestamp // 1000 != (timestamp - interval) // 1000:
                        save_results(job_id, session_id, index, timestamp, events)
                    index += 1
            if not index:
                raise ValueError("Không tìm thấy khung hình trong video.")
            _, events = await read_ai_response(
                socket,
                FlushMessage(
                    type="flush",
                    stream_id=session_id,
                    frame_index=index,
                    timestamp_ms=duration,
                ),
            )
            save_results(job_id, session_id, index - 1, duration, events, final=True)
        completed = await ai.delete_session(session_id)
        upstream_open = False
        final_events = [
            AnalysisEventMessage.model_validate(item)
            for item in completed.get("analysis_events", [])
        ]
        save_results(job_id, session_id, index - 1, duration, final_events, final=True)
        await write_evidence(settings, path, session_id, interval, index - 1, tracks)
        set_state(job_id, "COMPLETED")
    except asyncio.CancelledError:
        set_state(job_id, "FAILED", "Backend đã dừng giữa phiên. Bạn có thể thử lại.")
        raise
    except Exception as exc:
        logger.exception("Video job %s failed", job_id)
        message = (
            exc.message
            if isinstance(exc, AppError)
            else "Không thể phân tích video hoặc lưu minh chứng."
        )
        set_state(job_id, "FAILED", message)
    finally:
        if upstream_open:
            try:
                await ai.delete_session(session_id)
            except Exception:
                logger.exception("Could not release AI session %s", session_id)


async def video_worker(settings: Settings) -> None:
    recovered = False
    while True:
        try:
            if not recovered:
                # The local deployment runs a single Backend worker.
                with SessionLocal() as db:
                    interrupted = db.execute(
                        select(VideoJobModel.id, VideoJobModel.session_id).where(
                            VideoJobModel.status == "PROCESSING",
                        )
                    ).all()
                for job_id, session_id in interrupted:
                    try:
                        await AIServiceClient(settings).delete_session(session_id)
                    except AppError as exc:
                        if exc.code != "SESSION_NOT_FOUND":
                            raise
                    set_state(
                        job_id, "FAILED", "Backend đã khởi động lại giữa phiên. Bạn có thể thử lại."
                    )
                recovered = True
            cleanup_uploads(settings)
            job_id = claim_job()
            if job_id:
                await process_job(settings, job_id)
                cleanup_uploads(settings)
        except Exception:
            logger.exception("Video worker iteration failed")
        await asyncio.sleep(2)
