"""One durable scheduling request and one active rollout slot across all targets."""
from alembic import op
import sqlalchemy as sa

revision = "0005_release_schedule"
down_revision = "0004_live_session_commands"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "desktop_release_schedule",
        sa.Column("singleton", sa.Boolean(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("pending", sa.Boolean(), nullable=False),
        sa.CheckConstraint("singleton"),
    )
    op.execute("""
        INSERT INTO desktop_release_schedule (singleton, sequence, pending)
        VALUES (true, 1, EXISTS (SELECT 1 FROM desktop_release))
    """)
    # Retain the previous index through downgrade. If legacy data has
    # conflicting grants, fail the migration atomically rather than revoke one.
    op.create_index(
        "desktop_global_batch",
        "desktop_release_batch",
        [sa.text("(1)")],
        unique=True,
        postgresql_where=sa.text("phase IN ('assigned', 'draining', 'staging', 'switched')"),
    )


def downgrade() -> None:
    op.drop_index("desktop_global_batch", table_name="desktop_release_batch")
    op.drop_table("desktop_release_schedule")
