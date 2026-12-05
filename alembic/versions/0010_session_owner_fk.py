"""Link analysis sessions to local users in the fresh database."""

from alembic import op

revision = "0010_session_owner_fk"
down_revision = "0009_local_auth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.create_foreign_key(
            "fk_sessions_owner_users", "users", ["owner_id"], ["id"], ondelete="RESTRICT"
        )


def downgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.drop_constraint("fk_sessions_owner_users", type_="foreignkey")
