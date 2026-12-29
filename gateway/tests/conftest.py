from contextlib import contextmanager
import os
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest
from gateway_fixture import SHARED_CLIENT_ID, SHARED_SECRET_KEY, live_gateway

from sau_gateway.database import migrate


@pytest.fixture
def dispatch_defaults(monkeypatch):
    """Exercise the shipping defaults even when a developer has local overrides."""
    for option in ("TARGETED_WAKEUPS", "HEALTHY_RECHECKS", "SHARED_RECHECKS", "RECHECK_SECONDS"):
        monkeypatch.delenv("GATEWAY_" + option, raising=False)


@contextmanager
def gateway_database(monkeypatch):
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "fixture_" + uuid4().hex
    with psycopg.connect(root, autocommit=True) as conn:
        conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    try:
        dsn = make_conninfo(root, options="-c search_path=" + schema)
        monkeypatch.setenv("GATEWAY_DATABASE_URL", dsn)
        monkeypatch.setenv("GATEWAY_AUTH_CLIENT_ID", SHARED_CLIENT_ID)
        monkeypatch.setenv("GATEWAY_AUTH_SECRET_KEY", SHARED_SECRET_KEY)
        migrate(dsn)
        migrate(dsn)
        yield dsn
    finally:
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


@pytest.fixture
def gateway_env(monkeypatch):
    with gateway_database(monkeypatch) as dsn:
        yield dsn


@pytest.fixture
def another_gateway_database():
    return gateway_database


@pytest.fixture
def gateway(gateway_env):
    with live_gateway() as client:
        yield client
