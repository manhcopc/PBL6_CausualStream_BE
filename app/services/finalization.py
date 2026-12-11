"""Persist final AI events before acknowledging completed analysis."""

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.session import SessionModel
from app.schemas.streaming import AnalysisEventMessage
from app.services.ai_client import AIServiceClient
from app.services.analysis_windows import close_windows
from app.services.live_evidence import clear_live_frames, save_live_image
from app.services.streaming import persist_analysis_event


async def finalize_live_session(db: Session, session: SessionModel, ai: AIServiceClient) -> None:
    result = await ai.delete_session(session.id)
    for payload in result.get("analysis_events", []):
        event = AnalysisEventMessage.model_validate(payload)
        if event.stream_id != session.id or event.model_id != session.model_version:
            raise AppError("AI_EVENT_MISMATCH", "AI completion event does not match the session.", 502)
        persist_analysis_event(db, session, event)
        await save_live_image(db, get_settings(), session.id, event.event_id)
    if session.last_frame_index is not None:
        close_windows(db, session.id, session.analysis_progress_ms + 1, final=True)
    session.finalization_pending = False
    db.add(session)
    db.commit()
    if session.model_id == "causal_edge_live":
        clear_live_frames(get_settings(), session.id)
