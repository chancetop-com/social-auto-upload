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
    # Epoch zero is the database-only mode, whose contact clocks are still
    # maintained. Redis mode needs the last committed full report before
    # legacy readers start. Never manufacture freshness at migration time.
    op.execute("""
        UPDATE desktop_session s SET last_contact_at = CASE
            WHEN s.report->>'mode' = 'worker' AND s.report ? 'installation'
                 AND NOT EXISTS (
                     SELECT 1 FROM desktop_installation m
                     WHERE m.machine_id = s.client_id AND m.worker_session = s.session_id
                       AND s.report->'installation' @> jsonb_build_object(
                           'machineId', m.machine_id, 'revision', m.revision, 'target', m.target)
                 )
            THEN TIMESTAMPTZ 'epoch'
            WHEN (SELECT presence_epoch FROM desktop_release_schedule) <> 0 THEN s.reported_at
            ELSE s.last_contact_at
        END
    """)
    if op.get_bind().scalar(sa.text("SELECT presence_epoch FROM desktop_release_schedule")):
        op.execute("""
            UPDATE desktop_installation m SET last_seen = COALESCE((
                SELECT s.last_contact_at FROM desktop_session s
                WHERE s.session_id = m.worker_session AND s.client_id = m.machine_id
                  AND s.report->>'mode' = 'worker' AND s.report ? 'installation'
            ), TIMESTAMPTZ 'epoch')
        """)
    op.drop_column("desktop_release_schedule", "presence_epoch")
    op.drop_column("desktop_installation", "presence_due_at")
