"""Preserve invalidations across a lost commit acknowledgement or process death."""
from alembic import op
import sqlalchemy as sa

revision = "0007_retire_bindings"
down_revision = "0006_presence_epoch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("desktop_installation", sa.Column(
        "binding_revoked", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("desktop_session", sa.Column(
        "invalidation_pending", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("pending_session_invalidations", "desktop_session", ["session_id"],
                    postgresql_where=sa.text("invalidation_pending"))
    # Repair outstanding revocations from 0006, including replacements whose
    # Redis invalidation never ran. The retired report stamp is immutable.
    op.execute("""
        UPDATE desktop_session s SET invalidation_pending = true
        WHERE s.report->>'mode' = 'worker' AND s.report ? 'installation'
          AND NOT EXISTS (SELECT 1 FROM desktop_installation m
                          WHERE m.machine_id = s.client_id AND m.worker_session = s.session_id)
    """)
    op.execute("""
        UPDATE desktop_installation m SET binding_revoked = true, presence_due_at = NULL
        WHERE m.worker_session IS NULL AND EXISTS (
            SELECT 1 FROM desktop_session s WHERE s.client_id = m.machine_id AND s.invalidation_pending)
    """)


def downgrade() -> None:
    op.execute("UPDATE desktop_installation SET last_seen = TIMESTAMPTZ 'epoch' WHERE binding_revoked")
    op.drop_column("desktop_installation", "binding_revoked")
    op.drop_index("pending_session_invalidations", table_name="desktop_session")
    op.drop_column("desktop_session", "invalidation_pending")
