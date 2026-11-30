"""Add client_device revocation registry and client_session token table.

Revision ID: 0002_client_sessions
Revises: 0001_initial_schema
Create Date: 2026-11-30 00:01:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002_client_sessions"
down_revision: Union[str, Sequence[str], None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "client_device" not in tables:
        op.create_table(
            "client_device",
            sa.Column("device_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("clock_timestamp()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("clock_timestamp()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("device_id"),
        )

    if "client_session" not in tables:
        op.create_table(
            "client_session",
            sa.Column("token", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("device_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("version", sa.Text(), nullable=True),
            sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("clock_timestamp()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("clock_timestamp()"),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(
                ["device_id"],
                ["client_device.device_id"],
                name="client_session_device_id_fkey",
            ),
            sa.PrimaryKeyConstraint("token"),
        )
        op.create_index("client_session_device_id", "client_session", ["device_id"], unique=False)
    else:
        op.execute(
            sa.text(
                "INSERT INTO client_device (device_id, active) "
                "SELECT device_id, bool_and(active) "
                "FROM client_session GROUP BY device_id "
                "ON CONFLICT (device_id) DO NOTHING"
            )
        )
        fks = inspector.get_foreign_keys("client_session")
        has_device_fk = any(
            fk.get("referred_table") == "client_device"
            and fk.get("constrained_columns") == ["device_id"]
            for fk in fks
        )
        if not has_device_fk:
            op.create_foreign_key(
                "client_session_device_id_fkey",
                "client_session",
                "client_device",
                ["device_id"],
                ["device_id"],
            )


def downgrade() -> None:
    op.drop_index("client_session_device_id", table_name="client_session")
    op.drop_table("client_session")
    op.drop_table("client_device")
