"""Persist selected Edge actions and structured action labels for evidence policy."""

import sqlalchemy as sa
from alembic import op

revision = "0014_edge_evidence_policy"
down_revision = "0013_video_provisional_captions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("target_actions", sa.JSON(), nullable=True))
    op.add_column("video_jobs", sa.Column("target_actions", sa.JSON(), nullable=True))
    op.add_column("action_events", sa.Column("action_label", sa.String(length=128), nullable=True))
    op.add_column("action_events", sa.Column("action_conf", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("action_events") as batch:
        batch.drop_column("action_conf")
        batch.drop_column("action_label")
    with op.batch_alter_table("video_jobs") as batch:
        batch.drop_column("target_actions")
    with op.batch_alter_table("sessions") as batch:
        batch.drop_column("target_actions")
