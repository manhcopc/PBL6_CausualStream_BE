"""Keep track of final chapters that still need to be retrieved from AI."""

import sqlalchemy as sa

from alembic import op

revision = "0008_finalization_pending"
down_revision = "0007_session_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("finalization_pending", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("sessions", "finalization_pending")
