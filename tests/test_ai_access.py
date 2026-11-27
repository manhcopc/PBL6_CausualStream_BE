import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.ai_client import AIServiceClient
from app.services.ai_stream import AIStreamClient


def test_cloudflare_access_requires_both_credentials():
    with pytest.raises(ValidationError, match="must be set together"):
        Settings(_env_file=None, CLOUDFLARE_ACCESS_CLIENT_ID="client-id")


@pytest.mark.asyncio
async def test_ai_transport_error_logs_cause_without_service_token(monkeypatch, caplog):
    settings = Settings(
        _env_file=None,
        AI_SERVICE_URL="https://ai.example.com",
        CLOUDFLARE_ACCESS_CLIENT_ID="private-client-id",
        CLOUDFLARE_ACCESS_CLIENT_SECRET="private-client-secret",
    )

    def fail(request: httpx.Request) -> httpx.Response:
        try:
            raise OSError(8, "DNS lookup failed")
        except OSError as cause:
            raise httpx.ConnectError("connection failed", request=request) from cause

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(fail), **kwargs),
    )
    with caplog.at_level(logging.WARNING):
        assert await AIServiceClient(settings).health_check() is False

    assert "error=ConnectError root_cause=OSError root_errno=8" in caplog.text
    assert "private-client-id" not in caplog.text
    assert "private-client-secret" not in caplog.text


@pytest.mark.asyncio
async def test_backend_sends_cloudflare_access_token_to_ai_http_and_websocket(monkeypatch):
    settings = Settings(
        _env_file=None,
        AI_SERVICE_URL="https://ai.example.com",
        CLOUDFLARE_ACCESS_CLIENT_ID="client-id",
        CLOUDFLARE_ACCESS_CLIENT_SECRET="client-secret",
    )
    captured = {}

    def respond(request: httpx.Request) -> httpx.Response:
        captured["http_headers"] = request.headers
        return httpx.Response(200, json={"items": []})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    catalog = await AIServiceClient(settings).get_models()
    assert catalog.items == []
    assert captured["http_headers"]["CF-Access-Client-Id"] == "client-id"
    assert captured["http_headers"]["CF-Access-Client-Secret"] == "client-secret"

    import app.services.ai_stream as ai_stream_module

    @asynccontextmanager
    async def fake_connect(url: str, **kwargs):
        captured["ws_url"] = url
        captured["ws_headers"] = kwargs["additional_headers"]
        yield object()

    monkeypatch.setattr(ai_stream_module, "connect", fake_connect)
    async with AIStreamClient(settings).connect("session-1"):
        pass
    assert captured["ws_url"] == "wss://ai.example.com/v1/streams/session-1"
    assert captured["ws_headers"] == {
        "CF-Access-Client-Id": "client-id",
        "CF-Access-Client-Secret": "client-secret",
    }
