"""SQLAlchemy 2.0 schema and PostgreSQL engine helpers for the publish gateway."""
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Engine,
    ForeignKey,
    Index,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import NullPool


def sqlalchemy_url(dsn: str) -> URL:
    """Convert a PostgreSQL URI or libpq conninfo string to a SQLAlchemy psycopg URL."""
    params = conninfo_to_dict(dsn)
    port_raw = params.pop("port", None)
    port = int(port_raw) if port_raw not in (None, "") else None
    user = params.pop("user", None)
    password = params.pop("password", None)
    host = params.pop("host", None)
    database = params.pop("dbname", None)
    query = {k: str(v) for k, v in params.items() if v is not None and v != ""}
    return URL.create(
        drivername="postgresql+psycopg",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
        query=query,
    )


def build_engine(
    dsn: str,
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
    null_pool: bool = False,
) -> Engine:
    """Build a SQLAlchemy Engine with psycopg3 and pre-ping health checks."""
    url = sqlalchemy_url(dsn)
    connect_args: dict[str, Any] = {}
    if "connect_timeout" not in url.query:
        connect_args["connect_timeout"] = 5
    kwargs: dict[str, Any] = {
        "pool_pre_ping": True,
        "connect_args": connect_args,
    }
    if null_pool:
        kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_size"] = pool_size
        kwargs["max_overflow"] = max_overflow
    return create_engine(url, **kwargs)


class Base(DeclarativeBase):
    pass


class AuthSession(Base):
    """Kiosk-style device session: one non-expiring token per exchanged device id."""

    __tablename__ = "sessions"

    token: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    device_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )

    __table_args__ = (Index("sessions_device_id", "device_id"),)


class DesktopSession(Base):
    __tablename__ = "desktop_session"
    __table_args__ = (Index("pending_session_invalidations", "session_id",
                            postgresql_where=text("invalidation_pending")),)

    invalidation_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    session_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    client_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    report: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    last_contact_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )
    reported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )


class Occurrence(Base):
    __tablename__ = "occurrence"

    workflow_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    target_session: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_session.session_id")
    )
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    session_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_session.session_id")
    )
    receipt: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    start_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publish_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    overdue_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    receipt_history: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    lease_grant_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    command_ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "occurrence_pending",
            "created_at",
            "workflow_id",
            postgresql_where=text("state = 'pending'"),
        ),
        Index(
            "occurrence_claimant",
            "session_id",
            postgresql_where=text("state = 'claimed'"),
        ),
        Index(
            "occurrence_active_target",
            text("(task ->> 'provider')"),
            text("(task ->> 'profileId')"),
            text("(task ->> 'platform')"),
            postgresql_where=text("state IN ('claimed', 'started')"),
        ),
        Index(
            "occurrence_result_due",
            "result_deadline",
            postgresql_where=text("state IN ('claimed', 'started')"),
        ),
        Index(
            "occurrence_live_session",
            "session_id",
            postgresql_where=text("command_ended_at IS NULL"),
        ),
        Index(
            "occurrence_live_grant",
            "lease_grant_id",
            text("(task ->> 'platform')"),
            postgresql_where=text("lease_grant_id IS NOT NULL AND command_ended_at IS NULL"),
        ),
    )


class MediaPreparation(Base):
    __tablename__ = "media_preparation"

    workflow_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "media_preparation_available",
            "expires_at",
            postgresql_where=text("offered_at IS NULL"),
        ),
    )


class ProfileLease(Base):
    __tablename__ = "profile_lease"

    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    profile_id: Mapped[str] = mapped_column(Text, primary_key=True)
    grant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, unique=True)
    session_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_session.session_id"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idle_after: Mapped[str | None] = mapped_column(Text)


class DesktopRelease(Base):
    __tablename__ = "desktop_release"

    release_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    revision: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )
    pause_reason: Mapped[str | None] = mapped_column(Text)
    superseded: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    __table_args__ = (
        UniqueConstraint("revision", name="desktop_release_revision_key"),
        Index(
            "desktop_release_current",
            "superseded",
            unique=True,
            postgresql_where=text("NOT superseded"),
        ),
    )


class DesktopInstallation(Base):
    binding_revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    presence_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __tablename__ = "desktop_installation"

    machine_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[str | None] = mapped_column(Text)
    worker_session: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_session.session_id")
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )


class DesktopReleaseSchedule(Base):
    __tablename__ = "desktop_release_schedule"

    presence_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pending: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (CheckConstraint("singleton"),)


class DesktopReleaseBatch(Base):
    __tablename__ = "desktop_release_batch"

    batch_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_release.release_id"), nullable=False
    )
    machine_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_installation.machine_id"), nullable=False
    )
    target: Mapped[str] = mapped_column(Text, nullable=False)
    prior_session: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    phase: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")
    )
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    replacement_for: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_release_batch.batch_id")
    )
    confirmed_session: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("desktop_session.session_id")
    )
    check_workflow: Mapped[str | None] = mapped_column(
        Text, ForeignKey("occurrence.workflow_id")
    )
    late_phase: Mapped[str | None] = mapped_column(Text)
    late_reason: Mapped[str | None] = mapped_column(Text)
    late_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    switched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "desktop_global_batch",
            text("(1)"),
            unique=True,
            postgresql_where=text("phase IN ('assigned', 'draining', 'staging', 'switched')"),
        ),
        Index(
            "desktop_one_active_batch",
            "release_id",
            unique=True,
            postgresql_where=text("phase IN ('assigned', 'draining', 'staging', 'switched')"),
        ),
        Index(
            "desktop_machine_batches",
            "machine_id",
            "release_id",
            "created_at",
        ),
    )


desktop_release_late_report = Table(
    "desktop_release_late_report",
    Base.metadata,
    Column(
        "batch_id",
        PG_UUID(as_uuid=True),
        ForeignKey("desktop_release_batch.batch_id"),
        nullable=False,
    ),
    Column("evidence", JSONB, nullable=False),
    Column(
        "received_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=text("clock_timestamp()"),
    ),
    UniqueConstraint("batch_id", "evidence", name="desktop_release_late_report_batch_id_evidence_key"),
)
