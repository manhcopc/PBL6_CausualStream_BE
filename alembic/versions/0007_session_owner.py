"""Associate each analysis session with its Supabase Auth user."""

import sqlalchemy as sa

from alembic import op

revision = "0007_session_owner"
down_revision = "0006_model_catalog_analysis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("owner_id", sa.String(36), nullable=True))
    op.create_index("ix_sessions_owner_id", "sessions", ["owner_id"])


def downgrade() -> None:
    op.drop_index("ix_sessions_owner_id", table_name="sessions")
    op.drop_column("sessions", "owner_id")
