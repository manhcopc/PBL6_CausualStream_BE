import json
import math
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.models.caption import CaptionEventModel, CaptionModel
from app.models.session import SessionModel
from app.schemas.streaming import AnalysisEventMessage, CaptionMessage, SegmentBatchMessage
from app.services.analysis_windows import store_action, store_scene_summary, store_window_review


def persist_analysis_event(db: Session, session: SessionModel, message: AnalysisEventMessage) -> None:
    existing = db.get(CaptionEventModel, message.event_id)
    if existing is not None:
        if existing.session_id != session.id:
            raise ValueError("Analysis event belongs to another session.")
        return
    now = datetime.now(UTC)
    def valid_latency(value: object) -> float | None:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value) if math.isfinite(value) and value >= 0 else None
        return None

    is_step = message.event_type == "micro_step"
    inference_ms = valid_latency(message.payload.get("model_latency_ms")) if is_step else None
    step_ms = valid_latency(message.payload.get("latency_ms")) if is_step else None
    caption = CaptionModel(
        id=message.event_id, session_id=session.id, current_text=message.caption,
        version=1, status="VISIBLE" if message.caption else "PENDING",
        created_at=now, updated_at=now,
    )
    db.add(caption)
    db.flush()
    event = CaptionEventModel(
        id=message.event_id, session_id=session.id, caption_id=message.event_id,
        event_index=session.last_event_index + 1, timestamp_ms=message.end_ms,
        decision="EMIT" if message.caption else "WAIT", text=message.caption,
        caption_version=1, previous_event_id=None, model_version=message.model_id,
        is_demo=False, start_ms=message.start_ms, end_ms=message.end_ms,
        model_id=message.model_id, inference_ms=inference_ms, processing_delay_ms=step_ms,
        is_mock=False, event_type=message.event_type,
        event_payload=json.dumps(message.payload, ensure_ascii=False), created_at=now,
    )
    db.add(event)
    store_scene_summary(db, session.id, message)
    store_window_review(db, session.id, message)
    store_action(db, session.id, message)
    session.last_event_index = event.event_index
    db.add(session)
    db.commit()


def persist_caption_event(
    db: Session,
    session: SessionModel,
    frame_index: int,
    message: CaptionMessage,
) -> CaptionEventModel:
    event = _append_caption_event(db, session, message)
    session.last_frame_index = max(frame_index, session.last_frame_index or 0)
    db.commit()
    db.refresh(event)
    return event


def persist_segment_batch(db: Session, session: SessionModel, batch: SegmentBatchMessage) -> None:
    for segment in batch.segments:
        _append_caption_event(db, session, segment)
    session.last_frame_index = max(batch.frame_index, session.last_frame_index or 0)
    db.commit()


def _append_caption_event(
    db: Session, session: SessionModel, message: CaptionMessage,
) -> CaptionEventModel:
    existing = db.get(CaptionEventModel, message.event_id)
    if existing is not None:
        if existing.session_id != session.id:
            raise ValueError("Caption event belongs to another session.")
        return existing

    now = datetime.now(UTC)
    caption = CaptionModel(
        id=message.event_id,
        session_id=session.id,
        current_text=message.caption,
        version=1,
        status="VISIBLE" if message.caption else "PENDING",
        created_at=now,
        updated_at=now,
    )
    db.add(caption)
    db.flush()
    event = CaptionEventModel(
        id=message.event_id,
        session_id=session.id,
        caption_id=message.event_id,
        event_index=session.last_event_index + 1,
        timestamp_ms=message.end_ms,
        decision="EMIT" if message.caption else "WAIT",
        text=message.caption,
        caption_version=1,
        previous_event_id=None,
        model_version=message.model_id,
        is_demo=False,
        segment_status=message.segment_status,
        start_ms=message.start_ms,
        end_ms=message.end_ms,
        model_id=message.model_id,
        inference_ms=message.inference_ms,
        processing_delay_ms=message.processing_delay_ms,
        is_mock=message.is_mock,
        subject_track_id=message.subject_track_id,
        subject_generation=message.subject_generation,
        created_at=now,
    )
    db.add(event)
    store_action(db, session.id, message)
    session.last_event_index = event.event_index
    db.add(session)
    return event


def record_processed_frame(db: Session, session: SessionModel, frame_index: int) -> None:
    if session.last_frame_index is None or frame_index > session.last_frame_index:
        session.last_frame_index = frame_index
        db.add(session)
        db.commit()
