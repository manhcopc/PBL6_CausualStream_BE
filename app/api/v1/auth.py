"""Self-registration and revocable local browser sessions."""

from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.database.session import get_db
from app.models.user import AuthSessionModel, UserModel
from app.services.auth import current_user
from app.services.local_auth import (
    ABSOLUTE_LIFETIME,
    COOKIE_NAME,
    check_origin,
    client_ip,
    consume_action_token,
    create_action_token,
    create_auth_session,
    csrf_token,
    hash_password,
    normalize_email,
    require_mail,
    resolve_auth_session,
    send_action_mail,
    throttle,
    utcnow,
    validate_password,
    verify_password,
)

router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class EmailRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)


class ActionRequest(BaseModel):
    token: str = Field(min_length=1, max_length=256)


class ResetConfirmRequest(ActionRequest):
    password: str = Field(min_length=1, max_length=1024)


def local_only(settings: Settings) -> None:
    if settings.auth_mode != "local":
        raise AppError("NOT_FOUND", "Endpoint is not available.", 404)


def action_context(request: Request, settings: Settings, label: str, email: str | None = None) -> None:
    local_only(settings)
    check_origin(request.headers.get("origin"), settings)
    ip = client_ip(request)
    throttle(f"{label}:ip:{ip}", 30 if label == "login" else 10, 900)
    if email:
        throttle(f"{label}:email:{email}", 10 if label == "login" else 5, 900)


@router.get("/config")
def auth_config(settings: Settings = Depends(get_settings)) -> dict[str, bool]:
    local_only(settings)
    enabled = bool(settings.smtp_host and settings.smtp_from_email and settings.public_frontend_url
                   and bool(settings.smtp_username) == bool(settings.smtp_password))
    return {"registration_enabled": enabled, "password_reset_enabled": enabled}


@router.post("/register", status_code=202)
async def register(payload: EmailRequest, request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    email = normalize_email(payload.email)
    action_context(request, settings, "register", email)
    require_mail(settings)
    user = db.scalar(select(UserModel).where(UserModel.email_normalized == email))
    if user is None:
        now = utcnow()
        user = UserModel(id=str(uuid4()), email_normalized=email, password_hash=None,
                         status="pending", created_at=now, updated_at=now)
        db.add(user)
        db.flush()
    if user.status == "pending":
        raw = create_action_token(db, user, "verify")
        await send_action_mail(settings, email, "verify", raw)
    return {"message": "If this address can be registered, check your email."}


@router.post("/verify-email")
def verify_email(payload: ResetConfirmRequest, request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    action_context(request, settings, "verify")
    validate_password(payload.password)
    user = consume_action_token(db, payload.token, "verify")
    if user.status == "disabled":
        raise AppError("INVALID_ACTION_TOKEN", "Link is invalid or expired.", 400)
    user.password_hash = hash_password(payload.password)
    user.email_verified_at = utcnow()
    user.status = "active"
    user.updated_at = utcnow()
    db.commit()
    return {"message": "Email verified. You can sign in."}


@router.post("/login")
def login(payload: Credentials, request: Request, response: Response, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    email = normalize_email(payload.email)
    action_context(request, settings, "login", email)
    user = db.scalar(select(UserModel).where(UserModel.email_normalized == email))
    if not verify_password(payload.password, user.password_hash if user else None) or user is None or user.status != "active" or user.email_verified_at is None:
        raise AppError("INVALID_CREDENTIALS", "Email or password is incorrect, or the account is not verified.", 401)
    raw = create_auth_session(db, user)
    response.set_cookie(COOKIE_NAME, raw, max_age=int(ABSOLUTE_LIFETIME.total_seconds()),
                        secure=True, httponly=True, samesite="lax", path="/")
    return {"email": user.email_normalized, "csrf_token": csrf_token(raw)}


@router.get("/me")
def me(request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
       user_id: str | None = Depends(current_user)) -> dict[str, str]:
    local_only(settings)
    user = db.get(UserModel, user_id)
    if user is None:
        raise AppError("INVALID_SESSION", "Sign in again to continue.", 401)
    return {"email": user.email_normalized, "csrf_token": csrf_token(request.cookies[COOKIE_NAME])}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
           _user_id: str | None = Depends(current_user)) -> dict[str, str]:
    local_only(settings)
    auth_session = resolve_auth_session(db, request.cookies.get(COOKIE_NAME), touch=False)
    auth_session.revoked_at = utcnow()
    db.commit()
    response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="lax")
    return {"message": "Signed out."}


@router.post("/password-reset/request", status_code=202)
async def request_password_reset(payload: EmailRequest, request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    email = normalize_email(payload.email)
    action_context(request, settings, "reset", email)
    require_mail(settings)
    user = db.scalar(select(UserModel).where(UserModel.email_normalized == email))
    if user is not None and user.status != "disabled":
        raw = create_action_token(db, user, "reset")
        await send_action_mail(settings, email, "reset", raw)
    return {"message": "If this account exists, check your email."}


@router.post("/password-reset/confirm")
def confirm_password_reset(payload: ResetConfirmRequest, request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    action_context(request, settings, "reset-confirm")
    validate_password(payload.password)
    user = consume_action_token(db, payload.token, "reset")
    user.password_hash = hash_password(payload.password)
    user.email_verified_at = user.email_verified_at or utcnow()
    user.status = "active"
    user.updated_at = utcnow()
    db.execute(update(AuthSessionModel).where(AuthSessionModel.user_id == user.id,
              AuthSessionModel.revoked_at.is_(None)).values(revoked_at=utcnow()))
    db.commit()
    return {"message": "Password updated. Sign in with your new password."}
