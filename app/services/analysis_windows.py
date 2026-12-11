from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.video_analysis import ActionEventModel, AnalysisWindowModel, ProvisionalCaptionModel
from app.schemas.streaming import AnalysisEventMessage, CaptionMessage

WINDOW_MS = 15_000


def store_provisional_caption(db: Session, session_id: str, event: AnalysisEventMessage) -> None:
    if event.model_id != "causal_edge_live" or event.event_type != "person_caption" or not event.caption:
        return
    if db.scalar(select(ProvisionalCaptionModel.id).where(
        ProvisionalCaptionModel.session_id == session_id,
        ProvisionalCaptionModel.event_key == event.event_id,
    )):
        return
    track_id = event.payload.get("track_id")
    db.add(ProvisionalCaptionModel(
        id=str(uuid5(NAMESPACE_URL, f"provisional:{session_id}:{event.event_id}")),
        session_id=session_id, event_key=event.event_id,
        at_ms=event.timestamp_ms, caption=event.caption.strip(),
        track_id=track_id[:64] if isinstance(track_id, str) else None,
    ))
    db.flush()


def store_action(
    db: Session, session_id: str, event: CaptionMessage | AnalysisEventMessage
) -> None:
    if not event.caption or (
        isinstance(event, AnalysisEventMessage) and event.event_type != "action_event"
    ):
        return
    existing = db.scalar(
        select(ActionEventModel.id).where(
            ActionEventModel.session_id == session_id,
            ActionEventModel.event_key == event.event_id,
        )
    )
    if existing:
        return
    if isinstance(event, CaptionMessage):
        track_id, generation = event.subject_track_id, event.subject_generation
        action_label, action_conf = None, None
    else:
        track_id = event.payload.get("track_id")
        generation = event.payload.get("generation")
        label = event.payload.get("action")
        confidence = event.payload.get("action_conf")
        action_label = label if isinstance(label, str) else None
        action_conf = float(confidence) if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) and 0 <= confidence <= 1 else None
    db.add(
        ActionEventModel(
            id=str(uuid5(NAMESPACE_URL, f"action:{session_id}:{event.event_id}")),
            session_id=session_id,
            event_key=event.event_id,
            caption=event.caption,
            start_ms=event.start_ms,
            end_ms=event.end_ms,
            track_id=track_id[:64] if isinstance(track_id, str) else None,
            track_generation=generation if isinstance(generation, int) else None,
            action_label=action_label,
            action_conf=action_conf,
        )
    )
    db.flush()
    for window in db.scalars(
        select(AnalysisWindowModel).where(
            AnalysisWindowModel.session_id == session_id,
            AnalysisWindowModel.start_ms < max(event.end_ms, event.start_ms + 1),
            AnalysisWindowModel.end_ms > event.start_ms,
        )
    ):
        window.status = "HAS_ACTIONS"


def window_actions(session_id: str, start_ms: int, end_ms: int):
    return (
        select(ActionEventModel)
        .where(
            ActionEventModel.session_id == session_id,
            ActionEventModel.start_ms < end_ms,
            (ActionEventModel.end_ms > start_ms)
            | (
                (ActionEventModel.start_ms == ActionEventModel.end_ms)
                & (ActionEventModel.start_ms >= start_ms)
            ),
        )
        .order_by(ActionEventModel.start_ms, ActionEventModel.id)
    )


def close_windows(db: Session, session_id: str, progress_ms: int, *, final: bool = False) -> None:
    last = db.scalar(
        select(AnalysisWindowModel.window_index)
        .where(
            AnalysisWindowModel.session_id == session_id,
        )
        .order_by(AnalysisWindowModel.window_index.desc())
        .limit(1)
    )
    count = (progress_ms + (WINDOW_MS - 1 if final else 0)) // WINDOW_MS
    for index in range(0 if last is None else last + 1, count):
        start = index * WINDOW_MS
        end = min(start + WINDOW_MS, progress_ms)
        has_action = db.scalar(window_actions(session_id, start, end).limit(1)) is not None
        db.add(
            AnalysisWindowModel(
                id=str(uuid4()),
                session_id=session_id,
                window_index=index,
                start_ms=start,
                end_ms=end,
                status="HAS_ACTIONS" if has_action else "NO_MATCH",
            )
        )
