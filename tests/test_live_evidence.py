from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.services.live_evidence as live
from app.core.config import Settings
from app.database.session import Base
from app.models.video_analysis import ActionEventModel, EvidenceImageModel
from app.repositories.sessions import SessionRepository
from app.schemas.contracts import SessionCreateRequest, SessionMode, SessionSource
from app.schemas.streaming import AnalysisEventMessage, DetectedPerson
from app.services.analysis_windows import store_action

DUMMY_JPEG_B64 = base64.b64encode(b"frame-bytes").decode()
ALT_JPEG_B64 = base64.b64encode(b"different-bytes").decode()
PERSON_BOX = (0.1, 0.2, 0.8, 0.9)
ALT_BOX = (0.2, 0.3, 0.7, 0.8)


@pytest.fixture()
def test_db(tmp_path: Path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'live_evidence.db'}",
        connect_args={"check_same_thread": False},
    )
    testing_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)
    yield testing_session
    engine.dispose()


@pytest.fixture(autouse=True)
def reset_live_state():
    live._candidates.clear()
    with live._state_lock:
        live._retention_state.clear()
    try:
        yield
    finally:
        live._candidates.clear()
        with live._state_lock:
            live._retention_state.clear()


def _settings(tmp_path: Path) -> Settings:
    return Settings(VIDEO_STORAGE_DIR=str(tmp_path), _env_file=None)


def _create_edge_session(db) -> str:
    session = SessionRepository(db).create(
        SessionCreateRequest(
            source=SessionSource.CAMERA,
            mode=SessionMode.LIVE,
            model_id="causal_edge_live",
        ),
        "causal_edge_live",
    )
    return session.id


def _person(
    track_id: str,
    timestamp_ms: int,
    *,
    generation: int = 0,
    bbox: tuple[float, float, float, float] = PERSON_BOX,
) -> DetectedPerson:
    return DetectedPerson(
        track_id=track_id,
        generation=generation,
        bbox=bbox,
        bbox_timestamp_ms=timestamp_ms,
    )


def _store_edge_action(
    db,
    sid: str,
    event_id: str,
    *,
    start_ms: int,
    end_ms: int,
    track_id: str = "E7",
    recognition_ms: list[int] | None = None,
) -> None:
    payload: dict[str, object] = {"track_id": track_id, "action": "person_stands_up"}
    if recognition_ms is not None:
        payload["recognition_ms"] = recognition_ms
    store_action(
        db,
        sid,
        AnalysisEventMessage(
            stream_id=sid,
            frame_index=end_ms // 1000,
            timestamp_ms=end_ms,
            event_id=event_id,
            model_id="causal_edge_live",
            event_type="action_event",
            start_ms=start_ms,
            end_ms=end_ms,
            caption="Person #7 stands up.",
            payload=payload,
        ),
    )


def _stored_stems(settings: Settings, sid: str) -> tuple[list[str], list[str]]:
    folder = Path(settings.video_storage_dir) / "live-frames" / sid
    jpgs = sorted(path.stem for path in folder.glob("*.jpg"))
    jsons = sorted(path.stem for path in folder.glob("*.json"))
    return jpgs, jsons


@pytest.mark.asyncio
@pytest.mark.parametrize("clear_candidates", [False, True])
async def test_reviewed_action_finds_exact_tick(
    test_db, monkeypatch, tmp_path: Path, clear_candidates: bool
):
    settings = _settings(tmp_path)
    written: list[tuple[str, tuple[float, float, float, float] | None]] = []

    async def fake_write(_settings, key, _frame, box):
        written.append((key, box))
        return 4

    monkeypatch.setattr(live, "write_webp", fake_write)

    with test_db() as db:
        sid = _create_edge_session(db)
        _store_edge_action(
            db,
            sid,
            "reviewed-action-1",
            start_ms=15_000,
            end_ms=20_000,
            recognition_ms=[17_520, 18_821],
        )
        db.commit()

    for ts in (17_010, 17_520, 18_030, 18_821):
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E7", ts)], edge_settings=settings
        )

    if clear_candidates:
        live._candidates.clear()

    try:
        with test_db() as db:
            await live.save_live_image(db, settings, sid, "reviewed-action-1")
            images = list(db.scalars(select(EvidenceImageModel)))
            assert len(images) == 1
            assert images[0].frame_timestamp_ms in (17_520, 18_821)
        assert len(written) == 1
        assert written[0][1] == PERSON_BOX
    finally:
        live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_retention_keeps_recent_frames_and_thins_older_to_first_per_second(
    test_db, monkeypatch, tmp_path: Path
):
    settings = _settings(tmp_path)

    async def fake_write(_settings, _key, _frame, box):
        assert box == PERSON_BOX
        return 4

    monkeypatch.setattr(live, "write_webp", fake_write)

    with test_db() as db:
        sid = _create_edge_session(db)
        _store_edge_action(
            db,
            sid,
            "old-action",
            start_ms=10_000,
            end_ms=15_000,
            recognition_ms=[10_300],
        )
        db.commit()

    # Frames across old seconds (10s, 20s) and recent seconds (100s, 180s).
    initial_timestamps = [
        10_100, 10_400, 10_800,
        20_200, 20_500, 20_800,
        100_100, 100_500,
        180_000, 180_400,
    ]
    for ts in initial_timestamps:
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E7", ts)], edge_settings=settings
        )

    # At newest=180_400, cutoff=400 so every frame >= 10_100 is younger than 180 s -> all kept.
    jpgs, jsons = _stored_stems(settings, sid)
    assert jpgs == [f"{ts:010d}" for ts in initial_timestamps]
    assert jsons == jpgs

    # Advance newest to 200_500 -> cutoff=20_500:
    # - 10_100 kept, 10_400 & 10_800 thinned
    # - 20_200 kept, 20_500 & 20_800 still >= cutoff so still kept
    await live.remember_frame(
        sid, 200_500, DUMMY_JPEG_B64, [_person("E7", 200_500)], edge_settings=settings
    )
    jpgs, jsons = _stored_stems(settings, sid)
    expected_mid = [10_100, 20_200, 20_500, 20_800, 100_100, 100_500, 180_000, 180_400, 200_500]
    assert jpgs == [f"{ts:010d}" for ts in expected_mid]
    assert jsons == jpgs

    # Advance newest to 201_000 -> cutoff=21_000: 20_500 & 20_800 now also thinned, 20_200 stays.
    await live.remember_frame(
        sid, 201_000, DUMMY_JPEG_B64, [_person("E7", 201_000)], edge_settings=settings
    )
    jpgs, jsons = _stored_stems(settings, sid)
    expected_final = [10_100, 20_200, 100_100, 100_500, 180_000, 180_400, 200_500, 201_000]
    assert jpgs == [f"{ts:010d}" for ts in expected_final]
    assert jsons == jpgs

    # Session-end lookup still works on thinned older frames.
    live._candidates.clear()
    try:
        with test_db() as db:
            await live.save_live_image(db, settings, sid, "old-action")
            images = list(db.scalars(select(EvidenceImageModel)))
            assert len(images) == 1
            assert images[0].frame_timestamp_ms == 10_100
    finally:
        live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_time_jump_thins_without_listing_folder_per_frame(monkeypatch, tmp_path: Path):
    settings = _settings(tmp_path)
    sid = "session-jump"
    scandir_calls = 0
    real_scandir = os.scandir

    def counting_scandir(path):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(live.os, "scandir", counting_scandir)

    for ts in (5_100, 5_500, 5_900, 6_200, 6_800):
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E1", ts)], edge_settings=settings
        )

    # Paused session: 10-minute time jump.
    for ts in (605_000, 605_300, 605_700):
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E1", ts)], edge_settings=settings
        )

    assert scandir_calls == 0
    jpgs, jsons = _stored_stems(settings, sid)
    assert jpgs == [f"{ts:010d}" for ts in (5_100, 6_200, 605_000, 605_300, 605_700)]
    assert jsons == jpgs

    live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_backend_restart_mid_session_resumes_incremental_thinning(
    monkeypatch, tmp_path: Path
):
    settings = _settings(tmp_path)
    sid = "session-restart"

    for ts in (10_100, 10_600, 100_200, 100_700, 150_300, 150_800):
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E1", ts)], edge_settings=settings
        )

    # Simulate backend restart: clear all in-memory state while disk files remain.
    live._candidates.clear()
    with live._state_lock:
        live._retention_state.clear()

    scandir_calls = 0
    real_scandir = os.scandir

    def counting_scandir(path):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(live.os, "scandir", counting_scandir)

    # First frame after restart (cutoff = 110_000) scans once and thins 10s and 100s.
    await live.remember_frame(
        sid, 290_000, DUMMY_JPEG_B64, [_person("E1", 290_000)], edge_settings=settings
    )
    assert scandir_calls == 1
    jpgs, jsons = _stored_stems(settings, sid)
    assert jpgs == [f"{ts:010d}" for ts in (10_100, 100_200, 150_300, 150_800, 290_000)]
    assert jsons == jpgs

    # Subsequent frame (cutoff = 160_000) thins 150s WITHOUT scanning again.
    before_second = scandir_calls
    await live.remember_frame(
        sid, 340_000, DUMMY_JPEG_B64, [_person("E1", 340_000)], edge_settings=settings
    )
    assert scandir_calls == before_second
    jpgs, jsons = _stored_stems(settings, sid)
    assert jpgs == [f"{ts:010d}" for ts in (10_100, 100_200, 150_300, 290_000, 340_000)]
    assert jsons == jpgs

    live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_duplicate_timestamp_changes_nothing(tmp_path: Path):
    settings = _settings(tmp_path)
    sid = "session-dup"
    ts = 17_520

    await live.remember_frame(
        sid, ts, DUMMY_JPEG_B64, [_person("E7", ts, bbox=PERSON_BOX)], edge_settings=settings
    )
    folder = Path(settings.video_storage_dir) / "live-frames" / sid
    jpeg = folder / f"{ts:010d}.jpg"
    meta = folder / f"{ts:010d}.json"
    original_jpg = jpeg.read_bytes()
    original_meta = meta.read_text()

    await live.remember_frame(
        sid, ts, ALT_JPEG_B64, [_person("E9", ts, bbox=ALT_BOX)], edge_settings=settings
    )

    assert jpeg.read_bytes() == original_jpg
    assert meta.read_text() == original_meta
    assert json.loads(meta.read_text())["people"][0]["track_id"] == "E7"

    live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_two_sessions_isolated_and_clear_leaks_no_state(tmp_path: Path):
    settings = _settings(tmp_path)
    sid_a = "session-a"
    sid_b = "session-b"

    for ts in (1_100, 1_500, 1_900):
        await live.remember_frame(
            sid_a, ts, DUMMY_JPEG_B64, [_person("E1", ts)], edge_settings=settings
        )
        await live.remember_frame(
            sid_b, ts, DUMMY_JPEG_B64, [_person("E2", ts)], edge_settings=settings
        )

    # Advance only session A past 180 s -> only session A is thinned.
    await live.remember_frame(
        sid_a, 200_000, DUMMY_JPEG_B64, [_person("E1", 200_000)], edge_settings=settings
    )

    jpgs_a, jsons_a = _stored_stems(settings, sid_a)
    jpgs_b, jsons_b = _stored_stems(settings, sid_b)
    assert jpgs_a == ["0000001100", "0000200000"]
    assert jsons_a == jpgs_a
    assert jpgs_b == ["0000001100", "0000001500", "0000001900"]
    assert jsons_b == jpgs_b

    key_a = (Path(settings.video_storage_dir) / "live-frames" / sid_a).resolve()
    key_b = (Path(settings.video_storage_dir) / "live-frames" / sid_b).resolve()
    assert key_a in live._retention_state
    assert key_b in live._retention_state

    live.clear_live_frames(settings, sid_a)
    assert key_a not in live._retention_state
    assert key_b in live._retention_state
    assert not (Path(settings.video_storage_dir) / "live-frames" / sid_a).exists()
    assert _stored_stems(settings, sid_b)[0] == ["0000001100", "0000001500", "0000001900"]

    live.clear_live_frames(settings, sid_b)
    assert key_b not in live._retention_state
    assert len(live._retention_state) == 0


@pytest.mark.asyncio
async def test_missing_person_in_nearest_frame_falls_back_to_next_tick(
    test_db, monkeypatch, tmp_path: Path
):
    settings = _settings(tmp_path)
    written: list[tuple[float, float, float, float] | None] = []

    async def fake_write(_settings, _key, _frame, box):
        written.append(box)
        return 4

    monkeypatch.setattr(live, "write_webp", fake_write)

    with test_db() as db:
        sid = _create_edge_session(db)
        _store_edge_action(
            db,
            sid,
            "fallback-tick",
            start_ms=15_000,
            end_ms=20_000,
            track_id="E7",
            recognition_ms=[17_520, 18_821],
        )
        db.commit()

    # Nearest frame to 17_520 (closer to window middle 17_500) only has E9, not E7.
    await live.remember_frame(
        sid, 17_520, DUMMY_JPEG_B64, [_person("E9", 17_520)], edge_settings=settings
    )
    # Next tick 18_821 has E7.
    await live.remember_frame(
        sid, 18_821, DUMMY_JPEG_B64, [_person("E7", 18_821)], edge_settings=settings
    )

    live._candidates.clear()
    try:
        with test_db() as db:
            await live.save_live_image(db, settings, sid, "fallback-tick")
            images = list(db.scalars(select(EvidenceImageModel)))
            assert len(images) == 1
            assert images[0].frame_timestamp_ms == 18_821
        assert written == [PERSON_BOX]
    finally:
        live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_delete_failure_logs_warning_and_keeps_streaming(
    monkeypatch, caplog, tmp_path: Path
):
    settings = _settings(tmp_path)
    sid = "session-locked"

    await live.remember_frame(
        sid, 1_100, DUMMY_JPEG_B64, [_person("E1", 1_100)], edge_settings=settings
    )
    await live.remember_frame(
        sid, 1_600, DUMMY_JPEG_B64, [_person("E1", 1_600)], edge_settings=settings
    )

    real_unlink = Path.unlink

    def failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.stem == "0000001600":
            raise PermissionError("file in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    with caplog.at_level(logging.WARNING, logger=live.logger.name):
        await live.remember_frame(
            sid, 200_000, DUMMY_JPEG_B64, [_person("E1", 200_000)], edge_settings=settings
        )

    assert any("Could not delete thinned live frame" in rec.message for rec in caplog.records)
    folder = Path(settings.video_storage_dir) / "live-frames" / sid
    assert (folder / "0000200000.jpg").exists()
    assert (folder / "0000200000.json").exists()

    monkeypatch.setattr(Path, "unlink", real_unlink)
    live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_best_frame_skips_json_reads_for_worse_ranked_frames(
    monkeypatch, tmp_path: Path
):
    settings = _settings(tmp_path)
    sid = "session-skip-json"
    for ts in (17_100, 17_300, 17_520, 17_700, 17_900):
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E7", ts)], edge_settings=settings
        )

    live._candidates.clear()
    action = ActionEventModel(
        id="act-1",
        session_id=sid,
        event_key="ev-1",
        caption="Person #7 stands up.",
        start_ms=15_000,
        end_ms=20_000,
        track_id="E7",
        track_generation=0,
        action_label="person_stands_up",
        recognition_ms=[17_520],
    )

    read_stems: list[str] = []
    real_read_text = Path.read_text

    def tracking_read_text(self: Path, *args, **kwargs) -> str:
        read_stems.append(self.stem)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracking_read_text)

    result = live._best_frame(settings, sid, action, 15_000, 20_000, use_disk=True)
    assert result is not None
    assert result[0] == 17_520
    # Only the best-ranked frame's json should have been read.
    assert read_stems == ["0000017520"]

    live.clear_live_frames(settings, sid)


@pytest.mark.asyncio
async def test_best_frame_skips_frame_thinned_between_listing_and_reading(
    monkeypatch, tmp_path: Path
):
    settings = _settings(tmp_path)
    sid = "session-racy-thin"
    for ts in (17_520, 17_620):
        await live.remember_frame(
            sid, ts, DUMMY_JPEG_B64, [_person("E7", ts)], edge_settings=settings
        )

    live._candidates.clear()
    action = ActionEventModel(
        id="act-2",
        session_id=sid,
        event_key="ev-2",
        caption="Person #7 stands up.",
        start_ms=15_000,
        end_ms=20_000,
        track_id="E7",
        track_generation=0,
        action_label="person_stands_up",
        recognition_ms=[17_520],
    )

    real_candidates = live._disk_frame_candidates

    def listing_then_thinning(*args, **kwargs):
        listed = real_candidates(*args, **kwargs)
        # Simulate thinning deleting the top-ranked candidate right after directory listing.
        top_jpeg = listed[0][2]
        top_jpeg.unlink(missing_ok=True)
        top_jpeg.with_suffix(".json").unlink(missing_ok=True)
        return listed

    monkeypatch.setattr(live, "_disk_frame_candidates", listing_then_thinning)

    result = live._best_frame(settings, sid, action, 15_000, 20_000, use_disk=True)
    assert result is not None
    assert result[0] == 17_620

    live.clear_live_frames(settings, sid)
