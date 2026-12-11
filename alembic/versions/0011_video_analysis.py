"""Add persistence for video jobs, analysis windows, actions and evidence."""

import sqlalchemy as sa

from alembic import op

revision = "0011_video_analysis"
down_revision = "0010_session_owner_fk"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "action_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("event_key", sa.String(length=128), nullable=False),
        sa.Column("caption", sa.Text(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.String(length=64), nullable=True),
        sa.Column("track_generation", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "start_ms >= 0 AND end_ms >= start_ms", name="ck_action_events_interval"
        ),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", "event_key", name="uq_action_events_session_key"),
    )
    op.create_index(
        "ix_action_events_session_time",
        "action_events",
        ["session_id", "start_ms", "end_ms"],
        unique=False,
    )
    op.create_table(
        "analysis_windows",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("window_index", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.CheckConstraint(
            "status IN ('HAS_ACTIONS', 'NO_MATCH')", name="ck_analysis_windows_status"
        ),
        sa.CheckConstraint(
            "window_index >= 0 AND start_ms = window_index * CAST(15000 AS BIGINT) AND end_ms > start_ms AND end_ms - start_ms <= 15000",
            name="ck_analysis_windows_interval",
        ),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", "window_index", name="uq_analysis_windows_session_index"),
    )
    op.create_table(
        "video_jobs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="UPLOADING", nullable=False),
        sa.Column("temp_file_key", sa.Text(), nullable=True),
        sa.Column("progress_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("cleanup_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("file_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('UPLOADING', 'QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="ck_video_jobs_status",
        ),
        sa.CheckConstraint(
            "file_deleted_at IS NULL OR temp_file_key IS NULL", name="ck_video_jobs_deleted_file"
        ),
        sa.CheckConstraint("progress_ms >= 0", name="ck_video_jobs_progress"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", name="uq_video_jobs_session"),
    )
    op.create_index("ix_video_jobs_cleanup_after", "video_jobs", ["cleanup_after"], unique=False)
    op.create_index("ix_video_jobs_queue", "video_jobs", ["status", "created_at"], unique=False)
    op.create_table(
        "evidence_images",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("action_event_id", sa.String(length=36), nullable=False),
        sa.Column("slot", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("frame_timestamp_ms", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("frame_timestamp_ms >= 0", name="ck_evidence_images_timestamp"),
        sa.CheckConstraint("size_bytes > 0", name="ck_evidence_images_size"),
        sa.CheckConstraint("slot BETWEEN 1 AND 3", name="ck_evidence_images_slot"),
        sa.ForeignKeyConstraint(["action_event_id"], ["action_events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("action_event_id", "slot", name="uq_evidence_images_action_slot"),
        sa.UniqueConstraint("object_key", name="uq_evidence_images_object_key"),
    )


def downgrade() -> None:
    op.drop_table("evidence_images")
    op.drop_index("ix_video_jobs_queue", table_name="video_jobs")
    op.drop_index("ix_video_jobs_cleanup_after", table_name="video_jobs")
    op.drop_table("video_jobs")
    op.drop_table("analysis_windows")
    op.drop_index("ix_action_events_session_time", table_name="action_events")
    op.drop_table("action_events")
