"""Limit session capacity lookups to commands that have not ended."""

from alembic import op
import sqlalchemy as sa

revision = "0004_live_session_commands"
down_revision = "0003_desktop_session_reported_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "occurrence_live_session",
        "occurrence",
        ["session_id"],
        postgresql_where=sa.text("command_ended_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("occurrence_live_session", table_name="occurrence")
