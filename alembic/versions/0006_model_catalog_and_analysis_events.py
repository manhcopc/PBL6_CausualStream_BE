"""Record selected model and model-specific analysis events."""

import sqlalchemy as sa

from alembic import op

revision = "0006_model_catalog_analysis"
down_revision = "0005_segment_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("model_id", sa.String(128), nullable=True))
    op.add_column("sessions", sa.Column("frame_interval_ms", sa.Integer(), nullable=False, server_default="500"))
    op.add_column("caption_events", sa.Column("event_type", sa.String(32), nullable=True))
    op.add_column("caption_events", sa.Column("event_payload", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("caption_events") as batch:
        batch.drop_column("event_payload")
        batch.drop_column("event_type")
    with op.batch_alter_table("sessions") as batch:
        batch.drop_column("frame_interval_ms")
        batch.drop_column("model_id")
