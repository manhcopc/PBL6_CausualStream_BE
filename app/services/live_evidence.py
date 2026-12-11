"""Keep a bounded set of recent live frames for action evidence."""

import base64
import logging
from collections import deque
from dataclasses import dataclass
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.video_analysis import ActionEventModel, EvidenceImageModel
from app.schemas.streaming import DetectedPerson
from app.services.video_media import write_webp

logger = logging.getLogger(__name__)
MAX_FRAMES = 180
MAX_FRAME_BASE64 = 300_000
MAX_AGE_SECONDS = 45


@dataclass
class Candidate:
    session_id: str
    timestamp_ms: int
    received_at: float
    jpeg_b64: str
    people: list[DetectedPerson]


_candidates: deque[Candidate] = deque(maxlen=MAX_FRAMES)


def remember_frame(
    session_id: str, timestamp_ms: int, image_b64: str, people: list[DetectedPerson]
):
    if len(image_b64) <= MAX_FRAME_BASE64:
        _candidates.append(Candidate(session_id, timestamp_ms, monotonic(), image_b64, people[:50]))


async def save_live_image(db: Session, settings: Settings, session_id: str, event_id: str) -> None:
    action = db.scalar(
        select(ActionEventModel).where(
            ActionEventModel.session_id == session_id,
            ActionEventModel.event_key == event_id,
        )
    )
    if not action or db.scalar(
        select(EvidenceImageModel.id).where(
            EvidenceImageModel.action_event_id == action.id,
            EvidenceImageModel.slot == 1,
        )
    ):
        return
    midpoint = (action.start_ms + action.end_ms) // 2
    cutoff = monotonic() - MAX_AGE_SECONDS
    matches = []
    for frame in _candidates:
        if (
            frame.session_id != session_id
            or frame.received_at < cutoff
            or not (action.start_ms <= frame.timestamp_ms <= action.end_ms)
        ):
            continue
        box = None
        if action.track_id:
            box = next(
                (
                    person.bbox
                    for person in frame.people
                    if person.track_id == action.track_id
                    and person.bbox_timestamp_ms == frame.timestamp_ms
                    and action.track_generation in (None, person.generation)
                ),
                None,
            )
            if box is None:
                continue
        matches.append((frame, box))
    if not matches:
        return
    frame, box = min(matches, key=lambda candidate: abs(candidate[0].timestamp_ms - midpoint))
    key = f"{session_id}/{action.id}-1.webp"
    try:
        size = await write_webp(settings, key, base64.b64decode(frame.jpeg_b64, validate=True), box)
    except Exception:
        logger.warning("Could not write live evidence for event %s", event_id, exc_info=True)
        return
    db.merge(
        EvidenceImageModel(
            id=str(uuid5(NAMESPACE_URL, key)),
            action_event_id=action.id,
            slot=1,
            object_key=key,
            frame_timestamp_ms=frame.timestamp_ms,
            size_bytes=size,
        )
    )
    db.commit()
