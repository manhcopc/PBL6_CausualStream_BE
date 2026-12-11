"""Browser authentication and ownership checks for the local deployment."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings, get_settings
from app.database.session import Base, get_db
from app.main import app
from app.models.user import AuthSessionModel, UserModel
from app.services.local_auth import _RATE_WINDOWS, utcnow

ORIGIN = "https://happybeans.cloud"


@pytest.fixture()
def test_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'auth.db'}", connect_args={"check_same_thread": False})
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(engine)

    def override():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = override
    yield factory
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture()
def local_client(test_db, monkeypatch):
    settings = Settings(AUTH_MODE="local", PUBLIC_FRONTEND_URL=ORIGIN,
                        CORS_ALLOWED_ORIGINS=ORIGIN, SMTP_HOST="mail.example.test",
                        SMTP_FROM_EMAIL="noreply@example.com", SMTP_USERNAME="test",
                        SMTP_PASSWORD="test-secret", _env_file=None)
    app.dependency_overrides[get_settings] = lambda: settings
    sent: list[tuple[str, str, str]] = []

    async def capture(_settings, email, purpose, token):
        sent.append((email, purpose, token))

    monkeypatch.setattr("app.api.v1.auth.send_action_mail", capture)
    _RATE_WINDOWS.clear()
    with TestClient(app, base_url="https://api.happybeans.cloud", headers={"Origin": ORIGIN}) as client:
        yield client, sent, test_db
    app.dependency_overrides.pop(get_settings, None)
    _RATE_WINDOWS.clear()


def register_verified(client, sent, email):
    response = client.post("/api/v1/auth/register", json={"email": email})
    assert response.status_code == 202, response.text
    token = sent[-1][2]
    assert client.post("/api/v1/auth/verify-email", json={"token": token, "password": "a long test password"}).status_code == 200
    assert client.post("/api/v1/auth/verify-email", json={"token": token, "password": "a long test password"}).status_code == 400


def test_registration_requires_smtp_credentials(local_client):
    client, _sent, _db_factory = local_client
    settings = Settings(AUTH_MODE="local", PUBLIC_FRONTEND_URL=ORIGIN,
                        CORS_ALLOWED_ORIGINS=ORIGIN, SMTP_HOST="smtp.resend.com",
                        SMTP_FROM_EMAIL="noreply@mail.happybeans.cloud", _env_file=None)
    app.dependency_overrides[get_settings] = lambda: settings
    assert client.get("/api/v1/auth/config").json()["registration_enabled"] is False
    assert client.post("/api/v1/auth/register", json={"email": "person@example.com"}).status_code == 503


def login(client, email):
    response = client.post("/api/v1/auth/login", json={"email": email, "password": "a long test password"})
    assert response.status_code == 200, response.text
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "Secure" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]
    return response.json()["csrf_token"]


def test_local_auth_register_login_csrf_ownership_logout(local_client):
    client, sent, db_factory = local_client
    register_verified(client, sent, "First@example.com")
    register_verified(client, sent, "second@example.com")
    assert client.post("/api/v1/auth/login", json={"email": "first@example.com", "password": "bad"}).status_code == 401
    csrf = login(client, "first@example.com")
    assert client.get("/api/v1/auth/me").json()["email"] == "first@example.com"
    create = {"source": "DEMO", "mode": "DEMO", "scenario_id": "cup_interaction"}
    assert client.post("/api/v1/sessions", json=create).status_code == 403
    first = client.post("/api/v1/sessions", json=create, headers={"X-CSRF-Token": csrf})
    assert first.status_code == 200, first.text
    first_id = first.json()["session_id"]
    assert client.get("/api/v1/sessions").json()["total"] == 1
    csrf = login(client, "second@example.com")
    assert client.get(f"/api/v1/sessions/{first_id}").status_code == 404
    assert client.get("/api/v1/sessions").json()["total"] == 0
    assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/v1/sessions").status_code == 401
    with db_factory() as db:
        assert db.scalar(select(UserModel).where(UserModel.email_normalized == "first@example.com")) is not None


def test_local_auth_origin_websocket_and_reset_revokes_sessions(local_client):
    client, sent, db_factory = local_client
    register_verified(client, sent, "person@example.com")
    csrf = login(client, "person@example.com")
    assert client.post("/api/v1/auth/logout", headers={"Origin": "https://evil.example.test", "X-CSRF-Token": csrf}).status_code == 403
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
        "/api/v1/streams/nonexistent", headers={"Origin": "https://evil.example.test"}
    ):
        pass
    assert client.post("/api/v1/auth/password-reset/request", json={"email": "person@example.com"}).status_code == 202
    reset_token = sent[-1][2]
    assert client.post("/api/v1/auth/password-reset/confirm", json={"token": reset_token, "password": "another long password"}).status_code == 200
    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.post("/api/v1/auth/password-reset/confirm", json={"token": reset_token, "password": "another long password"}).status_code == 400
    with db_factory() as db:
        assert db.scalar(select(AuthSessionModel)).revoked_at is not None


def test_local_auth_rejects_expired_session(local_client):
    client, sent, db_factory = local_client
    register_verified(client, sent, "expiry@example.com")
    login(client, "expiry@example.com")
    with db_factory() as db:
        session = db.scalar(select(AuthSessionModel))
        session.idle_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    assert client.get("/api/v1/auth/me").status_code == 401
