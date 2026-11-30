"""Alembic environment bound to sau_gateway.schema.Base.metadata."""
import os

from alembic import context
from sqlalchemy import text

from sau_gateway.schema import Base, build_engine

config = context.config
target_metadata = Base.metadata

MIGRATION_LOCK_ID = 893672101


def _dsn() -> str:
    dsn = os.environ.get("GATEWAY_DATABASE_URL") or config.get_main_option("sqlalchemy.url")
    if not dsn:
        raise RuntimeError("Set GATEWAY_DATABASE_URL to run Alembic migrations")
    return dsn


def run_migrations_offline() -> None:
    context.configure(
        url=_dsn(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = build_engine(_dsn(), null_pool=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": MIGRATION_LOCK_ID})
            context.configure(
                connection=conn,
                target_metadata=target_metadata,
                compare_type=True,
                compare_server_default=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
