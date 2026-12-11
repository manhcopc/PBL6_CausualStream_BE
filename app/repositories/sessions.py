from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.session import SessionModel
from app.schemas.contracts import SessionCreateRequest, SessionMode, SessionStatus


class SessionRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, payload: SessionCreateRequest, model_version: str, owner_id: str | None = None) -> SessionModel:
        now = datetime.now(UTC)
        session = SessionModel(
            id=str(uuid4()),
            owner_id=owner_id,
            source=payload.source,
            mode=payload.mode,
            status=SessionStatus.ACTIVE,
            scenario_id=payload.scenario_id,
            model_version=model_version,
            model_id=payload.model_id,
            target_actions=payload.target_actions or None,
            created_at=now,
            started_at=now,
            last_frame_index=None,
        )
        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)
        return session

    def get(self, session_id: str) -> SessionModel | None:
        return self.db.get(SessionModel, session_id)

    def list(
        self,
        status: SessionStatus | None,
        mode: SessionMode | None,
        limit: int,
        offset: int,
        model_id: str | None = None,
        owner_id: str | None = None,
    ) -> tuple[list[SessionModel], int]:
        statement = select(SessionModel)
        count_statement = select(func.count()).select_from(SessionModel)
        if owner_id is not None:
            statement = statement.where(SessionModel.owner_id == owner_id)
            count_statement = count_statement.where(SessionModel.owner_id == owner_id)
        if status is not None:
            statement = statement.where(SessionModel.status == status)
            count_statement = count_statement.where(SessionModel.status == status)
        if mode is not None:
            statement = statement.where(SessionModel.mode == mode)
            count_statement = count_statement.where(SessionModel.mode == mode)
        if model_id is not None:
            matching_model = or_(
                SessionModel.model_id == model_id,
                and_(SessionModel.model_id.is_(None), SessionModel.model_version == model_id),
            )
            statement = statement.where(matching_model)
            count_statement = count_statement.where(matching_model)
        statement = statement.order_by(
            SessionModel.created_at.desc(), SessionModel.id.desc()
        ).limit(limit).offset(offset)
        return list(self.db.scalars(statement)), int(self.db.scalar(count_statement) or 0)

    def update_status(self, session: SessionModel, status: SessionStatus) -> SessionModel:
        session.status = status
        if status in {SessionStatus.COMPLETED, SessionStatus.FAILED} and session.ended_at is None:
            session.ended_at = datetime.now(UTC)
        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)
        return session

    def update_last_frame(self, session: SessionModel, frame_index: int) -> None:
        session.last_frame_index = frame_index
        self.db.add(session)
        self.db.commit()
