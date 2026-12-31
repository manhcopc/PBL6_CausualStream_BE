"""Store parallel review lane results on analysis windows and action events."""

import sqlalchemy as sa

from alembic import op

revision = "0017_window_review"
down_revision = "0016_window_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("analysis_windows") as batch:
        batch.add_column(sa.Column("review_status", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("review_text", sa.Text(), nullable=True))
        batch.add_column(sa.Column("review_changed", sa.Integer(), nullable=True))
        batch.create_check_constraint(
            "ck_analysis_windows_review_status",
            "review_status IS NULL OR review_status IN ('REVIEWED', 'FAILED')",
        )
    op.add_column("action_events", sa.Column("live_action_label", sa.String(length=128), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("action_events") as batch:
        batch.drop_column("live_action_label")
    with op.batch_alter_table("analysis_windows") as batch:
        batch.drop_constraint("ck_analysis_windows_review_status", type_="check")
        batch.drop_column("review_changed")
        batch.drop_column("review_text")
        batch.drop_column("review_status")
