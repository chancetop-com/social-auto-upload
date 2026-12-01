"""Replace the client registry and token table with kiosk-style sessions.

Revision ID: 0003_kiosk_sessions
Revises: 0002_client_sessions
Create Date: 2026-12-01 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003_kiosk_sessions"
down_revision: Union[str, Sequence[str], None] = "0002_client_sessions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "sessions" not in tables:
        op.create_table(
            "sessions",
            sa.Column("token", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("device_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("version", sa.Text(), nullable=True),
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
            sa.PrimaryKeyConstraint("token"),
        )
        op.create_index("sessions_device_id", "sessions", ["device_id"], unique=False)

    if "client_session" in tables:
        op.execute(
            sa.text(
                "INSERT INTO sessions (token, device_id, version, created_at, updated_at) "
                "SELECT token, device_id, version, created_at, updated_at "
                "FROM client_session ON CONFLICT (token) DO NOTHING"
            )
        )
        indexes = {index["name"] for index in inspector.get_indexes("client_session")}
        if "client_session_device_id" in indexes:
            op.drop_index("client_session_device_id", table_name="client_session")
        op.drop_table("client_session")

    if "client_device" in tables:
        op.drop_table("client_device")


def downgrade() -> None:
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

    if "sessions" in tables:
        op.execute(
            sa.text(
                "INSERT INTO client_device (device_id) "
                "SELECT device_id FROM sessions ON CONFLICT (device_id) DO NOTHING"
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO client_session (token, device_id, version, created_at, updated_at) "
                "SELECT token, device_id, version, created_at, updated_at "
                "FROM sessions ON CONFLICT (token) DO NOTHING"
            )
        )
        indexes = {index["name"] for index in inspector.get_indexes("sessions")}
        if "sessions_device_id" in indexes:
            op.drop_index("sessions_device_id", table_name="sessions")
        op.drop_table("sessions")
