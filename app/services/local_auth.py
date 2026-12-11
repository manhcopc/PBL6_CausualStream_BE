"""Local password authentication, browser sessions, and one-time email actions."""

import asyncio
import hashlib
import hmac
import secrets
import smtplib
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from threading import Lock
from time import monotonic
from uuid import uuid4

import certifi
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from email_validator import EmailNotValidError, validate_email
from fastapi import Request, WebSocket
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import AppError
from app.models.user import AuthActionTokenModel, AuthSessionModel, UserModel

COOKIE_NAME = "__Host-cs_session"
IDLE_LIFETIME = timedelta(hours=24)
ABSOLUTE_LIFETIME = timedelta(days=7)
ACTION_LIFETIME = timedelta(hours=1)
_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_DUMMY_HASH = _PASSWORD_HASHER.hash("invalid-password-sentinel")
_RATE_LOCK = Lock()
_RATE_WINDOWS: dict[str, list[float]] = {}


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def normalize_email(value: str) -> str:
    try:
        return validate_email(value.strip(), check_deliverability=False).normalized.casefold()
    except EmailNotValidError as exc:
        raise AppError("INVALID_EMAIL", "Enter a valid email address.", 422) from exc


def validate_password(password: str) -> None:
    if len(password) < 12 or len(password.encode("utf-8")) > 1024:
        raise AppError("WEAK_PASSWORD", "Password must be 12–1024 bytes long.", 422)


def hash_password(password: str) -> str:
    validate_password(password)
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, stored: str | None) -> bool:
    try:
        matched = _PASSWORD_HASHER.verify(stored or _DUMMY_HASH, password)
        return bool(matched and stored)
    except (VerificationError, InvalidHashError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token(raw_session_token: str) -> str:
    return hmac.new(raw_session_token.encode("utf-8"), b"causalstream-csrf-v1", hashlib.sha256).hexdigest()


def check_origin(origin: str | None, settings: Settings) -> None:
    allowed = set(settings.cors_allowed_origins)
    if settings.public_frontend_url:
        allowed.add(settings.public_frontend_url.rstrip("/"))
    if not origin or origin not in allowed:
        raise AppError("ORIGIN_FORBIDDEN", "Request origin is not allowed.", 403)


def throttle(key: str, limit: int, period_seconds: int) -> None:
    now = monotonic()
    with _RATE_LOCK:
        window = [time for time in _RATE_WINDOWS.get(key, []) if now - time < period_seconds]
        if len(window) >= limit:
            raise AppError("TOO_MANY_REQUESTS", "Too many attempts. Try again later.", 429)
        window.append(now)
        _RATE_WINDOWS[key] = window
        if len(_RATE_WINDOWS) > 10_000:
            for old_key, times in list(_RATE_WINDOWS.items()):
                if not times or now - times[-1] > period_seconds:
                    _RATE_WINDOWS.pop(old_key, None)


def client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def mail_configured(settings: Settings) -> bool:
    return bool(
        settings.smtp_host
        and settings.smtp_from_email
        and settings.public_frontend_url
        and settings.smtp_username
        and settings.smtp_password
        and settings.smtp_password.get_secret_value()
    )


def require_mail(settings: Settings) -> None:
    if not mail_configured(settings):
        raise AppError("EMAIL_NOT_CONFIGURED", "Email registration is not configured.", 503)


def _send_mail(settings: Settings, recipient: str, subject: str, url: str) -> None:
    require_mail(settings)
    message = EmailMessage()
    message["From"] = settings.smtp_from_email
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(f"CausalStream\n\nOpen this link to continue:\n{url}\n\nThis link expires in one hour.")
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context(cafile=certifi.where()))
        if settings.smtp_username and settings.smtp_password:
            smtp.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        smtp.send_message(message)


async def send_action_mail(settings: Settings, recipient: str, purpose: str, token: str) -> None:
    # Fragment stays in the browser; it is not sent in the initial page request.
    url = f"{settings.public_frontend_url.rstrip('/')}#{purpose}={token}"
    subject = "Verify your CausalStream email" if purpose == "verify" else "Reset your CausalStream password"
    try:
        await asyncio.to_thread(_send_mail, settings, recipient, subject, url)
    except (OSError, smtplib.SMTPException) as exc:
        raise AppError("EMAIL_UNAVAILABLE", "Could not send email. Try again later.", 503) from exc


def create_action_token(db: Session, user: UserModel, purpose: str) -> str:
    now = utcnow()
    db.execute(update(AuthActionTokenModel).where(
        AuthActionTokenModel.user_id == user.id,
        AuthActionTokenModel.purpose == purpose,
        AuthActionTokenModel.consumed_at.is_(None),
    ).values(consumed_at=now))
    raw = secrets.token_urlsafe(32)
    db.add(AuthActionTokenModel(
        id=str(uuid4()), user_id=user.id, purpose=purpose,
        token_hash=token_hash(raw), expires_at=now + ACTION_LIFETIME,
    ))
    db.commit()
    return raw


def consume_action_token(db: Session, raw: str, purpose: str) -> UserModel:
    if not raw or len(raw) > 256:
        raise AppError("INVALID_ACTION_TOKEN", "Link is invalid or expired.", 400)
    now = utcnow()
    user_id = db.scalar(update(AuthActionTokenModel).where(
        AuthActionTokenModel.token_hash == token_hash(raw),
        AuthActionTokenModel.purpose == purpose,
        AuthActionTokenModel.consumed_at.is_(None),
        AuthActionTokenModel.expires_at > now,
    ).values(consumed_at=now).returning(AuthActionTokenModel.user_id))
    if user_id is None:
        raise AppError("INVALID_ACTION_TOKEN", "Link is invalid or expired.", 400)
    user = db.get(UserModel, user_id)
    if user is None:
        raise AppError("INVALID_ACTION_TOKEN", "Link is invalid or expired.", 400)
    return user


def create_auth_session(db: Session, user: UserModel) -> str:
    now = utcnow()
    raw = secrets.token_urlsafe(32)
    db.add(AuthSessionModel(
        id=str(uuid4()), user_id=user.id, token_hash=token_hash(raw),
        created_at=now, last_seen_at=now,
        idle_expires_at=now + IDLE_LIFETIME,
        absolute_expires_at=now + ABSOLUTE_LIFETIME,
    ))
    db.commit()
    return raw


def resolve_auth_session(db: Session, raw: str | None, *, touch: bool = True) -> AuthSessionModel:
    if not raw or len(raw) > 256:
        raise AppError("AUTH_REQUIRED", "Sign in to continue.", 401)
    auth_session = db.scalar(select(AuthSessionModel).where(AuthSessionModel.token_hash == token_hash(raw)))
    now = utcnow()
    if (auth_session is None or auth_session.revoked_at is not None
        or as_utc(auth_session.idle_expires_at) <= now
        or as_utc(auth_session.absolute_expires_at) <= now
        or auth_session.user.status != "active"
        or auth_session.user.email_verified_at is None):
        raise AppError("INVALID_SESSION", "Sign in again to continue.", 401)
    if touch and now - as_utc(auth_session.last_seen_at) >= timedelta(minutes=5):
        auth_session.last_seen_at = now
        auth_session.idle_expires_at = min(now + IDLE_LIFETIME, as_utc(auth_session.absolute_expires_at))
        db.commit()
    return auth_session


def check_request_csrf(request: Request, raw: str) -> None:
    supplied = request.headers.get("x-csrf-token", "")
    if not hmac.compare_digest(supplied, csrf_token(raw)):
        raise AppError("CSRF_INVALID", "Refresh the page and try again.", 403)


def authenticate_request(request: Request, db: Session, settings: Settings) -> str:
    raw = request.cookies.get(COOKIE_NAME)
    auth_session = resolve_auth_session(db, raw)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        check_origin(request.headers.get("origin"), settings)
        check_request_csrf(request, raw or "")
    return auth_session.user_id


def authenticate_websocket(websocket: WebSocket, db: Session, settings: Settings) -> str:
    check_origin(websocket.headers.get("origin"), settings)
    db.expire_all()
    return resolve_auth_session(db, websocket.cookies.get(COOKIE_NAME), touch=False).user_id
