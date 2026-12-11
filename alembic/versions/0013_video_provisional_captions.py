"""Store Edge captions shown while a video is processing."""

import sqlalchemy as sa
from alembic import op

revision = "0013_video_provisional_captions"
down_revision = "0012_video_upload"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provisional_captions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("event_key", sa.String(length=128), nullable=False),
        sa.Column("at_ms", sa.Integer(), nullable=False),
        sa.Column("caption", sa.Text(), nullable=False),
        sa.Column("track_id", sa.String(length=64), nullable=True),
        sa.CheckConstraint("at_ms >= 0", name="ck_provisional_captions_at"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", "event_key", name="uq_provisional_captions_session_event"),
    )
    op.create_index("ix_provisional_captions_session_time", "provisional_captions", ["session_id", "at_ms"])


def downgrade() -> None:
    op.drop_index("ix_provisional_captions_session_time", table_name="provisional_captions")
    op.drop_table("provisional_captions")
