from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    backend_host: str = Field(default="127.0.0.1", alias="BACKEND_HOST")
    backend_port: int = Field(default=8000, alias="BACKEND_PORT")
    database_url: str = Field(default="sqlite:///./causalstream.db", alias="DATABASE_URL")
    ai_service_url: str = Field(default="http://127.0.0.1:8001", alias="AI_SERVICE_URL")
    ai_service_timeout_seconds: float = Field(default=10, alias="AI_SERVICE_TIMEOUT_SECONDS")
    ai_model_load_timeout_seconds: float = Field(default=180, alias="AI_MODEL_LOAD_TIMEOUT_SECONDS")
    cloudflare_access_client_id: SecretStr | None = Field(
        default=None, alias="CLOUDFLARE_ACCESS_CLIENT_ID"
    )
    cloudflare_access_client_secret: SecretStr | None = Field(
        default=None, alias="CLOUDFLARE_ACCESS_CLIENT_SECRET"
    )
    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(
        default=["http://localhost:5173", "http://127.0.0.1:5173"],
        alias="CORS_ALLOWED_ORIGINS",
    )
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    max_frame_size_mb: int = Field(default=5, alias="MAX_FRAME_SIZE_MB")
    video_storage_dir: str = Field(default="./video-data", alias="VIDEO_STORAGE_DIR")
    evidence_bucket: str | None = Field(default=None, alias="EVIDENCE_BUCKET")
    auth_mode: str = Field(default="supabase", alias="AUTH_MODE")
    supabase_url: str | None = Field(default=None, alias="SUPABASE_URL")
    supabase_publishable_key: SecretStr | None = Field(default=None, alias="SUPABASE_PUBLISHABLE_KEY")
    public_frontend_url: str | None = Field(default=None, alias="PUBLIC_FRONTEND_URL")
    smtp_host: str | None = Field(default=None, alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str | None = Field(default=None, alias="SMTP_USERNAME")
    smtp_password: SecretStr | None = Field(default=None, alias="SMTP_PASSWORD")
    smtp_from_email: str | None = Field(default=None, alias="SMTP_FROM_EMAIL")

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def split_origins(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def require_access_token_pair(self) -> "Settings":
        has_id = bool(self.cloudflare_access_client_id and self.cloudflare_access_client_id.get_secret_value())
        has_secret = bool(
            self.cloudflare_access_client_secret
            and self.cloudflare_access_client_secret.get_secret_value()
        )
        if has_id != has_secret:
            raise ValueError("Cloudflare Access Client ID and Client Secret must be set together.")
        if self.auth_mode not in {"supabase", "local", "disabled"}:
            raise ValueError("AUTH_MODE must be supabase, local, or disabled.")
        if self.auth_mode == "local" and not self.public_frontend_url:
            raise ValueError("PUBLIC_FRONTEND_URL is required for local authentication.")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
