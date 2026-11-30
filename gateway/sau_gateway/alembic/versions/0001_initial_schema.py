"""Initial publish gateway schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-30 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "desktop_session",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("client_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("report", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "last_contact_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("session_id"),
    )

    op.create_table(
        "occurrence",
        sa.Column("workflow_id", sa.Text(), nullable=False),
        sa.Column("task", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("target_session", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("state", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("receipt", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("start_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("publish_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("overdue_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "receipt_history",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("lease_grant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("command_ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["desktop_session.session_id"]),
        sa.ForeignKeyConstraint(["target_session"], ["desktop_session.session_id"]),
        sa.PrimaryKeyConstraint("workflow_id"),
    )
    op.create_index(
        "occurrence_pending",
        "occurrence",
        ["created_at", "workflow_id"],
        unique=False,
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_index(
        "occurrence_claimant",
        "occurrence",
        ["session_id"],
        unique=False,
        postgresql_where=sa.text("state = 'claimed'"),
    )
    op.create_index(
        "occurrence_active_target",
        "occurrence",
        [
            sa.text("(task ->> 'provider')"),
            sa.text("(task ->> 'profileId')"),
            sa.text("(task ->> 'platform')"),
        ],
        unique=False,
        postgresql_where=sa.text("state IN ('claimed', 'started')"),
    )
    op.create_index(
        "occurrence_result_due",
        "occurrence",
        ["result_deadline"],
        unique=False,
        postgresql_where=sa.text("state IN ('claimed', 'started')"),
    )
    op.create_index(
        "occurrence_live_grant",
        "occurrence",
        ["lease_grant_id", sa.text("(task ->> 'platform')")],
        unique=False,
        postgresql_where=sa.text("lease_grant_id IS NOT NULL AND command_ended_at IS NULL"),
    )

    op.create_table(
        "media_preparation",
        sa.Column("workflow_id", sa.Text(), nullable=False),
        sa.Column("task", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("offered_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("workflow_id"),
    )
    op.create_index(
        "media_preparation_available",
        "media_preparation",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("offered_at IS NULL"),
    )

    op.create_table(
        "profile_lease",
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("profile_id", sa.Text(), nullable=False),
        sa.Column("grant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_after", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["desktop_session.session_id"]),
        sa.PrimaryKeyConstraint("provider", "profile_id"),
        sa.UniqueConstraint("grant_id"),
    )

    op.create_table(
        "desktop_release",
        sa.Column("release_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("environment", sa.Text(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("contract_version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("pause_reason", sa.Text(), nullable=True),
        sa.Column("superseded", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint("environment = 'dev'", name="desktop_release_environment_check"),
        sa.PrimaryKeyConstraint("release_id"),
        sa.UniqueConstraint("environment", "revision", name="desktop_release_environment_revision_key"),
    )
    op.create_index(
        "desktop_release_current",
        "desktop_release",
        ["environment"],
        unique=True,
        postgresql_where=sa.text("NOT superseded"),
    )

    op.create_table(
        "desktop_installation",
        sa.Column("machine_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=True),
        sa.Column("worker_session", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "last_seen",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["worker_session"], ["desktop_session.session_id"]),
        sa.PrimaryKeyConstraint("machine_id"),
    )

    op.create_table(
        "desktop_release_batch",
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("release_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("machine_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("prior_session", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("phase", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("replacement_for", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("confirmed_session", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("check_workflow", sa.Text(), nullable=True),
        sa.Column("late_phase", sa.Text(), nullable=True),
        sa.Column("late_reason", sa.Text(), nullable=True),
        sa.Column("late_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("switched_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["check_workflow"], ["occurrence.workflow_id"]),
        sa.ForeignKeyConstraint(["confirmed_session"], ["desktop_session.session_id"]),
        sa.ForeignKeyConstraint(["machine_id"], ["desktop_installation.machine_id"]),
        sa.ForeignKeyConstraint(["release_id"], ["desktop_release.release_id"]),
        sa.ForeignKeyConstraint(["replacement_for"], ["desktop_release_batch.batch_id"]),
        sa.PrimaryKeyConstraint("batch_id"),
    )
    op.create_index(
        "desktop_one_active_batch",
        "desktop_release_batch",
        ["release_id"],
        unique=True,
        postgresql_where=sa.text("phase IN ('assigned', 'draining', 'staging', 'switched')"),
    )
    op.create_index(
        "desktop_machine_batches",
        "desktop_release_batch",
        ["machine_id", "release_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "desktop_release_late_report",
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["batch_id"], ["desktop_release_batch.batch_id"]),
        sa.UniqueConstraint("batch_id", "evidence", name="desktop_release_late_report_batch_id_evidence_key"),
    )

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
        sa.PrimaryKeyConstraint("token"),
    )
    op.create_index("client_session_device_id", "client_session", ["device_id"], unique=False)


def downgrade() -> None:
    op.drop_index("client_session_device_id", table_name="client_session")
    op.drop_table("client_session")
    op.drop_table("desktop_release_late_report")
    op.drop_index("desktop_machine_batches", table_name="desktop_release_batch")
    op.drop_index(
        "desktop_one_active_batch",
        table_name="desktop_release_batch",
        postgresql_where=sa.text("phase IN ('assigned', 'draining', 'staging', 'switched')"),
    )
    op.drop_table("desktop_release_batch")
    op.drop_table("desktop_installation")
    op.drop_index("desktop_release_current", table_name="desktop_release", postgresql_where=sa.text("NOT superseded"))
    op.drop_table("desktop_release")
    op.drop_table("profile_lease")
    op.drop_index(
        "media_preparation_available",
        table_name="media_preparation",
        postgresql_where=sa.text("offered_at IS NULL"),
    )
    op.drop_table("media_preparation")
    op.drop_index(
        "occurrence_live_grant",
        table_name="occurrence",
        postgresql_where=sa.text("lease_grant_id IS NOT NULL AND command_ended_at IS NULL"),
    )
    op.drop_index(
        "occurrence_result_due",
        table_name="occurrence",
        postgresql_where=sa.text("state IN ('claimed', 'started')"),
    )
    op.drop_index(
        "occurrence_active_target",
        table_name="occurrence",
        postgresql_where=sa.text("state IN ('claimed', 'started')"),
    )
    op.drop_index("occurrence_claimant", table_name="occurrence", postgresql_where=sa.text("state = 'claimed'"))
    op.drop_index("occurrence_pending", table_name="occurrence", postgresql_where=sa.text("state = 'pending'"))
    op.drop_table("occurrence")
    op.drop_table("desktop_session")
