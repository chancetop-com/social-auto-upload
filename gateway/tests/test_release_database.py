"""Run the Jenkins database command against rejected targets and a disposable local cluster."""
import os
from pathlib import Path
from uuid import uuid4
import runpy
import sys

import psycopg
import pytest
from alembic.script import ScriptDirectory

from sau_gateway.database import MIGRATION_DIRECTORY, downgrade

CHECK = Path(__file__).parents[1] / "k8s" / "verify-database.py"


def check(monkeypatch, namespace, phase="before"):
    monkeypatch.setattr(sys, "argv", [str(CHECK), namespace, phase])
    runpy.run_path(str(CHECK), run_name="__main__")


def migrate(monkeypatch):
    from sau_gateway.__main__ import main

    monkeypatch.setattr(sys, "argv", ["publish-task-gateway-web-api", "migrate"])
    main()


@pytest.mark.parametrize("change", [
    {"host": "postiz-postgres.uat.svc.cluster.local"},
    {"hostaddr": "127.0.0.1"},
    {"port": "5433"},
    {"user": "postiz"},
    {"dbname": "postiz"},
    {"options": "-c role=postiz"},
])
def test_target_mismatch_stops_before_connecting(monkeypatch, change, capsys):
    settings = dict(host="postiz-postgres.dev.svc.cluster.local", port=5432,
                    dbname="gateway", user="gateway_app", password="fixture-only")
    monkeypatch.setenv("GATEWAY_DATABASE_URL", psycopg.conninfo.make_conninfo(**(settings | change)))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: pytest.fail("unexpected connection"))
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "dev")
    assert failed.value.code == 1
    assert "fixture-only" not in capsys.readouterr().err


@pytest.fixture
def cluster(monkeypatch, request):
    host = f"postiz-postgres.{getattr(request, 'param', 'uat')}.svc.cluster.local"
    root = os.environ.get("GATEWAY_RELEASE_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_RELEASE_TEST_DATABASE_URL to an empty disposable loopback cluster")
    target = psycopg.conninfo.conninfo_to_dict(root)
    assert target["host"] == "127.0.0.1" and target["dbname"] == "postgres"
    assert set(target) <= {"host", "port", "dbname", "user", "password"}
    password = uuid4().hex
    connect = psycopg.connect
    with connect(root, autocommit=True) as admin:
        admin.execute(psycopg.sql.SQL("CREATE ROLE gateway_app LOGIN PASSWORD {}").format(psycopg.sql.Literal(password)))
        try:
            admin.execute("CREATE DATABASE gateway OWNER gateway_app")
            try:
                role = dict(dbname="gateway", user="gateway_app", password=password)

                def loopback(dsn="", **kwargs):
                    params = psycopg.conninfo.conninfo_to_dict(dsn, **kwargs)
                    if (params.pop("host") != host
                            or str(params.pop("port")) != "5432"):
                        pytest.fail("unexpected database endpoint")
                    return connect(host="127.0.0.1", port=target["port"], **params)

                monkeypatch.setenv("GATEWAY_DATABASE_URL", psycopg.conninfo.make_conninfo(
                    host=host, port=5432, **role))
                monkeypatch.setattr(psycopg, "connect", loopback)
                yield admin
            finally:
                admin.execute("DROP DATABASE gateway")
        finally:
            admin.execute("DROP ROLE gateway_app")


@pytest.mark.parametrize("cluster", ["dev"], indirect=True)
def test_dev_must_not_initialize_an_empty_replacement_volume(monkeypatch, cluster):
    monkeypatch.setenv("MODE", "DATABASE_ONLY")
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "dev")
    assert failed.value.code == 1


@pytest.mark.parametrize("cluster", ["dev"], indirect=True)
def test_dev_reuses_the_history_and_desktop_registration(monkeypatch, cluster):
    migrate(monkeypatch)  # Model the already initialized DEV volume.
    release_id = uuid4()
    dsn = os.environ["GATEWAY_DATABASE_URL"]
    with psycopg.connect(dsn) as db:
        db.execute("INSERT INTO desktop_release (release_id, revision, version) VALUES (%s, %s, '1.0')",
                   (release_id, "d" * 40))
        db.execute("""INSERT INTO occurrence (workflow_id, task, state, receipt_history)
                      VALUES ('original', '{}', 'succeeded', '[{"exitCode":0}]')""")

    check(monkeypatch, "dev")
    migrate(monkeypatch)
    check(monkeypatch, "dev", "after")
    with psycopg.connect(dsn) as db:
        assert db.execute("SELECT revision FROM desktop_release WHERE release_id = %s",
                          (release_id,)).fetchone() == ("d" * 40,)
        assert db.execute("SELECT state, receipt_history FROM occurrence WHERE workflow_id = 'original'").fetchone() == (
            "succeeded", [{"exitCode": 0}])


def test_rejects_wrong_owner_without_repairing_it(monkeypatch, cluster):
    admin = cluster
    admin.execute("ALTER DATABASE gateway OWNER TO CURRENT_USER")
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat")
    assert failed.value.code == 1
    assert admin.execute("SELECT pg_get_userbyid(datdba) = CURRENT_USER FROM pg_database WHERE datname='gateway'").fetchone() == (True,)


@pytest.mark.parametrize("mode", ["DEPLOY", "BUILD_ONLY", None])
def test_empty_uat_volume_stops_outside_the_first_install_database_stage(monkeypatch, cluster, mode):
    if mode is None:
        monkeypatch.delenv("MODE", raising=False)
    else:
        monkeypatch.setenv("MODE", mode)
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat")
    assert failed.value.code == 1


@pytest.mark.parametrize("ddl", [
    "CREATE SEQUENCE interrupted",
    "CREATE VIEW interrupted AS SELECT 1 AS id",
    "CREATE TYPE interrupted AS ENUM ('unfinished')",
    "CREATE FUNCTION interrupted() RETURNS integer LANGUAGE sql AS 'SELECT 1'",
])
def test_very_first_uat_migration_requires_an_empty_schema(monkeypatch, cluster, ddl):
    monkeypatch.setenv("MODE", "DATABASE_ONLY")
    with psycopg.connect(os.environ["GATEWAY_DATABASE_URL"]) as db:
        db.execute(ddl)
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat")
    assert failed.value.code == 1


def test_empty_database_is_not_success_until_the_cli_commits_the_candidate(monkeypatch, cluster):
    candidate = ScriptDirectory(MIGRATION_DIRECTORY).get_current_head()
    with pytest.raises(SystemExit) as uncertain:
        check(monkeypatch, "uat", "after")
    assert uncertain.value.code == 1

    for mode in ("DATABASE_ONLY", "DEPLOY"):
        monkeypatch.setenv("MODE", mode)
        check(monkeypatch, "uat")
        migrate(monkeypatch)
        check(monkeypatch, "uat", "after")
        with psycopg.connect(os.environ["GATEWAY_DATABASE_URL"]) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(candidate,)]


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE unrelated(id integer)",
    "CREATE TABLE alembic_version(version_num text)",
    "CREATE TABLE alembic_version(version_num text); INSERT INTO alembic_version VALUES ('future')",
    # A recognized older revision still needs its tables before an upgrade.
    "CREATE TABLE alembic_version(version_num text); INSERT INTO alembic_version VALUES ('0001_initial_schema')",
])
def test_unknown_or_incomplete_schema_blocks_the_candidate(monkeypatch, cluster, ddl):
    with psycopg.connect(os.environ["GATEWAY_DATABASE_URL"]) as db:
        db.execute(ddl)
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat")
    assert failed.value.code == 1


def test_matching_revision_with_a_missing_receipt_column_still_blocks_release(monkeypatch, cluster):
    migrate(monkeypatch)
    with psycopg.connect(os.environ["GATEWAY_DATABASE_URL"]) as db:
        db.execute("ALTER TABLE occurrence DROP COLUMN receipt_history")
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat", "after")
    assert failed.value.code == 1


@pytest.mark.parametrize("revision", [step.revision for step in ScriptDirectory(MIGRATION_DIRECTORY).walk_revisions()])
def test_intact_revisions_can_upgrade_through_the_release_gate(monkeypatch, cluster, revision):
    migrate(monkeypatch)
    downgrade(os.environ["GATEWAY_DATABASE_URL"], revision)
    monkeypatch.setenv("MODE", "DEPLOY")
    check(monkeypatch, "uat")
    migrate(monkeypatch)
    check(monkeypatch, "uat", "after")


@pytest.mark.parametrize(("revision", "ddl"), [
    ("0001_initial_schema", "ALTER TABLE desktop_release DROP COLUMN environment"),
    ("0001_initial_schema", "DROP INDEX desktop_release_current; "
     "CREATE UNIQUE INDEX desktop_release_current ON desktop_release (environment) WHERE superseded"),
    ("0003_desktop_session_reported_at", "ALTER TABLE desktop_session DROP COLUMN reported_at"),
    ("0004_live_session_commands", "DROP INDEX desktop_one_active_batch; "
     "CREATE UNIQUE INDEX desktop_one_active_batch ON desktop_release_batch (release_id) WHERE phase = 'assigned'"),
    ("0004_live_session_commands", "DROP TABLE media_preparation"),
    ("0005_release_schedule", "ALTER TABLE desktop_release_schedule DROP COLUMN pending"),
    ("0006_presence_epoch", "ALTER TABLE occurrence DROP COLUMN receipt_history"),
    ("0006_presence_epoch", "ALTER TABLE desktop_installation DROP COLUMN presence_due_at"),
])
def test_partial_old_revision_stops_before_the_upgrade(monkeypatch, cluster, revision, ddl):
    migrate(monkeypatch)
    dsn = os.environ["GATEWAY_DATABASE_URL"]
    downgrade(dsn, revision)
    with psycopg.connect(dsn) as db:
        db.execute(ddl)
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat")
    assert failed.value.code == 1
    with psycopg.connect(dsn) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(revision,)]


@pytest.mark.parametrize(("revision", "phase"), [
    ("0005_release_schedule", "before"),
    ("0006_presence_epoch", "before"),
    ("0007_retire_bindings", "before"),
    ("0007_retire_bindings", "after"),
])
def test_release_requires_the_migrated_schedule_row(monkeypatch, cluster, revision, phase):
    migrate(monkeypatch)
    dsn = os.environ["GATEWAY_DATABASE_URL"]
    downgrade(dsn, revision)
    with psycopg.connect(dsn) as db:
        db.execute("DELETE FROM desktop_release_schedule")
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat", phase)
    assert failed.value.code == 1


@pytest.mark.parametrize("ddl", [
    "ALTER TABLE occurrence ALTER COLUMN receipt_history DROP DEFAULT",
    "ALTER TABLE occurrence ALTER COLUMN receipt_history TYPE text",
    "ALTER TABLE desktop_release_schedule ALTER COLUMN presence_epoch DROP NOT NULL; "
    "UPDATE desktop_release_schedule SET presence_epoch = NULL",
    "ALTER TABLE occurrence DROP CONSTRAINT occurrence_pkey CASCADE",
    "ALTER TABLE profile_lease DROP CONSTRAINT profile_lease_pkey",
    "ALTER TABLE profile_lease DROP CONSTRAINT profile_lease_grant_id_key",
    "ALTER TABLE desktop_release DROP CONSTRAINT desktop_release_revision_key",
    "DROP INDEX desktop_global_batch",
    "DROP INDEX desktop_one_active_batch",
    "DROP INDEX desktop_global_batch; "
    "CREATE UNIQUE INDEX desktop_global_batch ON desktop_release_batch ((1)) WHERE phase = 'assigned'",
    "DROP INDEX desktop_global_batch; "
    "CREATE UNIQUE INDEX desktop_global_batch ON desktop_release_batch ((length(phase))) "
    "WHERE phase IN ('assigned', 'draining', 'staging', 'switched')",
    "DROP INDEX desktop_release_current; "
    "CREATE UNIQUE INDEX desktop_release_current ON desktop_release (superseded) WHERE superseded",
])
def test_missing_receipt_lease_or_release_guarantees_stop_migration(monkeypatch, cluster, ddl):
    migrate(monkeypatch)
    with psycopg.connect(os.environ["GATEWAY_DATABASE_URL"]) as db:
        db.execute(ddl)
    with pytest.raises(SystemExit) as failed:
        check(monkeypatch, "uat")
    assert failed.value.code == 1
