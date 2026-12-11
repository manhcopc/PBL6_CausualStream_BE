"""Close database sessions whose in-memory AI counterpart has disappeared."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.database.session import SessionLocal
from app.models.session import SessionModel
from app.models.video_analysis import VideoJobModel
from app.repositories.sessions import SessionRepository
from app.schemas.contracts import SessionMode, SessionStatus
from app.services.ai_client import AIServiceClient
from app.services.finalization import finalize_live_session
from app.services.live_evidence import clear_live_frames

logger = logging.getLogger(__name__)


async def reconcile_sessions(settings: Settings, ai: AIServiceClient) -> int:
    try:
        active_ids = await ai.active_session_ids()
    except AppError:
        # An offline or older AI service must not cause database sessions to be closed.
        return 0

    cutoff = datetime.now(UTC) - timedelta(seconds=settings.ai_model_load_timeout_seconds + 30)
    with SessionLocal() as db:
        sessions = db.scalars(select(SessionModel).where(
            SessionModel.mode == SessionMode.LIVE,
            ~select(VideoJobModel.id).where(VideoJobModel.session_id == SessionModel.id).exists(),
            SessionModel.status.in_([SessionStatus.ACTIVE, SessionStatus.PAUSED]),
            SessionModel.created_at < cutoff,
        )).all()
        missing = [session for session in sessions if session.id not in active_ids]
        repo = SessionRepository(db)
        for session in missing:
            repo.update_status(session, SessionStatus.FAILED)
            if session.model_id == "causal_edge_live":
                clear_live_frames(settings, session.id)
            logger.warning("Marked orphaned AI session %s as FAILED", session.id)
        return len(missing)


async def retry_pending_finalizations(ai: AIServiceClient) -> int:
    with SessionLocal() as db:
        pending = db.scalars(select(SessionModel).where(SessionModel.finalization_pending.is_(True))).all()
        completed = 0
        for session in pending:
            try:
                await finalize_live_session(db, session, ai)
                completed += 1
            except AppError as exc:
                if exc.code == "SESSION_NOT_FOUND":
                    session.finalization_pending = False
                    SessionRepository(db).update_status(session, SessionStatus.FAILED)
                    if session.model_id == "causal_edge_live":
                        clear_live_frames(get_settings(), session.id)
                    logger.warning("Final AI events lost for session %s", session.id)
                else:
                    logger.warning("Finalization retry pending for %s: %s", session.id, exc.code)
        return completed


async def reconciliation_loop(settings: Settings) -> None:
    ai = AIServiceClient(settings)
    while True:
        await asyncio.sleep(60)
        try:
            await retry_pending_finalizations(ai)
            await reconcile_sessions(settings, ai)
        except Exception:
            logger.exception("AI session reconciliation failed")
