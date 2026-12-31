from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from alembic import command
from app.core.config import get_settings
from app.database.session import Base, get_db
from app.main import app
from app.models.caption import CaptionEventModel
from app.models.video_analysis import AnalysisWindowModel
from app.repositories.sessions import SessionRepository
from app.schemas.contracts import SessionCreateRequest, SessionMode, SessionSource
from app.schemas.streaming import AnalysisEventMessage, parse_stream_response
from app.services.analysis_windows import close_windows
from app.services.streaming import persist_analysis_event


@pytest.fixture()
def test_db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'window_review.db'}",
        connect_args={"check_same_thread": False},
    )
    testing_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)

    def override_db():
        with testing_session() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    yield testing_session
    app.dependency_overrides.clear()
    engine.dispose()


def _create_edge_session(db):
    return SessionRepository(db).create(
        SessionCreateRequest(
            source=SessionSource.CAMERA,
            mode=SessionMode.LIVE,
            model_id="causal_edge_live",
        ),
        "causal_edge_live",
    )


def _review_event(
    session_id: str,
    event_id: str,
    *,
    start_ms: int,
    end_ms: int,
    timestamp_ms: int,
    status: str = "REVIEWED",
    caption: str | None = "Official reviewed summary.",
    n_changed: int = 1,
    n_people: int = 1,
    n_unclear: int = 0,
) -> AnalysisEventMessage:
    return AnalysisEventMessage(
        stream_id=session_id,
        frame_index=timestamp_ms // 250,
        timestamp_ms=timestamp_ms,
        event_id=event_id,
        event_type="scene_caption",
        model_id="causal_edge_live",
        start_ms=start_ms,
        end_ms=end_ms,
        caption=caption,
        payload={
            "source": "window_review_v1",
            "status": status,
            "n_people": n_people,
            "n_changed": n_changed,
            "n_unclear": n_unclear,
        },
    )


def _summary_event(
    session_id: str,
    event_id: str,
    *,
    start_ms: int,
    end_ms: int,
    caption: str,
    people: list[dict] | None = None,
) -> AnalysisEventMessage:
    return AnalysisEventMessage(
        stream_id=session_id,
        frame_index=end_ms // 250,
        timestamp_ms=end_ms,
        event_id=event_id,
        event_type="scene_caption",
        model_id="causal_edge_live",
        start_ms=start_ms,
        end_ms=end_ms,
        caption=caption,
        payload={"source": "scene_summary_v2", "people": people if people is not None else []},
    )


@pytest.mark.asyncio
async def test_window_review_and_reviewed_action_persist_through_get_endpoint(test_db):
    live_people = [{"track_id": 3, "actions": [{"action": "sit_down", "t_sec": 4.0}]}]
    with test_db() as db:
        session = _create_edge_session(db)
        sid = session.id
        persist_analysis_event(
            db,
            session,
            _summary_event(
                sid,
                "live-summary-0",
                start_ms=0,
                end_ms=15_000,
                caption="Live reference summary.",
                people=live_people,
            ),
        )
        persist_analysis_event(
            db,
            session,
            AnalysisEventMessage(
                stream_id=sid,
                frame_index=120,
                timestamp_ms=30_000,
                event_id="reviewed-action-1",
                event_type="action_event",
                model_id="causal_edge_live",
                start_ms=2_000,
                end_ms=8_000,
                caption="Person #3 picked up a bottle.",
                payload={
                    "track_id": "E3",
                    "action": "person_picks_up_object",
                    "action_conf": 0.91,
                    "stage": "reviewed",
                    "live_action": "unknown",
                    "changed": True,
                    "faithful": True,
                },
            ),
        )
        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "review-0",
                start_ms=0,
                end_ms=15_000,
                timestamp_ms=30_000,
                status="REVIEWED",
                caption="  Official reviewed summary.  ",
                n_changed=1,
            ),
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get(f"/api/v1/sessions/{sid}/analysis-windows")
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["start_ms"] == 0
    assert item["end_ms"] == 15_000
    assert item["status"] == "HAS_ACTIONS"
    assert item["summary_text"] == "Live reference summary."
    assert item["summary_people"] == live_people
    assert item["review_status"] == "REVIEWED"
    assert item["review_text"] == "Official reviewed summary."
    assert item["review_changed"] == 1
    assert len(item["action_ids"]) == 1
    action = body["actions"][item["action_ids"][0]]
    assert action["action_label"] == "person_picks_up_object"
    assert action["live_action_label"] == "unknown"


@pytest.mark.asyncio
async def test_failed_review_and_no_downgrade_from_reviewed(test_db):
    with test_db() as db:
        session = _create_edge_session(db)
        sid = session.id
        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "review-failed-0",
                start_ms=0,
                end_ms=15_000,
                timestamp_ms=30_000,
                status="FAILED",
                caption=None,
                n_changed=0,
            ),
        )
        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "review-ok-1",
                start_ms=15_000,
                end_ms=30_000,
                timestamp_ms=45_000,
                status="REVIEWED",
                caption="Window 1 official text.",
                n_changed=2,
            ),
        )
        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "review-late-failed-1",
                start_ms=15_000,
                end_ms=30_000,
                timestamp_ms=60_000,
                status="FAILED",
                caption=None,
                n_changed=0,
            ),
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        items = (await ac.get(f"/api/v1/sessions/{sid}/analysis-windows")).json()["items"]
    assert len(items) == 2
    assert items[0]["review_status"] == "FAILED"
    assert items[0]["review_text"] is None
    assert items[0]["review_changed"] is None
    assert items[1]["review_status"] == "REVIEWED"
    assert items[1]["review_text"] == "Window 1 official text."
    assert items[1]["review_changed"] == 2

    # A FAILED window can still be upgraded by a later REVIEWED event.
    with test_db() as db:
        session = SessionRepository(db).get(sid)
        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "review-retry-ok-0",
                start_ms=0,
                end_ms=15_000,
                timestamp_ms=75_000,
                status="REVIEWED",
                caption="Window 0 recovered.",
                n_changed=1,
            ),
        )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        items_after = (await ac.get(f"/api/v1/sessions/{sid}/analysis-windows")).json()["items"]
    assert items_after[0]["review_status"] == "REVIEWED"
    assert items_after[0]["review_text"] == "Window 0 recovered."
    assert items_after[0]["review_changed"] == 1


def test_review_event_replay_is_idempotent_and_invalid_status_raises(test_db):
    with test_db() as db:
        session = _create_edge_session(db)
        sid = session.id
        event = _review_event(
            sid,
            "review-replay-0",
            start_ms=0,
            end_ms=15_000,
            timestamp_ms=25_000,
            status="REVIEWED",
            caption="First official text.",
            n_changed=1,
        )
        persist_analysis_event(db, session, event)
        persist_analysis_event(db, session, event)

        events = db.query(CaptionEventModel).filter_by(session_id=sid).all()
        assert len(events) == 1
        assert session.last_event_index == 0
        window = db.query(AnalysisWindowModel).filter_by(session_id=sid).one()
        assert window.review_status == "REVIEWED"
        assert window.review_text == "First official text."

        invalid = _review_event(
            sid,
            "review-invalid-0",
            start_ms=0,
            end_ms=15_000,
            timestamp_ms=30_000,
            status="PENDING",
            caption="Invalid.",
        )
        with pytest.raises(ValueError, match="Invalid window review status"):
            persist_analysis_event(db, session, invalid)
        db.rollback()

        oversized = _review_event(
            sid,
            "review-oversized-0",
            start_ms=0,
            end_ms=20_000,
            timestamp_ms=30_000,
            status="REVIEWED",
            caption="Too wide.",
        )
        with pytest.raises(ValueError, match="15-second analysis window"):
            persist_analysis_event(db, session, oversized)
        db.rollback()
        assert db.query(AnalysisWindowModel).filter_by(session_id=sid).count() == 1


def test_live_summary_then_review_then_later_windows_stay_15s_aligned(test_db):
    with test_db() as db:
        session = _create_edge_session(db)
        sid = session.id
        persist_analysis_event(
            db,
            session,
            _summary_event(sid, "sum-0", start_ms=0, end_ms=15_000, caption="Live window 0."),
        )
        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "rev-0",
                start_ms=0,
                end_ms=15_000,
                timestamp_ms=22_000,
                status="REVIEWED",
                caption="Reviewed window 0.",
                n_changed=0,
            ),
        )
        close_windows(db, sid, 22_000)
        db.commit()
        close_windows(db, sid, 30_000)
        db.commit()
        persist_analysis_event(
            db,
            session,
            _summary_event(sid, "sum-1", start_ms=15_000, end_ms=30_000, caption="Live window 1."),
        )
        close_windows(db, sid, 45_000)
        db.commit()

        windows = (
            db.query(AnalysisWindowModel)
            .filter_by(session_id=sid)
            .order_by(AnalysisWindowModel.window_index)
            .all()
        )
        assert [(w.window_index, w.start_ms, w.end_ms) for w in windows] == [
            (0, 0, 15_000),
            (1, 15_000, 30_000),
            (2, 30_000, 45_000),
        ]
        assert windows[0].summary_text == "Live window 0."
        assert windows[0].review_status == "REVIEWED"
        assert windows[0].review_text == "Reviewed window 0."
        assert windows[0].review_changed == 0


def test_short_last_window_review_creates_and_updates_tail_window(test_db):
    with test_db() as db:
        session = _create_edge_session(db)
        sid = session.id
        close_windows(db, sid, 15_000)
        db.commit()

        persist_analysis_event(
            db,
            session,
            _review_event(
                sid,
                "rev-tail",
                start_ms=15_000,
                end_ms=22_000,
                timestamp_ms=22_000,
                status="REVIEWED",
                caption="Final short window.",
                n_changed=1,
            ),
        )
        close_windows(db, sid, 22_001, final=True)
        db.commit()

        windows = (
            db.query(AnalysisWindowModel)
            .filter_by(session_id=sid)
            .order_by(AnalysisWindowModel.window_index)
            .all()
        )
        assert [(w.window_index, w.start_ms, w.end_ms) for w in windows] == [
            (0, 0, 15_000),
            (1, 15_000, 22_000),
        ]
        assert windows[1].review_status == "REVIEWED"
        assert windows[1].review_text == "Final short window."
        assert windows[1].review_changed == 1


def test_observation_round_trip_preserves_roster_and_person_identity_fields():
    raw = {
        "type": "observation",
        "stream_id": "s-1",
        "frame_index": 10,
        "timestamp_ms": 5_000,
        "persons": [
            {
                "track_id": "E3",
                "generation": 0,
                "bbox": [0.1, 0.2, 0.6, 0.9],
                "bbox_timestamp_ms": 5_000,
                "first_seen_ms": 1_000,
                "reacquired": True,
            }
        ],
        "number_of_persons_detected": 1,
        "roster": [
            {"track_id": "E3", "status": "visible", "first_seen_ms": 1_000, "last_seen_ms": 5_000},
            {"track_id": "E1", "status": "left", "first_seen_ms": 0, "last_seen_ms": 3_500},
        ],
    }
    parsed = parse_stream_response(json.dumps(raw))
    dumped = parsed.model_dump(mode="json")
    assert dumped["persons"][0]["first_seen_ms"] == 1_000
    assert dumped["persons"][0]["reacquired"] is True
    assert dumped["roster"] == raw["roster"]

    # Defaults remain backward-compatible when omitted.
    minimal = {
        "type": "observation",
        "stream_id": "s-1",
        "frame_index": 1,
        "timestamp_ms": 500,
        "persons": [
            {
                "track_id": "E3",
                "generation": 0,
                "bbox": [0.1, 0.2, 0.6, 0.9],
                "bbox_timestamp_ms": 500,
            }
        ],
        "number_of_persons_detected": 1,
    }
    minimal_dumped = parse_stream_response(json.dumps(minimal)).model_dump(mode="json")
    assert minimal_dumped["persons"][0]["first_seen_ms"] is None
    assert minimal_dumped["persons"][0]["reacquired"] is False
    assert minimal_dumped["roster"] == []


def test_migration_0017_upgrade_and_downgrade_on_sqlite(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'mig_0017.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    try:
        command.upgrade(config, "0016_window_evidence")
        engine = create_engine(database_url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sessions (id, source, mode, status, model_version, created_at) "
                    "VALUES ('s1', 'CAMERA', 'LIVE', 'ACTIVE', 'causal_edge_live', '2026-01-01')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO analysis_windows "
                    "(id, session_id, window_index, start_ms, end_ms, status) "
                    "VALUES ('w1', 's1', 0, 0, 15000, 'NO_MATCH')"
                )
            )
        command.upgrade(config, "0017_window_review")

        window_cols = {c["name"] for c in inspect(engine).get_columns("analysis_windows")}
        action_cols = {c["name"] for c in inspect(engine).get_columns("action_events")}
        assert {"review_status", "review_text", "review_changed"}.issubset(window_cols)
        assert "live_action_label" in action_cols

        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE analysis_windows SET review_status = 'REVIEWED', "
                    "review_text = 'ok', review_changed = 1 WHERE id = 'w1'"
                )
            )
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                text("UPDATE analysis_windows SET review_status = 'INVALID' WHERE id = 'w1'")
            )

        command.downgrade(config, "0016_window_evidence")
        window_cols_after = {c["name"] for c in inspect(engine).get_columns("analysis_windows")}
        action_cols_after = {c["name"] for c in inspect(engine).get_columns("action_events")}
        assert not ({"review_status", "review_text", "review_changed"} & window_cols_after)
        assert "live_action_label" not in action_cols_after
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM analysis_windows")).scalar_one() == 1
        engine.dispose()
    finally:
        get_settings.cache_clear()
