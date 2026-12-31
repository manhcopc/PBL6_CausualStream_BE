from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.video_analysis import ActionEventModel, AnalysisWindowModel, ProvisionalCaptionModel
from app.schemas.streaming import AnalysisEventMessage, CaptionMessage

WINDOW_MS = 15_000
VALID_REVIEW_STATUSES = frozenset({"REVIEWED", "FAILED"})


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


def store_scene_summary(db: Session, session_id: str, event: AnalysisEventMessage) -> None:
    """Attach a Live v2 scene summary to its 15-second analysis window."""
    if (
        event.model_id != "causal_edge_live"
        or event.event_type != "scene_caption"
        or event.payload.get("source") != "scene_summary_v2"
        or not event.caption
    ):
        return
    close_windows(db, session_id, event.end_ms, final=True)
    db.flush()
    window = db.scalar(select(AnalysisWindowModel).where(
        AnalysisWindowModel.session_id == session_id,
        AnalysisWindowModel.window_index == event.start_ms // WINDOW_MS,
    ))
    if window is None or window.start_ms != event.start_ms:
        raise ValueError("Scene summary does not match an analysis window")
    window.summary_text = event.caption.strip()
    people = event.payload.get("people")
    window.summary_people = people if isinstance(people, list) else []
    db.add(window)


def store_window_review(db: Session, session_id: str, event: AnalysisEventMessage) -> None:
    """Attach a parallel review-lane result to its 15-second analysis window."""
    if (
        event.model_id != "causal_edge_live"
        or event.event_type != "scene_caption"
        or event.payload.get("source") != "window_review_v1"
    ):
        return
    status = event.payload.get("status")
    if not isinstance(status, str) or status not in VALID_REVIEW_STATUSES:
        raise ValueError(
            f"Invalid window review status: {status!r}; expected 'REVIEWED' or 'FAILED'."
        )
    if event.start_ms % WINDOW_MS != 0 or not (0 < event.end_ms - event.start_ms <= WINDOW_MS):
        raise ValueError("Window review does not match a 15-second analysis window")
    # Mid-session review windows end on 15s boundaries so final=False never creates a truncated
    # mid-session window; only a shorter session-end tail window passes final=True.
    close_windows(db, session_id, event.end_ms, final=event.end_ms % WINDOW_MS != 0)
    db.flush()
    window = db.scalar(
        select(AnalysisWindowModel).where(
            AnalysisWindowModel.session_id == session_id,
            AnalysisWindowModel.window_index == event.start_ms // WINDOW_MS,
        )
    )
    if window is None or window.start_ms != event.start_ms:
        raise ValueError("Window review does not match an analysis window")
    if window.review_status == "REVIEWED" and status == "FAILED":
        return
    raw_changed = event.payload.get("n_changed")
    changed = (
        raw_changed
        if isinstance(raw_changed, int) and not isinstance(raw_changed, bool) and raw_changed >= 0
        else None
    )
    window.review_status = status
    window.review_text = (
        event.caption.strip() or None
        if status == "REVIEWED" and isinstance(event.caption, str)
        else None
    )
    window.review_changed = changed if status == "REVIEWED" else None
    db.add(window)


def _extract_action_fields(
    event: CaptionMessage | AnalysisEventMessage,
) -> tuple[str | None, int | None, str | None, str | None, float | None, list[int] | None]:
    if isinstance(event, CaptionMessage):
        return event.subject_track_id, event.subject_generation, None, None, None, None
    raw_ticks = event.payload.get("recognition_ms")
    ticks = (
        sorted({t for t in raw_ticks if type(t) is int and event.start_ms <= t <= event.end_ms})
        if isinstance(raw_ticks, list)
        else None
    )
    track_id = event.payload.get("track_id")
    generation = event.payload.get("generation")
    label = event.payload.get("action")
    live_action = event.payload.get("live_action")
    confidence = event.payload.get("action_conf")
    action_label = label if isinstance(label, str) else None
    live_action_label = live_action[:128] if isinstance(live_action, str) else None
    action_conf = (
        float(confidence)
        if isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and 0 <= confidence <= 1
        else None
    )
    return (
        track_id[:64] if isinstance(track_id, str) else None,
        generation if isinstance(generation, int) and not isinstance(generation, bool) else None,
        action_label,
        live_action_label,
        action_conf,
        ticks,
    )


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
    track_id, generation, action_label, live_action_label, action_conf, ticks = (
        _extract_action_fields(event)
    )
    db.add(
        ActionEventModel(
            id=str(uuid5(NAMESPACE_URL, f"action:{session_id}:{event.event_id}")),
            session_id=session_id,
            event_key=event.event_id,
            caption=event.caption,
            start_ms=event.start_ms,
            end_ms=event.end_ms,
            track_id=track_id,
            track_generation=generation,
            action_label=action_label,
            live_action_label=live_action_label,
            action_conf=action_conf,
            recognition_ms=ticks,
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


def evidence_windows(action: ActionEventModel):
    """Yield stable slots and half-open bounds, including instantaneous events."""
    first = action.start_ms // WINDOW_MS
    end = max(action.end_ms, action.start_ms + 1)
    for index in range(first, (end - 1) // WINDOW_MS + 1):
        start_ms = max(action.start_ms, index * WINDOW_MS)
        end_ms = min(end, (index + 1) * WINDOW_MS)
        yield index - first + 1, start_ms, end_ms
