import logging
from typing import Any

import httpx

from app.core.config import Settings
from app.core.errors import AppError
from app.schemas.contracts import (
    ModelCatalogResponse,
    ModelInfoResponse,
    PredictionResponse,
    SessionMode,
)
from app.services.ai_access import cloudflare_access_headers

logger = logging.getLogger(__name__)


class AIServiceClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = settings.ai_service_url.rstrip("/")
        self.timeout = settings.ai_service_timeout_seconds

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                headers=cloudflare_access_headers(self.settings),
            ) as client:
                response = await client.request(method, path, **kwargs)
        except httpx.RequestError as exc:
            root_cause: BaseException = exc
            while root_cause.__cause__ is not None:
                root_cause = root_cause.__cause__
            logger.warning(
                "AI transport failure: method=%s path=%s error=%s root_cause=%s root_errno=%s",
                method,
                path,
                type(exc).__name__,
                type(root_cause).__name__,
                getattr(root_cause, "errno", None),
            )
            raise AppError("AI_SERVICE_UNAVAILABLE", "AI Service is unavailable.", 503) from exc

        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = {
                    "error": {"code": "AI_SERVICE_ERROR", "message": response.text, "details": None}
                }
            error = payload.get("error", {})
            raise AppError(
                error.get("code", "AI_SERVICE_ERROR"),
                error.get("message", "AI Service request failed."),
                response.status_code,
                error.get("details"),
            )
        return response.json()

    async def create_session(
        self, session_id: str, mode: SessionMode, scenario_id: str | None,
        model_id: str | None = None, *, exclusive: bool = False
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/internal/v1/sessions",
            json={"session_id": session_id, "mode": mode.value, "scenario_id": scenario_id, "model_id": model_id, **({"exclusive": True} if exclusive else {})},
            timeout=self.settings.ai_model_load_timeout_seconds,
        )

    async def advance_demo(self, session_id: str) -> PredictionResponse:
        payload = await self._request("POST", f"/internal/v1/sessions/{session_id}/advance")
        return PredictionResponse.model_validate(payload)

    async def infer_frame(
        self,
        session_id: str,
        frame: bytes,
        filename: str,
        content_type: str,
        frame_index: int,
        timestamp_ms: int,
    ) -> PredictionResponse:
        payload = await self._request(
            "POST",
            f"/internal/v1/sessions/{session_id}/infer",
            data={"frame_index": str(frame_index), "timestamp_ms": str(timestamp_ms)},
            files={"frame": (filename, frame, content_type)},
        )
        return PredictionResponse.model_validate(payload)

    async def pause_session(self, session_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/internal/v1/sessions/{session_id}/pause")

    async def resume_session(self, session_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/internal/v1/sessions/{session_id}/resume")

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        return await self._request(
            "DELETE", f"/internal/v1/sessions/{session_id}",
            timeout=max(self.settings.ai_service_timeout_seconds, 60),
        )

    async def get_model_info(self) -> ModelInfoResponse:
        payload = await self._request("GET", "/internal/v1/models/current")
        return ModelInfoResponse.model_validate(payload)

    async def get_models(self) -> ModelCatalogResponse:
        payload = await self._request("GET", "/internal/v1/models")
        return ModelCatalogResponse.model_validate(payload)

    async def health_check(self) -> bool:
        try:
            await self._request("GET", "/healthz")
        except AppError:
            return False
        return True

    async def system_status(self) -> dict[str, Any]:
        return await self._request("GET", "/internal/v1/system/status")

    async def active_session_ids(self) -> set[str]:
        payload = await self._request("GET", "/internal/v1/sessions/active")
        ids = payload.get("session_ids")
        if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids):
            raise AppError("INVALID_AI_RESPONSE", "AI session list is invalid.", 502)
        return set(ids)
