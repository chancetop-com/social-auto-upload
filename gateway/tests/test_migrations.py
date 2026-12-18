"""Verify Alembic migrations, schema parity, DSN parsing, and startup migration guard."""
import json
import os
import sys
from importlib.resources import files
from uuid import uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest
from sqlalchemy import text

from sau_gateway import __main__ as gateway_main
from sau_gateway import releases
from sau_gateway.database import Store, downgrade, migrate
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
            assert "sessions" in tables
            assert "client_device" not in tables
            assert "client_session" not in tables
            assert "gateway_migration" not in tables
            assert "desktop_package" not in tables
            assert "desktop_package_chunk" not in tables
            assert len(Base.metadata.tables) == 10
            assert set(Base.metadata.tables.keys()) <= tables
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            assert version == "0007_retire_bindings"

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


def _upgrade(dsn: str, revision: str) -> None:
    engine = build_engine(dsn, null_pool=True)
    try:
        with engine.begin() as conn:
            cfg = Config()
            cfg.set_main_option("script_location", str(files("sau_gateway").joinpath("alembic")))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
    finally:
        engine.dispose()


def _assert_schema_parity(dsn: str) -> None:
    store = Store(dsn)
    try:
        store.ready()
    finally:
        store.close()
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


def test_migrate_preserves_existing_releases_and_batches_from_initial_schema():
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "alembic_initial_" + uuid4().hex
    with psycopg.connect(root, autocommit=True) as conn:
        conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    try:
        dsn = make_conninfo(root, options="-c search_path=" + schema)
        # Stop at 0001 so the fixture data exists before the environment column
        # is dropped; migrating to head first would only test a no-op re-run.
        _upgrade(dsn, "0001_initial_schema")
        session_id = str(uuid4())
        client_id = str(uuid4())
        machine_id = str(uuid4())
        release_id = str(uuid4())
        batch_id = str(uuid4())
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO desktop_session (session_id, client_id, report) "
                "VALUES (%s, %s, %s::jsonb)",
                (session_id, client_id, json.dumps({"mode": "worker"})),
            )
            conn.execute(
                "INSERT INTO occurrence (workflow_id, task, state, session_id) "
                "VALUES ('wf-initial', %s::jsonb, 'claimed', %s)",
                (json.dumps({"platform": "tiktok", "action": "check"}), session_id),
            )
            conn.execute(
                "INSERT INTO desktop_installation (machine_id, target, revision) "
                "VALUES (%s, 'macos-arm64', %s)",
                (machine_id, "d" * 40),
            )
            conn.execute(
                "INSERT INTO desktop_release (release_id, environment, revision, version) "
                "VALUES (%s, 'dev', %s, '0.1.0')",
                (release_id, "d" * 40),
            )
            conn.execute(
                "INSERT INTO desktop_release_batch (batch_id, release_id, machine_id, target, phase, deadline) "
                "VALUES (%s, %s, %s, 'macos-arm64', 'assigned', clock_timestamp() + interval '1 hour')",
                (batch_id, release_id, machine_id),
            )

        migrate(dsn)
        migrate(dsn)

        with psycopg.connect(dsn) as conn:
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            assert version == "0007_retire_bindings"
            occ = conn.execute(
                "SELECT state, session_id::text FROM occurrence WHERE workflow_id = 'wf-initial'"
            ).fetchone()
            assert occ == ("claimed", session_id)
            assert conn.execute(
                "SELECT revision, superseded, pause_reason FROM desktop_release WHERE release_id = %s",
                (release_id,),
            ).fetchone() == ("d" * 40, False, None)
            assert conn.execute(
                "SELECT release_id::text, phase FROM desktop_release_batch WHERE batch_id = %s",
                (batch_id,),
            ).fetchone() == (release_id, "assigned")
            assert "environment" not in {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'desktop_release'",
                    (schema,),
                )
            }
        _assert_schema_parity(dsn)
    finally:
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


@pytest.mark.parametrize("target", ["base", "-2", "head:-2", "0001_initial_schema-1", "0001", ""])
def test_downgrade_rejects_expressions_before_connecting(target):
    with pytest.raises(ValueError, match="full downgrade revision"):
        downgrade("unused", target)


def test_native_alembic_downgrade_to_base_preserves_head(gateway_env):
    cfg = Config()
    cfg.set_main_option("script_location", str(files("sau_gateway").joinpath("alembic")))
    release_id = uuid4()
    with psycopg.connect(gateway_env) as conn:
        conn.execute(
            "INSERT INTO desktop_release (release_id, revision, version) VALUES (%s, %s, '1.0')",
            (release_id, "f" * 40),
        )
    with pytest.raises(RuntimeError, match="Cannot downgrade below 0001"):
        command.downgrade(cfg, "base")
    with psycopg.connect(gateway_env) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0007_retire_bindings"
        assert conn.execute("SELECT revision FROM desktop_release WHERE release_id = %s", (release_id,)).fetchone() == ("f" * 40,)
    _assert_schema_parity(gateway_env)


@pytest.mark.parametrize("arguments", [
    ["downgrade", "--revision", "0001_initial_schema"],
    ["--revision", "0001_initial_schema", "downgrade"],
])
def test_downgrade_cli_accepts_existing_argument_orders(arguments, monkeypatch):
    calls = []
    monkeypatch.setattr(gateway_main, "downgrade", lambda dsn, revision: calls.append((dsn, revision)))
    monkeypatch.setenv("GATEWAY_DATABASE_URL", "test-db")
    monkeypatch.setattr(sys, "argv", ["publish-task-gateway-web-api", *arguments])
    gateway_main.main()
    assert calls == [("test-db", "0001_initial_schema")]


@pytest.mark.parametrize("arguments", [
    ["migrate", "--revision", "0001_initial_schema"],
    ["serve", "--revision", "0001_initial_schema"],
    ["downgrade", "--revision", "base"],
    ["downgrade", "--revision=-2"],
    ["downgrade"],
])
def test_invalid_revision_arguments_fail_before_database_access(arguments, monkeypatch):
    monkeypatch.delenv("GATEWAY_DATABASE_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["publish-task-gateway-web-api", *arguments])
    with pytest.raises(SystemExit) as exc:
        gateway_main.main()
    assert exc.value.code == 2


def test_downgrade_restores_the_schema_an_older_image_expects():
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "alembic_rollback_" + uuid4().hex
    with psycopg.connect(root, autocommit=True) as conn:
        conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    try:
        dsn = make_conninfo(root, options="-c search_path=" + schema)
        migrate(dsn)
        release_id = str(uuid4())
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO desktop_release (release_id, revision, version) "
                "VALUES (%s, %s, '0.1.0')",
                (release_id, "e" * 40),
            )

        downgrade(dsn, "0001_initial_schema")

        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0001_initial_schema"
            assert conn.execute(
                "SELECT environment, revision FROM desktop_release WHERE release_id = %s",
                (release_id,),
            ).fetchone() == ("dev", "e" * 40)

        migrate(dsn)

        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0007_retire_bindings"
            assert conn.execute(
                "SELECT revision FROM desktop_release WHERE release_id = %s", (release_id,)
            ).fetchone() == ("e" * 40,)
        _assert_schema_parity(dsn)
    finally:
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


def test_migrate_from_0002_backfills_reported_at_and_downgrade_drops_it():
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "alembic_0002_to_0003_" + uuid4().hex
    with psycopg.connect(root, autocommit=True) as conn:
        conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    try:
        dsn = make_conninfo(root, options="-c search_path=" + schema)
        _upgrade(dsn, "0002_release_without_environment")
        session_id = str(uuid4())
        client_id = str(uuid4())
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO desktop_session (session_id, client_id, report, last_contact_at) "
                "VALUES (%s, %s, %s::jsonb, TIMESTAMPTZ '2026-01-01T00:00:00Z')",
                (session_id, client_id, json.dumps({"mode": "worker"})),
            )

        migrate(dsn)

        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0007_retire_bindings"
            contacted, reported = conn.execute(
                "SELECT last_contact_at, reported_at FROM desktop_session WHERE session_id = %s",
                (session_id,),
            ).fetchone()
            assert reported == contacted
        _assert_schema_parity(dsn)

        downgrade(dsn, "0002_release_without_environment")

        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0002_release_without_environment"
            assert "reported_at" not in {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'desktop_session'",
                    (schema,),
                )
            }

        migrate(dsn)
        _assert_schema_parity(dsn)
    finally:
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


_LEGACY_31C0F1B_SQL = (
    (
        "001_sessions_occurrences.sql",
        """
        CREATE TABLE desktop_session (
            session_id uuid PRIMARY KEY,
            client_id uuid NOT NULL,
            report jsonb NOT NULL,
            last_contact_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE occurrence (
            workflow_id text PRIMARY KEY,
            task jsonb NOT NULL,
            target_session uuid REFERENCES desktop_session,
            state text NOT NULL DEFAULT 'pending',
            session_id uuid REFERENCES desktop_session,
            receipt jsonb,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            claimed_at timestamptz,
            completed_at timestamptz
        );
        CREATE INDEX occurrence_pending ON occurrence (created_at, workflow_id) WHERE state = 'pending';
        CREATE INDEX occurrence_claimant ON occurrence (session_id) WHERE state = 'claimed';
        """,
    ),
    (
        "002_publish_start.sql",
        """
        ALTER TABLE occurrence ADD COLUMN start_requested_at timestamptz;
        CREATE INDEX occurrence_active_target ON occurrence
            ((task->>'provider'), (task->>'profileId'), (task->>'platform'))
            WHERE state IN ('claimed','started');
        """,
    ),
    (
        "029_occurrence_deadlines.sql",
        """
        ALTER TABLE occurrence ADD COLUMN claim_deadline timestamptz, ADD COLUMN IF NOT EXISTS result_deadline timestamptz;
        """,
    ),
    (
        "030_result_evidence.sql",
        """
        ALTER TABLE occurrence ADD COLUMN publish_started_at timestamptz;
        ALTER TABLE occurrence ADD COLUMN overdue_at timestamptz;
        ALTER TABLE occurrence ADD COLUMN receipt_history jsonb NOT NULL DEFAULT '[]';
        CREATE INDEX occurrence_result_due ON occurrence(result_deadline) WHERE state IN ('claimed','started');
        """,
    ),
    (
        "031_media_preparation.sql",
        """
        CREATE TABLE media_preparation (
            workflow_id text PRIMARY KEY,
            task jsonb NOT NULL,
            expires_at timestamptz NOT NULL,
            offered_at timestamptz
        );
        CREATE INDEX media_preparation_available ON media_preparation (expires_at) WHERE offered_at IS NULL;
        """,
    ),
    (
        "035_profile_leases.sql",
        """
        CREATE TABLE profile_lease (
            provider text NOT NULL,
            profile_id text NOT NULL,
            grant_id uuid NOT NULL UNIQUE,
            session_id uuid NOT NULL REFERENCES desktop_session,
            expires_at timestamptz NOT NULL,
            idle_after text,
            PRIMARY KEY (provider, profile_id)
        );
        ALTER TABLE occurrence ADD COLUMN lease_grant_id uuid,
                               ADD COLUMN lease_expires_at timestamptz,
                               ADD COLUMN command_ended_at timestamptz;
        CREATE INDEX occurrence_live_grant ON occurrence (lease_grant_id, (task->>'platform'))
            WHERE lease_grant_id IS NOT NULL AND command_ended_at IS NULL;
        """,
    ),
    (
        "038_desktop_releases.sql",
        """
        CREATE TABLE desktop_package (
            sha256 text PRIMARY KEY,
            size_bytes bigint NOT NULL DEFAULT 0
        );
        CREATE TABLE desktop_package_chunk (
            sha256 text NOT NULL REFERENCES desktop_package,
            seq integer NOT NULL,
            data bytea NOT NULL,
            PRIMARY KEY (sha256, seq)
        );
        CREATE TABLE desktop_release (
            release_id uuid PRIMARY KEY,
            environment text NOT NULL CHECK (environment = 'dev'),
            revision text NOT NULL,
            version text NOT NULL,
            contract_version integer NOT NULL,
            packages jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            pause_reason text,
            superseded boolean NOT NULL DEFAULT false,
            UNIQUE (environment, revision)
        );
        CREATE UNIQUE INDEX desktop_release_current ON desktop_release (environment) WHERE NOT superseded;
        ALTER TABLE desktop_session ADD COLUMN first_seen_at timestamptz NOT NULL DEFAULT clock_timestamp();
        CREATE TABLE desktop_installation (
            machine_id uuid PRIMARY KEY,
            target text NOT NULL,
            revision text,
            sha256 text,
            worker_session uuid REFERENCES desktop_session,
            last_seen timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE desktop_release_batch (
            batch_id uuid PRIMARY KEY,
            release_id uuid NOT NULL REFERENCES desktop_release,
            machine_id uuid NOT NULL REFERENCES desktop_installation,
            target text NOT NULL,
            prior_session uuid,
            phase text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            deadline timestamptz NOT NULL,
            replacement_for uuid REFERENCES desktop_release_batch,
            confirmed_session uuid REFERENCES desktop_session,
            check_workflow text REFERENCES occurrence,
            late_phase text,
            late_reason text,
            late_at timestamptz
        );
        CREATE UNIQUE INDEX desktop_one_active_batch ON desktop_release_batch (release_id)
        WHERE phase IN ('assigned','draining','staging','switched');
        CREATE INDEX desktop_machine_batches ON desktop_release_batch (machine_id,release_id,created_at);
        CREATE TABLE desktop_release_late_report (
            batch_id uuid NOT NULL REFERENCES desktop_release_batch,
            evidence jsonb NOT NULL,
            received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE(batch_id, evidence)
        );
        ALTER TABLE desktop_release_batch ADD COLUMN switched_at timestamptz;
        """,
    ),
    (
        "038b_defective_desktop_packages.sql",
        """
        ALTER TABLE desktop_package ADD COLUMN defect_reason text;
        """,
    ),
)


def test_upgrade_from_31c0f1b_legacy_sql_schema_preserves_rows_without_drift():
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "legacy_31c0f1b_" + uuid4().hex
    with psycopg.connect(root, autocommit=True) as conn:
        conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    try:
        dsn = make_conninfo(root, options="-c search_path=" + schema)
        session_id = str(uuid4())
        machine_id = str(uuid4())
        active_machine_id = str(uuid4())
        release_id = str(uuid4())
        batch_id = str(uuid4())
        active_batch_id = str(uuid4())
        grant_id = str(uuid4())
        receipt = {"outcome": "processing", "cliInvoked": True, "exitCode": None}
        with psycopg.connect(dsn) as conn:
            conn.execute("CREATE TABLE gateway_migration (name text PRIMARY KEY)")
            for name, ddl in _LEGACY_31C0F1B_SQL:
                conn.execute(ddl)
                conn.execute("INSERT INTO gateway_migration VALUES (%s)", (name,))
            conn.execute(
                "INSERT INTO desktop_session (session_id, client_id, report) VALUES (%s, %s, %s::jsonb)",
                (session_id, machine_id, json.dumps({"mode": "worker", "capacity": 1, "freeSlots": 0})),
            )
            conn.execute(
                "INSERT INTO occurrence (workflow_id, task, state, session_id, receipt, receipt_history, lease_grant_id, result_deadline) "
                "VALUES ('wf-legacy', %s::jsonb, 'started', %s, %s::jsonb, %s::jsonb, %s, clock_timestamp() + interval '10 minutes')",
                (
                    json.dumps({"platform": "tiktok", "action": "upload-video"}),
                    session_id,
                    json.dumps(receipt),
                    json.dumps([receipt]),
                    grant_id,
                ),
            )
            conn.execute(
                "INSERT INTO profile_lease (provider, profile_id, grant_id, session_id, expires_at) "
                "VALUES ('bitbrowser', 'win-1', %s, %s, clock_timestamp() + interval '10 minutes')",
                (grant_id, session_id),
            )
            conn.execute("INSERT INTO desktop_package (sha256, size_bytes) VALUES ('deadbeef', 10)")
            conn.execute(
                "INSERT INTO desktop_package_chunk (sha256, seq, data) VALUES ('deadbeef', 0, %s)",
                (b"zip-bytes",),
            )
            conn.execute(
                "INSERT INTO desktop_release (release_id, environment, revision, version, contract_version, packages) "
                "VALUES (%s, 'dev', %s, '0.1.0', 1, '{\"macos-arm64\": \"deadbeef\"}'::jsonb)",
                (release_id, "a" * 40),
            )
            conn.execute(
                "INSERT INTO desktop_installation (machine_id, target, revision, sha256, worker_session) "
                "VALUES (%s, 'macos-arm64', %s, 'deadbeef', %s)",
                (machine_id, "a" * 40, session_id),
            )
            conn.execute(
                "INSERT INTO desktop_installation (machine_id, target, revision, sha256) "
                "VALUES (%s, 'macos-arm64', %s, 'deadbeef')",
                (active_machine_id, "a" * 40),
            )
            conn.execute(
                "INSERT INTO desktop_release_batch (batch_id, release_id, machine_id, target, phase, deadline, confirmed_session) "
                "VALUES (%s, %s, %s, 'macos-arm64', 'ready', clock_timestamp(), %s)",
                (batch_id, release_id, machine_id, session_id),
            )
            conn.execute(
                "INSERT INTO desktop_release_batch (batch_id, release_id, machine_id, target, phase, deadline) "
                "VALUES (%s, %s, %s, 'macos-arm64', 'draining', clock_timestamp() + interval '1 hour')",
                (active_batch_id, release_id, active_machine_id),
            )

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
            assert "sessions" in tables
            assert "client_device" not in tables
            assert "client_session" not in tables
            assert "gateway_migration" not in tables
            assert "desktop_package" not in tables
            assert "desktop_package_chunk" not in tables
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0007_retire_bindings"
            release_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'desktop_release'",
                    (schema,),
                )
            }
            assert "contract_version" not in release_columns
            assert "environment" not in release_columns
            occ = conn.execute(
                "SELECT state, receipt, receipt_history, lease_grant_id::text FROM occurrence WHERE workflow_id = 'wf-legacy'"
            ).fetchone()
            assert occ == ("started", receipt, [receipt], grant_id)
            assert conn.execute("SELECT count(*) FROM profile_lease").fetchone()[0] == 1
            assert conn.execute(
                "SELECT revision, superseded, pause_reason FROM desktop_release WHERE release_id = %s",
                (release_id,),
            ).fetchone() == ("a" * 40, True, "Retired legacy ZIP release")
            assert conn.execute(
                "SELECT phase FROM desktop_release_batch WHERE batch_id = %s", (batch_id,)
            ).fetchone()[0] == "ready"
            assert conn.execute(
                "SELECT phase FROM desktop_release_batch WHERE batch_id = %s", (active_batch_id,)
            ).fetchone()[0] == "superseded"

        # Once a source-pull release is registered, the first new desktop must be
        # assigned to it instead of the retired ZIP pin.
        new_release_id = uuid4()
        new_machine_id = uuid4()
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO desktop_release (release_id, revision, version) "
                "VALUES (%s, %s, '0.1.0')",
                (new_release_id, "b" * 40),
            )
            conn.execute(
                "INSERT INTO desktop_installation (machine_id, target, revision) "
                "VALUES (%s, 'macos-arm64', NULL)",
                (new_machine_id,),
            )
        store = Store(dsn)
        try:
            with store.connect() as db:
                assert releases.approved_release(db, "macos-arm64") is None
                active = dict(
                    db.execute(
                        text("SELECT * FROM desktop_release WHERE NOT superseded")
                    ).mappings().one()
                )
                assert active["revision"] == "b" * 40
            store.rollout.recover()
            assert store.rollout.summary().machine_id == new_machine_id
        finally:
            store.close()
        _assert_schema_parity(dsn)
    finally:
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


def test_migrate_rejects_incomplete_legacy_or_unmanaged_schema():
    root = os.environ.get("GATEWAY_TEST_DATABASE_URL")
    if not root:
        pytest.skip("set GATEWAY_TEST_DATABASE_URL to a disposable PostgreSQL database")
    for mode in ("partial_legacy", "unmanaged"):
        schema = f"bad_{mode}_{uuid4().hex}"
        with psycopg.connect(root, autocommit=True) as conn:
            conn.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
        try:
            dsn = make_conninfo(root, options="-c search_path=" + schema)
            with psycopg.connect(dsn) as conn:
                if mode == "partial_legacy":
                    conn.execute("CREATE TABLE gateway_migration (name text PRIMARY KEY)")
                    conn.execute("INSERT INTO gateway_migration VALUES ('001_sessions_occurrences.sql')")
                else:
                    conn.execute("CREATE TABLE desktop_session (session_id uuid PRIMARY KEY)")
            with pytest.raises(RuntimeError):
                migrate(dsn)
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


def test_global_batch_slot_preserves_active_and_historical_batches_across_rollback(gateway_env):
    downgrade(gateway_env, "0004_live_session_commands")
    active, prior, machine = uuid4(), uuid4(), uuid4()
    with psycopg.connect(gateway_env) as conn:
        conn.execute(
            "INSERT INTO desktop_installation (machine_id, target) VALUES (%s, 'macos-arm64')",
            (machine,),
        )
        conn.execute(
            "INSERT INTO desktop_release (release_id, revision, version, superseded) "
            "VALUES (%s, %s, '0.2.0', false), (%s, %s, '0.1.0', true)",
            (active, "a" * 40, prior, "b" * 40),
        )
        expected = conn.execute(
            "INSERT INTO desktop_release_batch (batch_id, release_id, machine_id, target, phase, deadline) "
            "VALUES (%s, %s, %s, 'macos-arm64', 'ready', now()), "
            "(%s, %s, %s, 'macos-arm64', 'switched', now() + interval '1 hour') "
            "RETURNING batch_id, phase, deadline",
            (uuid4(), prior, machine, uuid4(), active, machine),
        ).fetchall()
    migrate(gateway_env)
    with psycopg.connect(gateway_env) as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO desktop_release_batch (batch_id, release_id, machine_id, target, phase, deadline) "
            "VALUES (%s, %s, %s, 'windows-x86_64', 'assigned', now() + interval '1 hour')",
            (uuid4(), prior, machine),
        )
    downgrade(gateway_env, "0004_live_session_commands")
    with psycopg.connect(gateway_env) as conn:
        assert conn.execute(
            "SELECT batch_id, phase, deadline FROM desktop_release_batch ORDER BY phase"
        ).fetchall() == expected


@pytest.mark.asyncio
async def test_reupgrade_requires_fresh_reports_even_if_the_previous_redis_index_survived(
        gateway_env, monkeypatch, tmp_path):
    from dispatch_fixture import dispatch_lab
    from gateway_fixture import live_gateway
    from test_presence import pulse
    from test_release_schedule import register
    from test_releases import manifest

    async with dispatch_lab(monkeypatch, tmp_path) as first:
        worker = first.worker("old")
        await worker.report()
        first.api.public.post("/session/heartbeat", auth=worker.settings.auth,
                              json=pulse(worker)).raise_for_status()

    downgrade(gateway_env, "0004_live_session_commands")
    migrate(gateway_env)
    # Old Redis data may still be within its TTL. A brand new schedule
    # cannot regard those scores as confirmed inventory for this attempt.
    with live_gateway(tls=first.tls) as retry:
        release = register(retry, manifest())
        assert release["presenceStatus"] == "rebuilding"
        assert not release["batches"] and not release["onlineReady"]
        stale = retry.public.post("/session/heartbeat", auth=worker.settings.auth, json=pulse(worker, 2))
        assert stale.status_code == 409


def test_database_only_rollback_preserves_current_contact_and_retires_previous_workers(gateway_env):
    from gateway_fixture import MACHINES, live_gateway
    from test_publish_api import claim
    from test_release_schedule import worker

    with live_gateway() as gateway:
        first = worker(gateway, MACHINES[0])["sessionId"]
        current = worker(gateway, MACHINES[0])["sessionId"]
        revoked = worker(gateway, MACHINES[1])["sessionId"]
        gateway.internal.post(f"/internal/sessions/{revoked}/revoke").raise_for_status()
        assert claim(gateway, current, MACHINES[0]) is None
        details = gateway.internal.get(f"/internal/sessions/{current}").raise_for_status().json()
        assert details["lastContactAt"] > details["reportedAt"]

    downgrade(gateway_env, "0004_live_session_commands")
    with psycopg.connect(gateway_env) as db:
        contacts = dict(db.execute("""
            SELECT session_id::text, last_contact_at FROM desktop_session
            WHERE last_contact_at > clock_timestamp() - interval '90 seconds'
        """))
        assert first not in contacts and revoked not in contacts
        assert contacts[current].isoformat() == details["lastContactAt"].replace("Z", "+00:00")

    _upgrade(gateway_env, "0006_presence_epoch")
    migrate(gateway_env)
    _assert_schema_parity(gateway_env)
    with live_gateway() as upgraded:
        release = upgraded.internal.post("/internal/releases", json={
            "revision": "1" * 40, "version": "0.1.0",
        }).raise_for_status().json()
        selected, = release["batches"]
        assert selected["machineId"] == MACHINES[0]
