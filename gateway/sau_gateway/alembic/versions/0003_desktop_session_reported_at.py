"""Track when desktop inventory was last reported separately from poll contact.

Revision ID: 0003_desktop_session_reported_at
Revises: 0002_release_without_environment
Create Date: 2026-12-06 15:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0003_desktop_session_reported_at"
down_revision: Union[str, Sequence[str], None] = "0002_release_without_environment"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "desktop_session",
        sa.Column(
            "reported_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
    )
    op.execute("UPDATE desktop_session SET reported_at = last_contact_at")


def downgrade() -> None:
    op.drop_column("desktop_session", "reported_at")
