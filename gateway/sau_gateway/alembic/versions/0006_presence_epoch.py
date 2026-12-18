"""Fence release scheduling between registration and presence publication."""
from alembic import op
import sqlalchemy as sa

revision = "0006_presence_epoch"
down_revision = "0005_release_schedule"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("desktop_release_schedule", sa.Column("presence_epoch", sa.BigInteger(),
                                                        nullable=False, server_default=sa.text("0")))
    op.add_column("desktop_installation", sa.Column("presence_due_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("desktop_release_schedule", "presence_epoch")
    op.drop_column("desktop_installation", "presence_due_at")
