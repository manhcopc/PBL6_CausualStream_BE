"""Preserve the result of each analyzed five-second segment."""

import sqlalchemy as sa

from alembic import op

revision = "0005_segment_status"
down_revision = "0004_caption_subject"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("caption_events", sa.Column("segment_status", sa.String(24), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("caption_events") as batch:
        batch.drop_column("segment_status")
