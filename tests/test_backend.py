import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from alembic import command
from app.api.v1.routes import get_ai_client
from app.api.v1.streaming import get_ai_stream_client
from app.api.v1.video import get_windows, job_data
from app.core.config import Settings
from app.core.errors import AppError
from app.database.session import Base, get_db
from app.main import app
from app.models.caption import CaptionEventModel
from app.models.user import UserModel
from app.models.video_analysis import AnalysisWindowModel, EvidenceImageModel, ProvisionalCaptionModel, VideoJobModel
from app.repositories.sessions import SessionRepository
from app.schemas.contracts import (
    ModelCatalogResponse,
    ModelInfoResponse,
    SessionCreateRequest,
    SessionMode,
    SessionSource,
    SessionStatus,
    UtcDatetime,
    ensure_utc,
)
from app.schemas.streaming import (
    AnalysisEventMessage,
    CaptionMessage,
    DetectedPerson,
    parse_stream_response,
)
from app.services.analysis_windows import store_action
from app.services.auth import current_user, verify_access_token
from app.services.session_reconciliation import reconcile_sessions
from app.services.streaming import persist_analysis_event, persist_caption_event
from app.services.video_worker import save_results, set_state, write_evidence


def test_cors_origins_load_from_comma_separated_dotenv(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("CORS_ALLOWED_ORIGINS=http://localhost:5173,http://127.0.0.1:5173\n")
    settings = Settings(_env_file=dotenv)
    assert settings.cors_allowed_origins == ["http://localhost:5173", "http://127.0.0.1:5173"]


@pytest.mark.asyncio
async def test_supabase_auth_requires_token():
    settings = Settings(
        AUTH_MODE="supabase", SUPABASE_URL="https://example.supabase.co",
        SUPABASE_PUBLISHABLE_KEY="public-test-key", _env_file=None,
    )
    with pytest.raises(AppError) as error:
        await verify_access_token(None, settings)
    assert error.value.status_code == 401


@pytest.mark.asyncio
async def test_supabase_auth_uses_verified_user_response(monkeypatch):
    import app.services.auth as auth_module

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/auth/v1/user"
        assert request.headers["Authorization"] == "Bearer user-token"
        assert request.headers["apikey"] == "public-test-key"
        return httpx.Response(200, json={"id": "verified-user"})

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient
    monkeypatch.setattr(auth_module.httpx, "AsyncClient", lambda **kwargs: original_client(transport=transport, **kwargs))
    settings = Settings(AUTH_MODE="supabase", SUPABASE_URL="https://example.supabase.co",
                        SUPABASE_PUBLISHABLE_KEY="public-test-key", _env_file=None)
    assert await verify_access_token("user-token", settings) == "verified-user"


@pytest.mark.asyncio
async def test_supabase_auth_outage_is_not_reported_as_invalid_login(monkeypatch):
    import app.services.auth as auth_module

    transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    original_client = httpx.AsyncClient
    monkeypatch.setattr(auth_module.httpx, "AsyncClient", lambda **kwargs: original_client(transport=transport, **kwargs))
    settings = Settings(AUTH_MODE="supabase", SUPABASE_URL="https://example.supabase.co",
                        SUPABASE_PUBLISHABLE_KEY="public-test-key", _env_file=None)
    with pytest.raises(AppError) as error:
        await verify_access_token("user-token", settings)
    assert error.value.code == "AUTH_UNAVAILABLE"


@pytest.mark.asyncio
async def test_user_only_sees_and_changes_owned_sessions(test_db):
    with test_db() as db:
        now = datetime.now(UTC)
        for user_id in ("user-a", "user-b"):
            db.add(UserModel(id=user_id, email_normalized=f"{user_id}@example.com",
                             status="active", email_verified_at=now, created_at=now, updated_at=now))
        db.commit()
    app.dependency_overrides[current_user] = lambda: "user-a"
    async with await async_client() as ac:
        first = await ac.post("/api/v1/sessions", json={
            "source": "DEMO", "mode": "DEMO", "scenario_id": "cup_interaction",
        })
        assert first.status_code == 200
        first_id = first.json()["session_id"]
        app.dependency_overrides[current_user] = lambda: "user-b"
        second = await ac.post("/api/v1/sessions", json={
            "source": "DEMO", "mode": "DEMO", "scenario_id": "cup_interaction",
        })
        assert second.status_code == 200
        listed = (await ac.get("/api/v1/sessions")).json()
        assert listed["total"] == 1
        assert listed["items"][0]["session_id"] == second.json()["session_id"]
        assert (await ac.get(f"/api/v1/sessions/{first_id}")).status_code == 404
        assert (await ac.get(f"/api/v1/sessions/{first_id}/caption-events")).status_code == 404
        assert (await ac.delete(f"/api/v1/sessions/{first_id}")).status_code == 404


def test_websocket_rejects_another_users_session(test_db, monkeypatch):
    import app.api.v1.streaming as streaming_routes

    with test_db() as db:
        now = datetime.now(UTC)
        db.add(UserModel(id="owner-a", email_normalized="owner-a@example.com",
                         status="active", email_verified_at=now, created_at=now, updated_at=now))
        db.commit()
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="full075"), "full075", "owner-a",
        )
        session_id = session.id

    async def other_user(_websocket, _settings):
        return "owner-b"

    monkeypatch.setattr(streaming_routes, "websocket_user", other_user)
    with TestClient(app) as ac, ac.websocket_connect(f"/api/v1/streams/{session_id}") as ws:
        assert ws.receive_json()["code"] == "SESSION_NOT_FOUND"


@pytest.mark.asyncio
async def test_reconciliation_closes_only_missing_old_live_sessions(test_db, monkeypatch):
    import app.services.session_reconciliation as reconciliation

    monkeypatch.setattr(reconciliation, "SessionLocal", test_db)
    with test_db() as db:
        old = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="full075"), "full075",
        )
        recent = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="full075"), "full075",
        )
        old.created_at = datetime.now(UTC) - timedelta(hours=1)
        db.commit()
        old_id, recent_id = old.id, recent.id

    class EmptyAI:
        async def active_session_ids(self):
            return set()

    assert await reconcile_sessions(Settings(_env_file=None), EmptyAI()) == 1
    with test_db() as db:
        assert SessionRepository(db).get(old_id).status == SessionStatus.FAILED
        assert SessionRepository(db).get(recent_id).status == SessionStatus.ACTIVE


def test_observation_contract_keeps_caption_and_normalized_bbox():
    payload = {
        "type": "observation", "stream_id": "s", "frame_index": 3, "timestamp_ms": 1500,
        "persons": [{"track_id": "P0", "generation": 0, "bbox": [0.1, 0.2, 0.8, 0.9], "bbox_timestamp_ms": 1500}],
        "number_of_persons_detected": 1,
        "caption": {"type": "caption", "stream_id": "s", "event_id": "e", "start_ms": 0, "end_ms": 1500, "caption": "A person walks.", "model_id": "full075", "is_mock": False},
    }
    parsed = parse_stream_response(json.dumps(payload))
    assert parsed.type == "observation" and parsed.caption.caption == "A person walks."
    payload["persons"][0]["bbox"] = [0.8, 0.2, 0.1, 0.9]
    with pytest.raises(ValueError):
        parse_stream_response(json.dumps(payload))


@pytest.mark.asyncio
async def test_selected_model_profile_is_saved_and_unavailable_model_is_rejected(test_db):
    class SelectingAI:
        async def get_models(self):
            return ModelCatalogResponse.model_validate({"items": [
                {"model_id": "scratch110k", "name": "Scratch110k", "available": True,
                 "loaded": False, "streaming_ready": True, "sample_frames": 16,
                 "frame_interval_ms": 250, "window_ms": 4000,
                 "inference_interval_ms": 4000, "output_types": ["caption"]},
                {"model_id": "full075", "name": "Full075", "available": False,
                 "loaded": False, "streaming_ready": False, "sample_frames": 4,
                 "frame_interval_ms": 500, "window_ms": 1500,
                 "inference_interval_ms": 3000, "output_types": ["caption"]},
                {"model_id": "pbl6:s2vt_scratch", "name": "Retired model", "available": True,
                 "loaded": False, "streaming_ready": True, "sample_frames": 8,
                 "frame_interval_ms": 250, "window_ms": 1750,
                 "inference_interval_ms": 1500, "output_types": ["micro_step"]},
            ]})

        async def create_session(self, session_id, mode, scenario_id, model_id):
            return {"session_id": session_id, "model_version": model_id,
                    "model_id": model_id, "frame_interval_ms": 250}

    app.dependency_overrides[get_ai_client] = lambda: SelectingAI()
    async with await async_client() as ac:
        catalog = await ac.get("/api/v1/models")
        assert len(catalog.json()["items"]) == 2
        assert {item["model_id"] for item in catalog.json()["items"]} == {"full075", "scratch110k"}
        benchmarks = {item["model_id"]: item["latency_benchmark"]
                      for item in catalog.json()["items"]}
        assert benchmarks["full075"]["cpu_median_ms"] == 4082
        assert benchmarks["scratch110k"]["mps_median_ms"] == 386.20
        assert benchmarks["scratch110k"]["mps_experimental"] is False
        assert catalog.json()["items"][0]["training_evaluation"] == []
        retired = await ac.post("/api/v1/sessions", json={
            "source": "VIDEO", "mode": "LIVE", "model_id": "pbl6:s2vt_scratch",
        })
        assert retired.status_code == 422
        missing = await ac.post("/api/v1/sessions", json={
            "source": "VIDEO", "mode": "LIVE", "model_id": "full075",
        })
        assert missing.status_code == 503
        created = await ac.post("/api/v1/sessions", json={
            "source": "VIDEO", "mode": "LIVE", "model_id": "scratch110k",
        })
        assert created.status_code == 200, created.text
        assert created.json()["frame_interval_ms"] == 250
        saved = await ac.get(f"/api/v1/sessions/{created.json()['session_id']}")
        assert saved.json()["model_id"] == "scratch110k"


def test_analysis_event_relay_and_history(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="scratch110k"), "scratch110k"
        )
        sid = session.id

    class EventUpstream:
        def __init__(self):
            self.frame = None
            self.stage = 0

        async def send(self, payload):
            self.frame = json.loads(payload)
            self.stage = 0

        async def recv(self):
            self.stage += 1
            if self.stage == 1:
                return json.dumps({"type": "analysis_event", "stream_id": sid,
                    "frame_index": self.frame["frame_index"],
                    "timestamp_ms": self.frame["timestamp_ms"],
                    "event_id": "chapter-1", "event_type": "chapter_summary",
                    "model_id": "scratch110k", "start_ms": 0,
                    "end_ms": self.frame["timestamp_ms"], "caption": "Một người đi bộ",
                    "payload": {"title_vi": "Một người đi bộ", "num_steps": 3}})
            return json.dumps({"type": "no_event", "stream_id": sid,
                "frame_index": self.frame["frame_index"],
                "timestamp_ms": self.frame["timestamp_ms"]})

    class EventStream:
        @asynccontextmanager
        async def connect(self, _sid):
            yield EventUpstream()

    app.dependency_overrides[get_ai_stream_client] = lambda: EventStream()
    with TestClient(app) as ac:
        with ac.websocket_connect(f"/api/v1/streams/{sid}") as ws:
            ws.send_json({"type": "frame", "stream_id": sid, "frame_index": 0,
                          "timestamp_ms": 1750, "image_b64": "AA=="})
            assert ws.receive_json()["event_type"] == "chapter_summary"
            assert ws.receive_json()["type"] == "no_event"
        history = ac.get(f"/api/v1/sessions/{sid}/caption-events").json()
        assert history["total"] == 1
        assert history["items"][0]["event_payload"]["num_steps"] == 3


def test_model_session_filter_and_event_latency_are_persisted(test_db):
    with test_db() as db:
        first = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="scratch110k"), "scratch110k"
        )
        SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="full075"), "full075"
        )
        second = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE,
                                 model_id="scratch110k"), "scratch110k"
        )
        legacy = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE),
            "scratch110k",
        )
        persist_analysis_event(db, first, AnalysisEventMessage(
            stream_id=first.id, frame_index=4, timestamp_ms=1750,
            event_id="micro-step-1", event_type="micro_step",
            model_id="scratch110k", start_ms=0, end_ms=1750,
            caption="Một người đi bộ", payload={
                "latency_ms": 26.4, "model_latency_ms": 11.8, "confidence": 0.8,
            },
        ))
        ids = {first.id, second.id, legacy.id}

    with TestClient(app) as ac:
        page = ac.get("/api/v1/sessions", params={"model_id": "scratch110k", "limit": 1})
        assert page.status_code == 200
        assert page.json()["total"] == 3
        assert page.json()["items"][0]["session_id"] in ids
        page_two = ac.get("/api/v1/sessions", params={
            "model_id": "scratch110k", "limit": 1, "offset": 1,
        })
        assert page_two.json()["total"] == 3
        page_three = ac.get("/api/v1/sessions", params={
            "model_id": "scratch110k", "limit": 1, "offset": 2,
        })
        assert {page.json()["items"][0]["session_id"],
                page_two.json()["items"][0]["session_id"],
                page_three.json()["items"][0]["session_id"]} == ids
        event = ac.get(f"/api/v1/sessions/{first.id}/caption-events").json()["items"][0]
        assert event["event_type"] == "micro_step"
        assert event["inference_ms"] == 11.8
        assert event["processing_delay_ms"] == 26.4


def test_causal_edge_events_are_saved_with_track_details(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="causal_edge_live"), "causal_edge_live",
        )
        persist_analysis_event(db, session, AnalysisEventMessage(
            stream_id=session.id, frame_index=4, timestamp_ms=1000,
            event_id="edge-person-1", event_type="person_caption",
            model_id="causal_edge_live", start_ms=0, end_ms=1000,
            caption="A person stands by the counter.",
            payload={"track_id": "E7", "action": "unknown", "clarity": "high"},
        ))
        persist_analysis_event(db, session, AnalysisEventMessage(
            stream_id=session.id, frame_index=16, timestamp_ms=4000,
            event_id="edge-action-1", event_type="action_event",
            model_id="causal_edge_live", start_ms=0, end_ms=4000,
            caption="Person #7 is by the counter.",
            payload={"track_id": "E7", "action": "unknown", "faithful": True},
        ))
        session_id = session.id

    with test_db() as db:
        saved = db.query(CaptionEventModel).filter_by(session_id=session_id).order_by(CaptionEventModel.event_index).all()
        assert [event.event_type for event in saved] == ["person_caption", "action_event"]
        assert [event.event_index for event in saved] == [0, 1]
        assert json.loads(saved[1].event_payload)["track_id"] == "E7"


def test_edge_video_shows_provisional_caption_then_confirmed_action(test_db, monkeypatch):
    import app.services.video_worker as worker

    monkeypatch.setattr(worker, "SessionLocal", test_db)
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="causal_edge_live"), "causal_edge_live",
        )
        job = VideoJobModel(id="edge-job", session_id=session.id, status="PROCESSING",
                            total_bytes=100, uploaded_bytes=100, progress_ms=1000)
        db.add(job)
        preliminary = AnalysisEventMessage(
            stream_id=session.id, frame_index=4, timestamp_ms=1000,
            event_id="edge-person-1", event_type="person_caption",
            model_id="causal_edge_live", start_ms=0, end_ms=1000,
            caption="A person stands by the counter.", payload={"track_id": "E7"},
        )
        db.commit()
        session_id = session.id

    save_results("edge-job", session_id, 4, 1000, [preliminary])
    save_results("edge-job", session_id, 4, 1000, [preliminary])
    with test_db() as db:
        response = get_windows(session_id, db, None)
        assert len(response["provisional"]) == 1
        assert response["provisional"][0]["at_ms"] == 1000
        assert response["actions"] == {}
        assert db.query(ProvisionalCaptionModel).filter_by(session_id=session_id).count() == 1
        final_action = AnalysisEventMessage(
            stream_id=session_id, frame_index=20, timestamp_ms=5000,
            event_id="edge-action-1", event_type="action_event",
            model_id="causal_edge_live", start_ms=1000, end_ms=4000,
            caption="Person #7 serves a drink.", payload={"track_id": "E7"},
        )
    save_results("edge-job", session_id, 20, 5000, [final_action], final=True)
    set_state("edge-job", "COMPLETED")
    with test_db() as db:
        response = get_windows(session_id, db, None)
        assert response["provisional"] == []
        assert len(response["actions"]) == 1
        assert db.query(ProvisionalCaptionModel).filter_by(session_id=session_id).count() == 0


def test_edge_v2_scene_summary_persists_in_completed_window(test_db, monkeypatch):
    import app.services.video_worker as worker

    monkeypatch.setattr(worker, "SessionLocal", test_db)
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="causal_edge_live"), "causal_edge_live",
        )
        session_id = session.id
        db.add(VideoJobModel(id="summary-job", session_id=session_id, status="PROCESSING",
                             total_bytes=100, uploaded_bytes=100, progress_ms=0))
        db.commit()

    summary = AnalysisEventMessage(
        stream_id=session_id, frame_index=60, timestamp_ms=15000,
        event_id="edge-summary-1", event_type="scene_caption",
        model_id="causal_edge_live", start_ms=0, end_ms=15000,
        caption="One person sat at a table.",
        payload={"source": "scene_summary_v2", "people": [
            {"track_id": 7, "actions": [{"action": "sit_down", "t_sec": 3.0}]},
        ]},
    )
    save_results("summary-job", session_id, 60, 15000, [summary])
    set_state("summary-job", "COMPLETED")
    with test_db() as db:
        response = get_windows(session_id, db, None)
        assert len(response["items"]) == 1
        assert response["items"][0]["summary_text"] == "One person sat at a table."
        assert response["items"][0]["summary_people"][0]["actions"][0]["t_sec"] == 3.0
        assert response["actions"] == {}


def test_edge_v2_live_summary_persists_before_window_close(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE,
                                 model_id="causal_edge_live"), "causal_edge_live",
        )
        persist_analysis_event(db, session, AnalysisEventMessage(
            stream_id=session.id, frame_index=60, timestamp_ms=15000,
            event_id="live-summary-1", event_type="scene_caption",
            model_id="causal_edge_live", start_ms=0, end_ms=15000,
            caption="One person sat at a table.",
            payload={"source": "scene_summary_v2", "people": []},
        ))
        window = db.query(AnalysisWindowModel).filter_by(session_id=session.id).one()
        assert window.summary_text == "One person sat at a table."


@pytest.mark.asyncio
async def test_edge_evidence_requires_selected_action_and_matching_box(test_db, monkeypatch):
    import app.services.video_worker as worker

    monkeypatch.setattr(worker, "SessionLocal", test_db)
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="causal_edge_live"), "causal_edge_live",
        )
        db.add(VideoJobModel(id="policy-job", session_id=session.id, status="PROCESSING",
                             total_bytes=100, uploaded_bytes=100,
                             target_actions=["person_picks_up_object"]))
        store_action(db, session.id, AnalysisEventMessage(
            stream_id=session.id, frame_index=1, timestamp_ms=1000,
            event_id="standing-action", event_type="action_event",
            model_id="causal_edge_live", start_ms=0, end_ms=0,
            caption="Person #7 stands up.",
            payload={"track_id": "E7", "action": "person_stands_up", "action_conf": 0.92},
        ))
        db.commit()
        session_id = session.id

    @asynccontextmanager
    async def fake_samples(*_args, **_kwargs):
        yield None

    async def fake_frames(_reader):
        yield b"jpeg"

    written = []

    async def fake_write(_settings, _key, _frame, box):
        written.append(box)
        return 4

    monkeypatch.setattr(worker, "sampled_frames", fake_samples)
    monkeypatch.setattr(worker, "jpeg_frames", fake_frames)
    monkeypatch.setattr(worker, "write_webp", fake_write)
    settings = Settings(_env_file=None)
    await write_evidence(settings, Path("unused"), session_id, 1000, 0, {})
    assert written == []

    with test_db() as db:
        db.get(VideoJobModel, "policy-job").target_actions = ["person_stands_up"]
        db.commit()
    await write_evidence(settings, Path("unused"), session_id, 1000, 0, {})
    assert written == []

    box = (0.1, 0.2, 0.8, 0.9)
    await write_evidence(settings, Path("unused"), session_id, 1000, 0,
                         {("E7", 0): [(0, box)], ("E7", None): [(0, box)]})
    assert written == [box]
    with test_db() as db:
        assert db.query(EvidenceImageModel).count() == 1


@pytest.mark.asyncio
async def test_live_edge_evidence_uses_session_actions_and_person_box(test_db, monkeypatch, tmp_path):
    import app.services.live_evidence as live

    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE,
                                 model_id="causal_edge_live",
                                 target_actions=["person_picks_up_object"]),
            "causal_edge_live",
        )
        store_action(db, session.id, AnalysisEventMessage(
            stream_id=session.id, frame_index=1, timestamp_ms=1000,
            event_id="live-standing", event_type="action_event",
            model_id="causal_edge_live", start_ms=0, end_ms=1000,
            caption="Person #7 stands up.",
            payload={"track_id": "E7", "action": "person_stands_up"},
        ))
        db.commit()
        session_id = session.id

    written = []

    async def fake_write(_settings, _key, _frame, box):
        written.append(box)
        return 4

    monkeypatch.setattr(live, "write_webp", fake_write)
    live._candidates.clear()
    settings = Settings(VIDEO_STORAGE_DIR=str(tmp_path), _env_file=None)
    try:
        person = DetectedPerson(track_id="E7", generation=0,
                                bbox=(0.1, 0.2, 0.8, 0.9), bbox_timestamp_ms=500)
        await live.remember_frame(session_id, 500, "aGVsbG8=", [person], edge_settings=settings)
        with test_db() as db:
            await live.save_live_image(db, settings, session_id, "live-standing")
            assert db.query(EvidenceImageModel).count() == 0
            session = SessionRepository(db).get(session_id)
            session.target_actions = ["person_stands_up"]
            db.commit()
            live._candidates.clear()
            await live.save_live_image(db, settings, session_id, "live-standing")
            assert db.query(EvidenceImageModel).count() == 1
        assert written == [person.bbox]
        live.clear_live_frames(settings, session_id)
        assert not (tmp_path / "live-frames" / session_id).exists()
    finally:
        live._candidates.clear()


@pytest.mark.asyncio
async def test_live_edge_rejects_invalid_target_actions(test_db):
    async with await async_client() as ac:
        bad_label = await ac.post("/api/v1/sessions", json={
            "source": "CAMERA", "mode": "LIVE", "model_id": "causal_edge_live",
            "target_actions": ["unknown"],
        })
        wrong_model = await ac.post("/api/v1/sessions", json={
            "source": "CAMERA", "mode": "LIVE", "model_id": "scratch110k",
            "target_actions": ["person_stands_up"],
        })
    assert bad_label.status_code == 422
    assert wrong_model.status_code == 422


@pytest.mark.asyncio
async def test_completion_persists_final_chapter_from_ai(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="scratch110k"),
            "scratch110k",
        )
        sid = session.id

    class FinalAI:
        async def delete_session(self, session_id):
            return {"analysis_events": [{
                "type": "analysis_event", "stream_id": session_id,
                "frame_index": 8, "timestamp_ms": 2000,
                "event_id": "final-chapter", "event_type": "chapter_summary",
                "model_id": "scratch110k", "start_ms": 0,
                "end_ms": 2000, "caption": "Tóm tắt chương",
                "payload": {"title_vi": "Tóm tắt chương"},
            }]}

    app.dependency_overrides[get_ai_client] = lambda: FinalAI()
    async with await async_client() as ac:
        assert (await ac.delete(f"/api/v1/sessions/{sid}")).status_code == 200
        history = (await ac.get(f"/api/v1/sessions/{sid}/caption-events")).json()
        assert history["total"] == 1
        assert history["items"][0]["event_type"] == "chapter_summary"


@pytest.mark.asyncio
async def test_completion_retries_after_ai_outage(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="scratch110k"),
            "scratch110k",
        )
        sid = session.id

    class RecoveringAI:
        attempts = 0

        async def delete_session(self, session_id):
            self.attempts += 1
            if self.attempts == 1:
                raise AppError("AI_SERVICE_UNAVAILABLE", "AI offline.", 503)
            return {"analysis_events": [{
                "type": "analysis_event", "stream_id": session_id,
                "frame_index": 8, "timestamp_ms": 2000,
                "event_id": "recovered-chapter", "event_type": "chapter_summary",
                "model_id": "scratch110k", "start_ms": 0,
                "end_ms": 2000, "caption": "Chương cuối",
                "payload": {"title_vi": "Chương cuối"},
            }]}

    ai = RecoveringAI()
    app.dependency_overrides[get_ai_client] = lambda: ai
    async with await async_client() as ac:
        first = (await ac.delete(f"/api/v1/sessions/{sid}")).json()
        assert first["finalization_pending"] is True
        assert (await ac.get(f"/api/v1/sessions/{sid}")).json()["finalization_pending"] is True
        second = (await ac.delete(f"/api/v1/sessions/{sid}")).json()
        assert second["finalization_pending"] is False
        assert (await ac.get(f"/api/v1/sessions/{sid}/caption-events")).json()["total"] == 1


def test_caption_subject_round_trips_through_persistence(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE), "full075"
        )
        message = CaptionMessage(
            stream_id=session.id, event_id="person-event", start_ms=0, end_ms=1500,
            caption="A person walks.", model_id="full075", subject_track_id="P1",
            subject_generation=0,
        )
        saved = persist_caption_event(db, session, 3, message)
        assert saved.subject_track_id == "P1" and saved.subject_generation == 0
        from app.services.demo import event_response

        response = event_response(saved)
        assert response.subject_track_id == "P1" and response.subject_generation == 0


class FakeAIClient:
    def __init__(self, fail_connect: bool = False) -> None:
        self.fail_connect = fail_connect
        self.calls: list[str] = []

    async def get_model_info(self) -> ModelInfoResponse:
        self.calls.append("model_info")
        if self.fail_connect:
            from app.core.errors import AppError

            raise AppError("AI_SERVICE_UNAVAILABLE", "AI Service is unavailable.", 503)
        return ModelInfoResponse(
            provider="mock",
            provider_type="MOCK",
            model_name="Mock Inference",
            model_version="mock-gru-v1",
            real_model_ready=False,
            supported_modes=[SessionMode.DEMO],
        )

    async def health_check(self) -> bool:
        return not self.fail_connect


class FakeUpstreamSocket:
    def __init__(self) -> None:
        self.frame: dict[str, object] = {}

    async def send(self, payload: str) -> None:
        self.frame = json.loads(payload)

    async def recv(self) -> str:
        return json.dumps(
            {
                "type": "caption",
                "stream_id": self.frame["stream_id"],
                "event_id": "gateway-event-1",
                "start_ms": 400,
                "end_ms": 2300,
                "caption": "A person is picking up a ball.",
                "model_id": "mock-smolvlm2-500m-v1",
                "inference_ms": 3.2,
                "processing_delay_ms": 0,
                "is_mock": True,
            }
        )


class FakeAIStreamClient:
    @asynccontextmanager
    async def connect(self, _stream_id: str):
        yield FakeUpstreamSocket()


class FakePersonUpstreamSocket(FakeUpstreamSocket):
    def __init__(self) -> None:
        super().__init__()
        self.stage = 0

    async def recv(self) -> str:
        if self.stage == 0:
            self.stage = 1
            return json.dumps({
                "type": "observation", "stream_id": self.frame["stream_id"],
                "frame_index": self.frame["frame_index"], "timestamp_ms": self.frame["timestamp_ms"],
                "persons": [{"track_id": "P0", "generation": 0, "bbox": [0.1, 0.2, 0.8, 0.9], "bbox_timestamp_ms": self.frame["timestamp_ms"]}],
                "number_of_persons_detected": 1, "caption": None,
            })
        return await super().recv()


class FakePersonStreamClient:
    @asynccontextmanager
    async def connect(self, _stream_id: str):
        yield FakePersonUpstreamSocket()


@pytest.fixture()
def test_db(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False}
    )
    testing_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.services.video_worker.SessionLocal", testing_session)

    def override_db():
        with testing_session() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    yield testing_session
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture()
def fake_ai(test_db):
    client = FakeAIClient(fail_connect=True)
    app.dependency_overrides[get_ai_client] = lambda: client
    return client


async def async_client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def create_demo(ac: AsyncClient) -> str:
    response = await ac.post(
        "/api/v1/sessions",
        json={"source": "DEMO", "mode": "DEMO", "scenario_id": "cup_interaction"},
    )
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


async def advance(ac: AsyncClient, session_id: str, cursor: int):
    return await ac.post(f"/api/v1/sessions/{session_id}/advance", json={"expected_cursor": cursor})


@pytest.mark.asyncio
async def test_demo_runs_without_ai_and_replays_requests(fake_ai: FakeAIClient):
    async with await async_client() as ac:
        session_id = await create_demo(ac)
        events = []
        for cursor in range(4):
            response = await advance(ac, session_id, cursor)
            assert response.status_code == 200, response.text
            events.append(response.json())
            replay = await advance(ac, session_id, cursor)
            assert replay.json()["event_id"] == events[-1]["event_id"]

        assert [item["decision"] for item in events] == ["WAIT", "EMIT", "REVISE", "WITHDRAW"]
        assert events[0]["caption_id"] is None
        assert [item["caption_version"] for item in events[1:]] == [1, 2, 3]
        assert events[2]["previous_event_id"] == events[1]["event_id"]
        assert events[3]["previous_event_id"] == events[2]["event_id"]
        assert not fake_ai.calls

        history = await ac.get(f"/api/v1/sessions/{session_id}/caption-events")
        assert history.json()["total"] == 3
        assert [item["decision"] for item in history.json()["items"]] == [
            "EMIT",
            "REVISE",
            "WITHDRAW",
        ]
        captions = await ac.get(f"/api/v1/sessions/{session_id}/captions")
        assert captions.json()["items"][0]["status"] == "WITHDRAWN"
        assert captions.json()["items"][0]["current_text"] is None
        assert (await advance(ac, session_id, 4)).json()["error"]["code"] == "SCENARIO_COMPLETED"


@pytest.mark.asyncio
async def test_demo_cursor_persists_and_rejects_out_of_order(fake_ai: FakeAIClient):
    async with await async_client() as ac:
        session_id = await create_demo(ac)
        assert (await advance(ac, session_id, 2)).status_code == 409
        assert (await advance(ac, session_id, 0)).status_code == 200
        session = await ac.get(f"/api/v1/sessions/{session_id}")
        assert session.json()["demo_cursor"] == 1
        assert (await advance(ac, session_id, 0)).status_code == 200
        assert (await advance(ac, session_id, 1)).status_code == 200
        page = await ac.get(
            f"/api/v1/sessions/{session_id}/caption-events",
            params={"limit": 1, "offset": 0},
        )
        assert page.json()["total"] == 1
        assert len(page.json()["items"]) == 1


@pytest.mark.asyncio
async def test_concurrent_advance_creates_one_caption_event(fake_ai: FakeAIClient):
    async with await async_client() as ac:
        session_id = await create_demo(ac)
        assert (await advance(ac, session_id, 0)).status_code == 200
        responses = await asyncio.gather(
            advance(ac, session_id, 1), advance(ac, session_id, 1)
        )
        assert all(response.status_code in {200, 409} for response in responses)
        assert any(response.status_code == 200 for response in responses)
        retry = await advance(ac, session_id, 1)
        assert retry.status_code == 200
        history = await ac.get(f"/api/v1/sessions/{session_id}/caption-events")
        assert history.json()["total"] == 1


@pytest.mark.asyncio
async def test_pause_resume_stop_and_session_isolation(fake_ai: FakeAIClient):
    async with await async_client() as ac:
        first = await create_demo(ac)
        second = await create_demo(ac)
        assert (await advance(ac, first, 0)).status_code == 200
        assert (await ac.post(f"/api/v1/sessions/{first}/pause")).status_code == 200
        assert (await advance(ac, first, 1)).status_code == 409
        assert (await advance(ac, second, 0)).status_code == 200
        assert (await ac.post(f"/api/v1/sessions/{first}/resume")).status_code == 200
        assert (await advance(ac, first, 1)).status_code == 200
        assert (await ac.delete(f"/api/v1/sessions/{first}")).status_code == 200
        assert (await ac.delete(f"/api/v1/sessions/{first}")).status_code == 200
        assert (await advance(ac, first, 2)).status_code == 409
        assert (await ac.get(f"/api/v1/sessions/{second}/caption-events")).json()["total"] == 0
        assert (await ac.get(f"/api/v1/sessions/{first}/caption-events")).json()["total"] == 1
        assert not fake_ai.calls


@pytest.mark.asyncio
async def test_live_history_survives_completion_when_ai_is_offline(test_db):
    from app.core.errors import AppError

    class OfflineAI:
        async def delete_session(self, _session_id: str) -> None:
            raise AppError("AI_SERVICE_UNAVAILABLE", "AI Service is unavailable.", 503)

    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE), "full075"
        )
        session_id = session.id
        persist_caption_event(db, session, 3, CaptionMessage(
            stream_id=session_id, event_id="saved-live-event", start_ms=0, end_ms=1500,
            caption="A person walks.", model_id="full075", subject_track_id="P0",
            subject_generation=0,
        ))

    app.dependency_overrides[get_ai_client] = lambda: OfflineAI()
    async with await async_client() as ac:
        assert (await ac.delete(f"/api/v1/sessions/{session_id}")).status_code == 200
        assert (await ac.delete(f"/api/v1/sessions/{session_id}")).json()["finalization_pending"] is True
        saved_session = (await ac.get(f"/api/v1/sessions/{session_id}")).json()
        assert saved_session["status"] == SessionStatus.COMPLETED
        assert saved_session["ended_at"] is not None
        history = (await ac.get(f"/api/v1/sessions/{session_id}/caption-events")).json()
        assert history["total"] == 1
        assert history["items"][0]["subject_track_id"] == "P0"


@pytest.mark.asyncio
async def test_live_requires_real_model_and_demo_validates_scenario(test_db):
    ai = FakeAIClient()
    app.dependency_overrides[get_ai_client] = lambda: ai
    async with await async_client() as ac:
        live = await ac.post("/api/v1/sessions", json={"source": "CAMERA", "mode": "LIVE"})
        assert live.status_code == 503
        assert live.json()["error"]["code"] == "MODEL_NOT_READY"
        bad_demo = await ac.post(
            "/api/v1/sessions",
            json={"source": "DEMO", "mode": "DEMO", "scenario_id": "unknown"},
        )
        assert bad_demo.status_code == 422
        assert ai.calls == ["model_info"]


@pytest.mark.asyncio
async def test_demo_and_backend_ready_when_ai_offline(fake_ai: FakeAIClient):
    async with await async_client() as ac:
        session_id = await create_demo(ac)
        assert session_id
        ready = await ac.get("/readyz")
        assert ready.json() == {"status": "ready", "backend": "ONLINE", "ai_service": "OFFLINE"}


def test_migration_preserves_existing_sessions(tmp_path, monkeypatch):
    from pathlib import Path

    from app.core.config import get_settings

    database_url = f"sqlite:///{tmp_path / 'migration.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    try:
        command.upgrade(config, "0001_initial_schema")
        engine = create_engine(database_url)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO sessions (id, source, mode, status, model_version, created_at) "
                    "VALUES ('old-session', 'DEMO', 'DEMO', 'COMPLETED', 'old-model', '2026-01-01')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO sessions (id, source, mode, status, model_version, created_at) "
                    "VALUES ('open-demo', 'DEMO', 'DEMO', 'ACTIVE', 'old-model', '2026-01-01')"
                )
            )
        command.upgrade(config, "head")
        assert {"captions", "caption_events"}.issubset(inspect(engine).get_table_names())
        event_columns = {column["name"] for column in inspect(engine).get_columns("caption_events")}
        assert {
            "start_ms",
            "end_ms",
            "model_id",
            "inference_ms",
            "processing_delay_ms",
            "is_mock",
        }.issubset(event_columns)
        assert {"event_type", "event_payload"}.issubset(event_columns)
        assert {"model_id", "frame_interval_ms", "owner_id", "finalization_pending"}.issubset(
            {column["name"] for column in inspect(engine).get_columns("sessions")}
        )
        assert {"summary_text", "summary_people"}.issubset(
            {column["name"] for column in inspect(engine).get_columns("analysis_windows")}
        )
        with engine.connect() as connection:
            old = connection.execute(
                text(
                    "SELECT id, demo_cursor, last_event_index FROM sessions WHERE id = 'old-session'"
                )
            ).one()
            assert tuple(old) == ("old-session", 0, -1)
            assert tuple(connection.execute(text(
                "SELECT owner_id, finalization_pending FROM sessions WHERE id = 'old-session'"
            )).one()) == (None, 0)
            open_demo = connection.execute(
                text("SELECT status, ended_at FROM sessions WHERE id = 'open-demo'")
            ).one()
            assert open_demo[0] == "COMPLETED"
            assert open_demo[1] is not None
        engine.dispose()
    finally:
        get_settings.cache_clear()


def test_streaming_caption_persistence_is_idempotent(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE),
            "mock-smolvlm2-500m-v1",
        )
        message = CaptionMessage(
            stream_id=session.id,
            event_id="stream-event-1",
            start_ms=400,
            end_ms=2300,
            caption="A person is picking up a ball.",
            model_id="mock-smolvlm2-500m-v1",
            inference_ms=4.5,
            processing_delay_ms=2.0,
            is_mock=True,
        )

        first = persist_caption_event(db, session, 5, message)
        replay = persist_caption_event(db, session, 6, message)
        events = db.query(CaptionEventModel).all()

        assert replay.id == first.id
        assert len(events) == 1
        assert events[0].start_ms == 400
        assert events[0].end_ms == 2300
        assert events[0].model_id == "mock-smolvlm2-500m-v1"
        assert events[0].is_mock is True
        assert session.last_event_index == 0
        assert session.last_frame_index == 6


def test_websocket_gateway_forwards_and_persists_caption(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE),
            "mock-smolvlm2-500m-v1",
        )
        session_id = session.id

    app.dependency_overrides[get_ai_stream_client] = lambda: FakeAIStreamClient()
    try:
        with (
            TestClient(app) as client,
            client.websocket_connect(f"/api/v1/streams/{session_id}") as websocket,
        ):
            websocket.send_json(
                {
                    "type": "frame",
                    "stream_id": session_id,
                    "frame_index": 0,
                    "timestamp_ms": 2300,
                    "image_b64": "mock-image",
                }
            )
            response = websocket.receive_json()
            assert response["type"] == "caption"
            assert response["event_id"] == "gateway-event-1"

        with test_db() as db:
            event = db.get(CaptionEventModel, "gateway-event-1")
            assert event is not None
            assert event.session_id == session_id
            assert event.start_ms == 400
            assert event.end_ms == 2300
    finally:
        app.dependency_overrides.pop(get_ai_stream_client, None)


def test_websocket_gateway_forwards_person_before_caption(test_db):
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.CAMERA, mode=SessionMode.LIVE), "full075"
        )
        session_id = session.id
    app.dependency_overrides[get_ai_stream_client] = lambda: FakePersonStreamClient()
    try:
        with TestClient(app) as client, client.websocket_connect(f"/api/v1/streams/{session_id}") as websocket:
            websocket.send_json({"type": "frame", "stream_id": session_id, "frame_index": 0, "timestamp_ms": 2300, "image_b64": "mock-image"})
            first = websocket.receive_json()
            second = websocket.receive_json()
            assert first["type"] == "observation" and first["number_of_persons_detected"] == 1
            assert second["type"] == "caption"
        with test_db() as db:
            assert db.get(CaptionEventModel, "gateway-event-1") is not None
    finally:
        app.dependency_overrides.pop(get_ai_stream_client, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("live_source", [False, True])
async def test_long_action_keeps_only_observed_windows(test_db, monkeypatch, tmp_path, live_source):
    import app.services.live_evidence as live
    import app.services.video_worker as worker
    from app.services.analysis_windows import close_windows

    settings = Settings(VIDEO_STORAGE_DIR=str(tmp_path), _env_file=None)
    with test_db() as db:
        session = SessionRepository(db).create(SessionCreateRequest(
            source=SessionSource.CAMERA if live_source else SessionSource.VIDEO,
            mode=SessionMode.LIVE, model_id="causal_edge_live",
        ), "causal_edge_live")
        sid = session.id
        store_action(db, sid, AnalysisEventMessage(
            stream_id=sid, frame_index=120, timestamp_ms=120000, event_id="long-event",
            model_id="causal_edge_live", event_type="action_event", start_ms=0, end_ms=120000,
            caption="Person #7 stands up.", payload={
                "track_id": "E7", "action": "person_stands_up",
                "recognition_ms": [7000, 15000, 47000, 116000],
            },
        ))
        close_windows(db, sid, 120000, final=True)
        db.commit()

    async def write(_settings, _key, _frame, box):
        assert box == (0.1, 0.2, 0.8, 0.9)
        return 4

    samples = [(t, (0.1, 0.2, 0.8, 0.9)) for t in (7000, 15000, 38000, 47000, 116000, 120000)]
    if live_source:
        monkeypatch.setattr(live, "write_webp", write)
        for t, box in samples:
            person = DetectedPerson(track_id="E7", generation=0, bbox=box, bbox_timestamp_ms=t)
            await live.remember_frame(sid, t, "aGVsbG8=", [person], edge_settings=settings)
        live._candidates.clear()
        with test_db() as db:
            await live.save_live_image(db, settings, sid, "long-event")
            await live.save_live_image(db, settings, sid, "long-event")
    else:
        @asynccontextmanager
        async def reader(*args, **kwargs):
            yield None

        async def frames(_reader):
            for _ in range(121):
                yield b"jpeg"

        monkeypatch.setattr(worker, "SessionLocal", test_db)
        monkeypatch.setattr(worker, "write_webp", write)
        monkeypatch.setattr(worker, "sampled_frames", reader)
        monkeypatch.setattr(worker, "jpeg_frames", frames)
        await write_evidence(settings, Path("unused"), sid, 1000, 120, {("E7", None): samples})

    with test_db() as db:
        result = get_windows(sid, db, None)
        assert len(result["items"]) == 8
        assert len(result["actions"]) == 1
        action = next(iter(result["actions"].values()))
        assert all(item["action_ids"] == [action["id"]] for item in result["items"])
        assert [image["timestamp_ms"] for image in action["images"]] == [7000, 15000, 47000, 116000]


async def test_session_datetimes_from_sqlite_serialize_as_utc(test_db):
    async with await async_client() as ac:
        session_id = await create_demo(ac)
        response = await ac.get(f"/api/v1/sessions/{session_id}")
        assert response.status_code == 200
        payload = response.json()
        for field in ("created_at", "started_at"):
            parsed = datetime.fromisoformat(payload[field])
            assert parsed.tzinfo is not None
            assert parsed.utcoffset() == timedelta(0)


def test_utc_datetime_helper_preserves_aware_instant_and_marks_naive_as_utc():
    tz_plus_7 = timezone(timedelta(hours=7))
    aware_local = datetime(2026, 12, 16, 12, 35, 5, 322991, tzinfo=tz_plus_7)
    naive_utc = datetime(2026, 12, 16, 5, 35, 5, 322991)
    expected_utc = datetime(2026, 12, 16, 5, 35, 5, 322991, tzinfo=UTC)

    adapter = TypeAdapter(UtcDatetime)
    for value in (aware_local, naive_utc):
        normalized = ensure_utc(value)
        assert normalized == expected_utc
        assert normalized.utcoffset() == timedelta(0)

        validated = adapter.validate_python(value)
        assert validated == expected_utc
        assert validated.utcoffset() == timedelta(0)

        dumped = datetime.fromisoformat(adapter.dump_python(validated, mode="json"))
        assert dumped == expected_utc
        assert dumped.utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_video_job_file_deleted_at_is_utc_aware(test_db):
    deleted_at = datetime(2026, 12, 16, 5, 35, 5, 322991, tzinfo=UTC)
    with test_db() as db:
        session = SessionRepository(db).create(
            SessionCreateRequest(source=SessionSource.VIDEO, mode=SessionMode.LIVE,
                                 model_id="full075"),
            "full075",
        )
        db.add(
            VideoJobModel(
                id="deleted-file-job",
                session_id=session.id,
                status="COMPLETED",
                total_bytes=100,
                uploaded_bytes=100,
                file_deleted_at=deleted_at,
            )
        )
        db.commit()

    with test_db() as db:
        job = db.get(VideoJobModel, "deleted-file-job")
        data = job_data(job)
        assert data["file_deleted_at"] is not None
        assert data["file_deleted_at"].tzinfo is not None
        assert data["file_deleted_at"].utcoffset() == timedelta(0)
        assert data["file_deleted_at"] == deleted_at

    async with await async_client() as ac:
        response = await ac.get("/api/v1/video-jobs/deleted-file-job")
        assert response.status_code == 200
        parsed = datetime.fromisoformat(response.json()["file_deleted_at"])
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == timedelta(0)
        assert parsed == deleted_at
