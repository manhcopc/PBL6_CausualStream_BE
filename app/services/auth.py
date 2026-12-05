"""Authenticate browser requests with the project's Supabase Auth server."""

import httpx
from fastapi import Depends, Header, Request, WebSocket
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.database.session import get_db
from app.services.local_auth import authenticate_request


async def verify_access_token(token: str | None, settings: Settings) -> str | None:
    if settings.auth_mode == "disabled":
        return None
    if not settings.supabase_url or not settings.supabase_publishable_key:
        raise AppError("AUTH_NOT_CONFIGURED", "Supabase Auth is not configured.", 503)
    if not token:
        raise AppError("AUTH_REQUIRED", "Sign in to access this resource.", 401)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                f"{settings.supabase_url.rstrip('/')}/auth/v1/user",
                headers={
                    "apikey": settings.supabase_publishable_key.get_secret_value(),
                    "Authorization": f"Bearer {token}",
                },
            )
    except httpx.HTTPError as exc:
        raise AppError("AUTH_UNAVAILABLE", "Supabase Auth is unavailable.", 503) from exc
    if response.status_code >= 500:
        raise AppError("AUTH_UNAVAILABLE", "Supabase Auth is unavailable.", 503)
    if response.status_code != 200:
        raise AppError("INVALID_TOKEN", "Sign in again to continue.", 401)
    try:
        user_id = response.json()["id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise AppError("INVALID_TOKEN", "Supabase Auth returned an invalid user.", 401) from exc
    if not isinstance(user_id, str) or not user_id:
        raise AppError("INVALID_TOKEN", "Supabase Auth returned an invalid user.", 401)
    return user_id


async def current_user(
    request: Request,
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> str | None:
    if settings.auth_mode == "local":
        return authenticate_request(request, db, settings)
    token = authorization.removeprefix("Bearer ").strip() if authorization and authorization.startswith("Bearer ") else None
    return await verify_access_token(token, settings)


async def websocket_user(websocket: WebSocket, settings: Settings) -> str | None:
    protocols = [part.strip() for part in websocket.headers.get("sec-websocket-protocol", "").split(",")]
    token = protocols[1] if len(protocols) == 2 and protocols[0] == "causalstream" else None
    return await verify_access_token(token, settings)
