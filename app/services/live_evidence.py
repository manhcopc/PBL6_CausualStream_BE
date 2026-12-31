"""Keep a bounded set of recent live frames for action evidence."""

from __future__ import annotations

import asyncio
import base64
import heapq
import json
import logging
import os
import shutil
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.session import SessionModel
from app.models.video_analysis import ActionEventModel, EvidenceImageModel
from app.schemas.streaming import DetectedPerson
from app.services.analysis_windows import evidence_windows
from app.services.edge_actions import edge_image_allowed
from app.services.video_media import write_webp

logger = logging.getLogger(__name__)
MAX_FRAMES = 180
MAX_FRAME_BASE64 = 300_000
MAX_AGE_SECONDS = 45
MAX_PEOPLE_PER_FRAME = 50
FULL_RATE_RETENTION_MS = 180_000
MAX_RECOGNITION_DISTANCE_MS = 500
TIMESTAMP_STEM_WIDTH = 10
MS_PER_SECOND = 1_000

BBox = tuple[float, float, float, float]
Rank = tuple[int, int]
FrameCandidate = tuple[int, bytes, BBox | None]


@dataclass
class Candidate:
    session_id: str
    timestamp_ms: int
    received_at: float
    jpeg_b64: str
    people: list[DetectedPerson]


@dataclass
class _RetentionState:
    newest_ms: int = -1
    pending: list[int] = field(default_factory=list)
    kept_first: dict[int, int] = field(default_factory=dict)


_candidates: deque[Candidate] = deque(maxlen=MAX_FRAMES)
_retention_state: dict[Path, _RetentionState] = {}
_state_lock = threading.Lock()


async def remember_frame(
    session_id: str,
    timestamp_ms: int,
    image_b64: str,
    people: list[DetectedPerson],
    *,
    edge_settings: Settings | None = None,
) -> None:
    if len(image_b64) <= MAX_FRAME_BASE64:
        capped_people = people[:MAX_PEOPLE_PER_FRAME]
        _candidates.append(
            Candidate(session_id, timestamp_ms, monotonic(), image_b64, capped_people)
        )
        if edge_settings and capped_people:
            await asyncio.to_thread(
                _retain_edge_frame,
                edge_settings,
                session_id,
                timestamp_ms,
                image_b64,
                capped_people,
            )


def _retain_edge_frame(
    settings: Settings,
    session_id: str,
    timestamp_ms: int,
    image_b64: str,
    people: list[DetectedPerson],
) -> None:
    if timestamp_ms < 0:
        return
    folder = _live_frame_dir(settings, session_id)
    jpeg = _frame_jpeg_path(folder, timestamp_ms)
    if jpeg.exists():
        return
    try:
        jpeg_bytes = base64.b64decode(image_b64, validate=True)
    except ValueError:
        logger.warning("Could not retain temporary live frame for %s", session_id, exc_info=True)
        return
    _ensure_retention_state(folder)
    metadata = _frame_metadata(timestamp_ms, people)
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        written = _write_frame_files(jpeg, jpeg_bytes, metadata)
    except OSError:
        logger.warning("Could not retain temporary live frame for %s", session_id, exc_info=True)
        return
    if written:
        _thin_old_frames(folder, timestamp_ms)


def _frame_metadata(timestamp_ms: int, people: list[DetectedPerson]) -> dict[str, object]:
    return {
        "timestamp_ms": timestamp_ms,
        "people": [
            {
                "track_id": person.track_id,
                "generation": person.generation,
                "bbox": person.bbox,
                "bbox_timestamp_ms": person.bbox_timestamp_ms,
            }
            for person in people
        ],
    }


def _write_frame_files(jpeg: Path, jpeg_bytes: bytes, metadata: dict[str, object]) -> bool:
    meta_path = jpeg.with_suffix(".json")
    payload = json.dumps(metadata).encode()
    try:
        _write_private(jpeg, jpeg_bytes)
    except FileExistsError:
        return False
    except OSError:
        jpeg.unlink(missing_ok=True)
        raise
    try:
        _write_private(meta_path, payload)
    except OSError:
        jpeg.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise
    return True


def _ensure_retention_state(folder: Path) -> None:
    key = _state_key(folder)
    with _state_lock:
        if key in _retention_state:
            return
        timestamps = _scan_frame_timestamps(folder) if folder.exists() else []
        _retention_state[key] = _RetentionState(
            newest_ms=timestamps[-1] if timestamps else -1,
            pending=timestamps,
        )


def _thin_old_frames(folder: Path, timestamp_ms: int) -> None:
    key = _state_key(folder)
    with _state_lock:
        state = _retention_state.get(key)
        if state is None:
            return
        to_delete = _collect_thinned_timestamps(state, timestamp_ms)
    for old_ts in to_delete:
        _delete_frame_files(folder, old_ts)


def _collect_thinned_timestamps(state: _RetentionState, timestamp_ms: int) -> list[int]:
    heapq.heappush(state.pending, timestamp_ms)
    state.newest_ms = max(state.newest_ms, timestamp_ms)
    cutoff = state.newest_ms - FULL_RATE_RETENTION_MS
    to_delete: list[int] = []
    while state.pending and state.pending[0] < cutoff:
        old_ts = heapq.heappop(state.pending)
        second = old_ts // MS_PER_SECOND
        first_ts = state.kept_first.get(second)
        if first_ts is None:
            state.kept_first[second] = old_ts
        elif old_ts == first_ts:
            continue
        elif old_ts < first_ts:
            to_delete.append(first_ts)
            state.kept_first[second] = old_ts
        else:
            to_delete.append(old_ts)
    return to_delete


def _delete_frame_files(folder: Path, timestamp_ms: int) -> None:
    jpeg = _frame_jpeg_path(folder, timestamp_ms)
    for path in (jpeg, jpeg.with_suffix(".json")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not delete thinned live frame %s", path, exc_info=True)


def _parse_frame_timestamp(filename: str) -> int | None:
    if not filename.endswith(".jpg"):
        return None
    stem = filename[:-4]
    if len(stem) < TIMESTAMP_STEM_WIDTH or not stem.isascii() or not stem.isdigit():
        return None
    return int(stem)


def _scan_frame_timestamps(folder: Path) -> list[int]:
    timestamps: list[int] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                ts = _parse_frame_timestamp(entry.name)
                if ts is not None:
                    timestamps.append(ts)
    except OSError:
        return []
    timestamps.sort()
    return timestamps


def _live_frame_dir(settings: Settings, session_id: str) -> Path:
    return Path(settings.video_storage_dir) / "live-frames" / session_id


def _state_key(folder: Path) -> Path:
    return folder.resolve()


def _frame_jpeg_path(folder: Path, timestamp_ms: int) -> Path:
    return folder / f"{timestamp_ms:0{TIMESTAMP_STEM_WIDTH}d}.jpg"


def _write_private(path: Path, content: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(content)


def clear_live_frames(settings: Settings, session_id: str) -> None:
    folder = _live_frame_dir(settings, session_id)
    shutil.rmtree(folder, ignore_errors=True)
    with _state_lock:
        _retention_state.pop(_state_key(folder), None)


def _candidate_rank(timestamp: int, middle: int, ticks: list[int] | None) -> Rank | None:
    if ticks is None:
        return (0, abs(timestamp - middle))
    distance = min((abs(timestamp - tick) for tick in ticks), default=MAX_RECOGNITION_DISTANCE_MS + 1)
    if distance > MAX_RECOGNITION_DISTANCE_MS:
        return None
    return (distance, abs(timestamp - middle))


def _matching_person_box(
    people: list[DetectedPerson], action: ActionEventModel, timestamp_ms: int
) -> BBox | None:
    return next(
        (
            person.bbox
            for person in people
            if person.track_id == action.track_id
            and action.track_generation in (None, person.generation)
            and person.bbox_timestamp_ms == timestamp_ms
        ),
        None,
    )


def _best_memory_frame(
    session_id: str,
    action: ActionEventModel,
    start: int,
    end: int,
    middle: int,
    ticks: list[int] | None,
) -> tuple[FrameCandidate | None, Rank | None]:
    best: FrameCandidate | None = None
    rank: Rank | None = None
    cutoff = monotonic() - MAX_AGE_SECONDS
    for frame in list(_candidates):
        if (
            frame.session_id != session_id
            or frame.received_at < cutoff
            or not start <= frame.timestamp_ms < end
        ):
            continue
        score = _candidate_rank(frame.timestamp_ms, middle, ticks)
        if score is None or (rank is not None and score >= rank):
            continue
        box: BBox | None = None
        if action.track_id:
            box = _matching_person_box(frame.people, action, frame.timestamp_ms)
            if box is None:
                continue
        try:
            best = frame.timestamp_ms, base64.b64decode(frame.jpeg_b64, validate=True), box
            rank = score
        except ValueError:
            continue
    return best, rank


def _disk_frame_candidates(
    folder: Path,
    start: int,
    end: int,
    middle: int,
    ticks: list[int] | None,
    current_rank: Rank | None,
) -> list[tuple[Rank, int, Path]]:
    candidates: list[tuple[Rank, int, Path]] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                timestamp = _parse_frame_timestamp(entry.name)
                if timestamp is None or not start <= timestamp < end:
                    continue
                score = _candidate_rank(timestamp, middle, ticks)
                if score is None or (current_rank is not None and score >= current_rank):
                    continue
                candidates.append((score, timestamp, Path(entry.path)))
    except OSError:
        return []
    candidates.sort()
    return candidates


def _read_disk_candidate(
    jpeg: Path, timestamp: int, action: ActionEventModel
) -> FrameCandidate | None:
    try:
        metadata = json.loads(jpeg.with_suffix(".json").read_text())
        if metadata["timestamp_ms"] != timestamp:
            return None
        for person in metadata["people"]:
            if (
                person["track_id"] == action.track_id
                and action.track_generation in (None, person["generation"])
                and person["bbox_timestamp_ms"] == timestamp
            ):
                bbox = tuple(person["bbox"])
                return timestamp, jpeg.read_bytes(), bbox
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _best_disk_frame(
    folder: Path,
    action: ActionEventModel,
    start: int,
    end: int,
    middle: int,
    ticks: list[int] | None,
    best: FrameCandidate | None,
    rank: Rank | None,
) -> FrameCandidate | None:
    if rank == (0, 0):
        return best
    for _score, timestamp, jpeg in _disk_frame_candidates(
        folder, start, end, middle, ticks, rank
    ):
        candidate = _read_disk_candidate(jpeg, timestamp, action)
        if candidate is not None:
            return candidate
    return best


def _best_frame(
    settings: Settings,
    session_id: str,
    action: ActionEventModel,
    start: int,
    end: int,
    use_disk: bool,
) -> FrameCandidate | None:
    middle = (start + end) // 2
    ticks = (
        None
        if action.recognition_ms is None
        else [tick for tick in action.recognition_ms if start <= tick < end]
    )
    best, rank = _best_memory_frame(session_id, action, start, end, middle, ticks)
    if use_disk:
        folder = _live_frame_dir(settings, session_id)
        best = _best_disk_frame(folder, action, start, end, middle, ticks, best, rank)
    return best


async def save_live_image(db: Session, settings: Settings, session_id: str, event_id: str) -> None:
    action = db.scalar(
        select(ActionEventModel).where(
            ActionEventModel.session_id == session_id,
            ActionEventModel.event_key == event_id,
        )
    )
    if action is None:
        return
    session = db.get(SessionModel, session_id)
    is_edge = session is not None and session.model_id == "causal_edge_live"
    if is_edge and (
        not edge_image_allowed(action.action_label, session.target_actions) or not action.track_id
    ):
        return
    saved = set(
        db.scalars(
            select(EvidenceImageModel.slot).where(
                EvidenceImageModel.action_event_id == action.id,
            )
        )
    )
    for slot, start, end in evidence_windows(action):
        if slot in saved:
            continue
        candidate = await asyncio.to_thread(
            _best_frame, settings, session_id, action, start, end, is_edge
        )
        if candidate is None:
            continue
        timestamp, jpeg_bytes, box = candidate
        key = f"{session_id}/{action.id}-{slot}.webp"
        try:
            size = await write_webp(settings, key, jpeg_bytes, box)
        except Exception:
            logger.warning("Could not write live evidence for event %s", event_id, exc_info=True)
            continue
        db.merge(
            EvidenceImageModel(
                id=str(uuid5(NAMESPACE_URL, key)),
                action_event_id=action.id,
                slot=slot,
                object_key=key,
                frame_timestamp_ms=timestamp,
                size_bytes=size,
            )
        )
    db.commit()
