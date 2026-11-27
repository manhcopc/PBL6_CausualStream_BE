"""Store the tracked person associated with a LIVE caption.

Revision ID: 0004_caption_subject
Revises: 0003_streaming_contract_v1
"""

import sqlalchemy as sa

from alembic import op

revision = "0004_caption_subject"
down_revision = "0003_streaming_contract_v1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("caption_events", sa.Column("subject_track_id", sa.String(64), nullable=True))
    op.add_column("caption_events", sa.Column("subject_generation", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("caption_events") as batch:
        batch.drop_column("subject_generation")
        batch.drop_column("subject_track_id")
