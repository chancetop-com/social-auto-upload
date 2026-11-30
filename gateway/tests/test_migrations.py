"""Verify Alembic migrations, schema parity, DSN parsing, and startup migration guard."""
import os
import sys
from uuid import uuid4

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from sau_gateway import __main__ as gateway_main
from sau_gateway.database import migrate
from sau_gateway.schema import Base, build_engine, sqlalchemy_url


def test_sqlalchemy_url_supports_uris_and_libpq_conninfo():
    uri_url = sqlalchemy_url("postgresql://gateway_app:p%40ss%2B1@db.internal:5433/gateway?sslmode=require")
    assert uri_url.drivername == "postgresql+psycopg"
    assert uri_url.username == "gateway_app"
    assert uri_url.password == "p@ss+1"
    assert uri_url.host == "db.internal"
    assert uri_url.port == 5433
    assert uri_url.database == "gateway"
    assert uri_url.query["sslmode"] == "require"

    conninfo = make_conninfo(
        "postgresql://user:secret@127.0.0.1:5432/postgres",
        options="-c search_path=fixture_schema",
    )
    libpq_url = sqlalchemy_url(conninfo)
    assert libpq_url.drivername == "postgresql+psycopg"
    assert libpq_url.username == "user"
    assert libpq_url.password == "secret"
    assert libpq_url.host == "127.0.0.1"
    assert libpq_url.port == 5432
    assert libpq_url.database == "postgres"
    assert libpq_url.query["options"] == "-c search_path=fixture_schema"


def test_alembic_migrate_creates_schema_without_drift_and_is_idempotent():
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "alembic_check_" + uuid4().hex
    with psycopg.connect(root, autocommit=True) as conn:
        conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    try:
        dsn = make_conninfo(root, options="-c search_path=" + schema)
        migrate(dsn)
        migrate(dsn)

        with psycopg.connect(dsn) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = %s",
                    (schema,),
                )
            }
            assert "alembic_version" in tables
            assert "client_session" in tables
            assert "gateway_migration" not in tables
            assert "desktop_package" not in tables
            assert "desktop_package_chunk" not in tables
            assert len(Base.metadata.tables) == 9
            assert set(Base.metadata.tables.keys()) <= tables
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            assert version == "0001_initial_schema"

        engine = build_engine(dsn, null_pool=True)
        try:
            with engine.connect() as conn:
                mc = MigrationContext.configure(
                    conn,
                    opts={"compare_type": True, "compare_server_default": True},
                )
                diffs = compare_metadata(mc, Base.metadata)
                assert diffs == []
        finally:
            engine.dispose()
    finally:
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


def test_serve_refuses_to_start_when_startup_migration_fails(monkeypatch, capsys):
    calls = []

    def failing_migrate(dsn):
        calls.append(("migrate", dsn))
        raise RuntimeError("broken migration")

    def unexpected_server(*args, **kwargs):
        calls.append(("server", args, kwargs))
        raise AssertionError("GatewayServer must not start when migration fails")

    monkeypatch.setenv("GATEWAY_DATABASE_URL", "postgresql://gateway_app:pw@127.0.0.1:5432/gateway")
    monkeypatch.setattr(gateway_main, "migrate", failing_migrate)
    monkeypatch.setattr(gateway_main, "GatewayServer", unexpected_server)
    monkeypatch.setattr(sys, "argv", ["publish-task-gateway-web-api", "serve"])

    with pytest.raises(SystemExit) as exc:
        gateway_main.main()

    assert exc.value.code == 1
    assert calls == [("migrate", "postgresql://gateway_app:pw@127.0.0.1:5432/gateway")]
    captured = capsys.readouterr()
    assert "[startup-migrate] FAILED: broken migration" in captured.err
    assert "refusing to start server" in captured.err


def test_serve_runs_startup_migration_before_starting_server(monkeypatch):
    events = []

    def ok_migrate(dsn):
        events.append(("migrate", dsn))

    class StubServer:
        def __init__(self, internal_port):
            events.append(("init", internal_port))

        def run(self, sockets=None):
            events.append(("run", len(sockets or [])))

    monkeypatch.setenv("GATEWAY_DATABASE_URL", "postgresql://gateway_app:pw@127.0.0.1:5432/gateway")
    monkeypatch.setattr(gateway_main, "migrate", ok_migrate)
    monkeypatch.setattr(gateway_main, "GatewayServer", StubServer)
    monkeypatch.setattr(sys, "argv", ["publish-task-gateway-web-api", "serve", "--host", "127.0.0.1", "--port", "0", "--internal-port", "0"])

    gateway_main.main()

    assert events[0] == ("migrate", "postgresql://gateway_app:pw@127.0.0.1:5432/gateway")
    assert events[1][0] == "init"
    assert events[2] == ("run", 2)
