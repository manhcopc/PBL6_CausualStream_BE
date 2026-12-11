from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, Boolean, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.session import Base
from app.schemas.contracts import SessionMode, SessionSource, SessionStatus

if TYPE_CHECKING:
    from app.models.prediction import PredictionModel


class SessionModel(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    source: Mapped[SessionSource] = mapped_column(Enum(SessionSource), nullable=False)
    mode: Mapped[SessionMode] = mapped_column(Enum(SessionMode), nullable=False, index=True)
    status: Mapped[SessionStatus] = mapped_column(Enum(SessionStatus), nullable=False, index=True)
    scenario_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    model_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_actions: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    frame_interval_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=500)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_frame_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    analysis_progress_ms: Mapped[int] = mapped_column(Integer, server_default="0")
    demo_cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_event_index: Mapped[int] = mapped_column(Integer, nullable=False, default=-1)
    finalization_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    predictions: Mapped[list[PredictionModel]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
    )
