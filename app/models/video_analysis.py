from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.session import Base


class VideoJobModel(Base):
    __tablename__ = "video_jobs"
    __table_args__ = (
        UniqueConstraint("session_id", name="uq_video_jobs_session"),
        CheckConstraint(
            "status IN ('UPLOADING', 'QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="ck_video_jobs_status",
        ),
        CheckConstraint("progress_ms >= 0", name="ck_video_jobs_progress"),
        CheckConstraint(
            "file_deleted_at IS NULL OR temp_file_key IS NULL",
            name="ck_video_jobs_deleted_file",
        ),
        Index("ix_video_jobs_queue", "status", "created_at"),
        Index("ix_video_jobs_cleanup_after", "cleanup_after"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(String(16), server_default="UPLOADING")
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    uploaded_bytes: Mapped[int] = mapped_column(BigInteger, server_default="0")
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    target_actions: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    temp_file_key: Mapped[str | None] = mapped_column(Text)
    progress_ms: Mapped[int] = mapped_column(Integer, server_default="0")
    cleanup_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    file_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProvisionalCaptionModel(Base):
    __tablename__ = "provisional_captions"
    __table_args__ = (
        UniqueConstraint("session_id", "event_key", name="uq_provisional_captions_session_event"),
        CheckConstraint("at_ms >= 0", name="ck_provisional_captions_at"),
        Index("ix_provisional_captions_session_time", "session_id", "at_ms"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), ForeignKey("sessions.id", ondelete="CASCADE"))
    event_key: Mapped[str] = mapped_column(String(128))
    at_ms: Mapped[int] = mapped_column(Integer)
    caption: Mapped[str] = mapped_column(Text)
    track_id: Mapped[str | None] = mapped_column(String(64))


class AnalysisWindowModel(Base):
    __tablename__ = "analysis_windows"
    __table_args__ = (
        UniqueConstraint("session_id", "window_index", name="uq_analysis_windows_session_index"),
        CheckConstraint(
            "window_index >= 0 AND start_ms = window_index * CAST(15000 AS BIGINT) "
            "AND end_ms > start_ms AND end_ms - start_ms <= 15000",
            name="ck_analysis_windows_interval",
        ),
        CheckConstraint("status IN ('HAS_ACTIONS', 'NO_MATCH')", name="ck_analysis_windows_status"),
        CheckConstraint(
            "review_status IS NULL OR review_status IN ('REVIEWED', 'FAILED')",
            name="ck_analysis_windows_review_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    window_index: Mapped[int] = mapped_column(Integer)
    start_ms: Mapped[int] = mapped_column(Integer)
    end_ms: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    summary_text: Mapped[str | None] = mapped_column(Text)
    summary_people: Mapped[list[dict] | None] = mapped_column(JSON)
    review_status: Mapped[str | None] = mapped_column(String(16))
    review_text: Mapped[str | None] = mapped_column(Text)
    review_changed: Mapped[int | None] = mapped_column(Integer)


class ActionEventModel(Base):
    __tablename__ = "action_events"
    __table_args__ = (
        UniqueConstraint("session_id", "event_key", name="uq_action_events_session_key"),
        CheckConstraint("start_ms >= 0 AND end_ms >= start_ms", name="ck_action_events_interval"),
        Index("ix_action_events_session_time", "session_id", "start_ms", "end_ms"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    # Stable identifier for the producer to reuse when it retries an event.
    event_key: Mapped[str] = mapped_column(String(128))
    caption: Mapped[str] = mapped_column(Text)
    start_ms: Mapped[int] = mapped_column(Integer)
    end_ms: Mapped[int] = mapped_column(Integer)
    track_id: Mapped[str | None] = mapped_column(String(64))
    track_generation: Mapped[int | None] = mapped_column(Integer)
    action_label: Mapped[str | None] = mapped_column(String(128))
    live_action_label: Mapped[str | None] = mapped_column(String(128))
    action_conf: Mapped[float | None] = mapped_column(Float)
    recognition_ms: Mapped[list[int] | None] = mapped_column(JSON)


class EvidenceImageModel(Base):
    __tablename__ = "evidence_images"
    __table_args__ = (
        UniqueConstraint("action_event_id", "slot", name="uq_evidence_images_action_slot"),
        UniqueConstraint("object_key", name="uq_evidence_images_object_key"),
        CheckConstraint("slot >= 1", name="ck_evidence_images_slot"),
        CheckConstraint("frame_timestamp_ms >= 0", name="ck_evidence_images_timestamp"),
        CheckConstraint("size_bytes > 0", name="ck_evidence_images_size"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action_event_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("action_events.id", ondelete="CASCADE")
    )
    slot: Mapped[int] = mapped_column(Integer)
    object_key: Mapped[str] = mapped_column(Text)
    frame_timestamp_ms: Mapped[int] = mapped_column(Integer)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
