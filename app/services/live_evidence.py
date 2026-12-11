"""Keep a bounded set of recent live frames for action evidence."""

import asyncio
import base64
import json
import logging
import os
import shutil
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.session import SessionModel
from app.models.video_analysis import ActionEventModel, EvidenceImageModel
from app.schemas.streaming import DetectedPerson
from app.services.edge_actions import edge_image_allowed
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


async def remember_frame(
    session_id: str, timestamp_ms: int, image_b64: str, people: list[DetectedPerson],
    *, edge_settings: Settings | None = None,
):
    if len(image_b64) <= MAX_FRAME_BASE64:
        _candidates.append(Candidate(session_id, timestamp_ms, monotonic(), image_b64, people[:50]))
        if edge_settings and people:
            await asyncio.to_thread(
                _retain_edge_frame, edge_settings, session_id, timestamp_ms, image_b64, people[:50]
            )


def _retain_edge_frame(
    settings: Settings, session_id: str, timestamp_ms: int,
    image_b64: str, people: list[DetectedPerson],
) -> None:
    folder = _live_frame_dir(settings, session_id)
    jpeg = folder / f"{timestamp_ms // 1000:010d}.jpg"
    if jpeg.exists():
        return
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    metadata = {"timestamp_ms": timestamp_ms, "people": [
        {"track_id": person.track_id, "generation": person.generation,
         "bbox": person.bbox, "bbox_timestamp_ms": person.bbox_timestamp_ms}
        for person in people
    ]}
    try:
        _write_private(jpeg, base64.b64decode(image_b64, validate=True))
        _write_private(jpeg.with_suffix(".json"), json.dumps(metadata).encode())
    except (OSError, ValueError):
        jpeg.unlink(missing_ok=True)
        jpeg.with_suffix(".json").unlink(missing_ok=True)
        logger.warning("Could not retain temporary live frame for %s", session_id, exc_info=True)


def _live_frame_dir(settings: Settings, session_id: str) -> Path:
    return Path(settings.video_storage_dir) / "live-frames" / session_id


def _write_private(path: Path, content: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(content)


def clear_live_frames(settings: Settings, session_id: str) -> None:
    shutil.rmtree(_live_frame_dir(settings, session_id), ignore_errors=True)


def _disk_candidate(settings: Settings, session_id: str, action: ActionEventModel):
    folder = _live_frame_dir(settings, session_id)
    if not folder.is_dir() or not action.track_id:
        return None
    midpoint = (action.start_ms + action.end_ms) // 2
    first, last = action.start_ms // 1000, action.end_ms // 1000
    buckets = sorted(
        (int(path.stem) for path in folder.glob("*.json")
         if path.stem.isdecimal() and first <= int(path.stem) <= last),
        key=lambda bucket: abs(bucket * 1000 - midpoint),
    )
    for bucket in buckets:
        jpeg = folder / f"{bucket:010d}.jpg"
        try:
            metadata = json.loads(jpeg.with_suffix(".json").read_text())
            timestamp = metadata["timestamp_ms"]
            if not action.start_ms <= timestamp <= action.end_ms:
                continue
            for person in metadata["people"]:
                if (person["track_id"] == action.track_id
                    and action.track_generation in (None, person["generation"])
                    and person["bbox_timestamp_ms"] == timestamp):
                    return timestamp, jpeg.read_bytes(), tuple(person["bbox"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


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
    session = db.get(SessionModel, session_id)
    if session and session.model_id == "causal_edge_live" and (
        not edge_image_allowed(action.action_label, session.target_actions) or not action.track_id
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
    if matches:
        frame, box = min(matches, key=lambda candidate: abs(candidate[0].timestamp_ms - midpoint))
        timestamp = frame.timestamp_ms
        try:
            jpeg_bytes = base64.b64decode(frame.jpeg_b64, validate=True)
        except ValueError:
            logger.warning("Invalid live evidence frame for event %s", event_id)
            return
    elif session and session.model_id == "causal_edge_live":
        disk = _disk_candidate(settings, session_id, action)
        if disk is None:
            return
        timestamp, jpeg_bytes, box = disk
    else:
        return
    key = f"{session_id}/{action.id}-1.webp"
    try:
        size = await write_webp(settings, key, jpeg_bytes, box)
    except Exception:
        logger.warning("Could not write live evidence for event %s", event_id, exc_info=True)
        return
    db.merge(
        EvidenceImageModel(
            id=str(uuid5(NAMESPACE_URL, key)),
            action_event_id=action.id,
            slot=1,
            object_key=key,
            frame_timestamp_ms=timestamp,
            size_bytes=size,
        )
    )
    db.commit()
