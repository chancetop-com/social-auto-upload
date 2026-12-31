"""Exercise the same CLI invoked by Jenkins, optionally from its staged wheel."""
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from alembic.script import ScriptDirectory
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from sau_gateway.database import MIGRATION_DIRECTORY


def run_cli(dsn, *args):
    installed = os.environ.get("GATEWAY_RELEASE_TEST_CLI")
    command = [installed] if installed else [sys.executable, "-m", "sau_gateway"]
    return subprocess.run(
        [*command, *args], cwd=Path(__file__).parents[1],
        env={"PATH": os.environ["PATH"], "GATEWAY_DATABASE_URL": dsn},
        capture_output=True, text=True,
    )


def test_cli_rejects_invalid_database_configuration_without_echoing_it():
    result = run_cli("malformed-fixture-value", "migrate")
    assert result.returncode != 0
    assert "ProgrammingError" in result.stderr
    assert "malformed-fixture-value" not in result.stdout + result.stderr


@pytest.fixture
def empty_database():
    root = os.environ.get("GATEWAY_RELEASE_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_RELEASE_TEST_DATABASE_URL to a disposable loopback cluster")
    params = conninfo_to_dict(root)
    assert params["host"] == "127.0.0.1" and params["dbname"] == "postgres"
    assert set(params) <= {"host", "port", "dbname", "user", "password"}
    owner = "gateway_" + uuid4().hex
    name = sql.Identifier(owner)
    password = uuid4().hex
    with psycopg.connect(root, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(name, sql.Literal(password)))
        try:
            admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(name, name))
            try:
                yield make_conninfo(root, dbname=owner, user=owner, password=password)
            finally:
                admin.execute(sql.SQL("DROP DATABASE {}").format(name))
        finally:
            admin.execute(sql.SQL("DROP ROLE {}").format(name))


def test_cli_migrates_empty_database_and_upgrades_without_losing_receipts(empty_database):
    dsn = empty_database
    assert run_cli(dsn, "migrate").returncode == 0
    assert run_cli(dsn, "downgrade", "--revision", "0006_presence_epoch").returncode == 0
    with psycopg.connect(dsn) as db:
        db.execute("""INSERT INTO occurrence (workflow_id, task, state, receipt_history)
                      VALUES ('original', '{}', 'succeeded', '[{"exitCode":0}]')""")
    for _ in range(2):
        assert run_cli(dsn, "migrate").returncode == 0
    with psycopg.connect(dsn) as db:
        head = ScriptDirectory(MIGRATION_DIRECTORY).get_current_head()
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)]
        assert db.execute("SELECT state, receipt_history FROM occurrence WHERE workflow_id = 'original'").fetchone() == (
            "succeeded", [{"exitCode": 0}])


def test_cli_returns_failure_when_alembic_cannot_upgrade(empty_database):
    with psycopg.connect(empty_database) as db:
        db.execute("CREATE TABLE alembic_version (version_num text)")
        db.execute("INSERT INTO alembic_version VALUES ('unknown_revision')")
    result = run_cli(empty_database, "migrate")
    assert result.returncode != 0
    assert "CommandError" in result.stderr
