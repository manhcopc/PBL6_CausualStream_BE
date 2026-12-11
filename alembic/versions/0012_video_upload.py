"""Track resumable video uploads and source duration."""

import sqlalchemy as sa

from alembic import op

revision = "0012_video_upload"
down_revision = "0011_video_analysis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("video_jobs", sa.Column("total_bytes", sa.BigInteger(), nullable=True))
    op.add_column(
        "video_jobs",
        sa.Column("uploaded_bytes", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column("video_jobs", sa.Column("duration_ms", sa.Integer(), nullable=True))
    op.add_column(
        "sessions",
        sa.Column("analysis_progress_ms", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.drop_column("analysis_progress_ms")
    with op.batch_alter_table("video_jobs") as batch:
        batch.drop_column("duration_ms")
        batch.drop_column("uploaded_bytes")
        batch.drop_column("total_bytes")
