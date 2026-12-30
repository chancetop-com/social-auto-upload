"""Check Jenkins' migration target without disclosing libpq options or SQL errors."""
import argparse
import os
import sys

from alembic.script import ScriptDirectory
import psycopg
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import Column, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import dialect

from sau_gateway.database import MIGRATION_DIRECTORY
from sau_gateway.schema import Base

# pg_get_expr deparses the migrations' text IN list as a typed ANY array.
ACTIVE_BATCH = "(phase = ANY (ARRAY['assigned'::text, 'draining'::text, 'staging'::text, 'switched'::text]))"
RELEASE_PREDICATES = {
    "desktop_release_current": "(NOT superseded)",
    "desktop_one_active_batch": ACTIVE_BATCH,
    "desktop_global_batch": ACTIVE_BATCH,
}


def required_columns(pending: set[str]) -> dict[str, dict[str, Column]]:
    """Start at the candidate and undo just the changes not yet applied."""
    required = {name: dict(table.columns.items()) for name, table in Base.metadata.tables.items()}
    if "0007_retire_bindings" in pending:
        del required["desktop_installation"]["binding_revoked"]
        del required["desktop_session"]["invalidation_pending"]
    if "0006_presence_epoch" in pending:
        del required["desktop_release_schedule"]["presence_epoch"]
        del required["desktop_installation"]["presence_due_at"]
    if "0005_release_schedule" in pending:
        del required["desktop_release_schedule"]
    if "0003_desktop_session_reported_at" in pending:
        del required["desktop_session"]["reported_at"]
    if "0002_release_without_environment" in pending:
        required["desktop_release"]["environment"] = Column(Text, nullable=False)
    return required


def check_columns(db, required):
    pg = dialect()
    columns = {(table, name): (kind, nullable, default) for table, name, kind, nullable, default in db.execute("""
        SELECT t.relname, a.attname, format_type(a.atttypid, a.atttypmod), NOT a.attnotnull, a.atthasdef
        FROM pg_class t JOIN pg_attribute a ON a.attrelid = t.oid
        WHERE t.relnamespace = 'public'::regnamespace AND t.relkind IN ('r', 'p')
              AND a.attnum > 0 AND NOT a.attisdropped
    """)}
    for table, fields in required.items():
        for name, column in fields.items():
            kind, nullable, default = columns[table, name]
            if (kind != column.type.compile(dialect=pg).lower() or nullable != column.nullable
                    or (column.server_default is not None and not default)):
                raise ValueError("incomplete column definition")


def check_keys(db, required):
    # Missing primary keys lose lease exclusion. A missing partial unique
    # index allows multiple active desktop releases or batches.
    keys = set()
    for table, index, primary, predicate, fields in db.execute("""
        SELECT t.relname, i.relname, k.indisprimary, pg_get_expr(k.indpred, k.indrelid),
               ARRAY(SELECT pg_get_indexdef(k.indexrelid, pos, false)
                     FROM generate_series(1, k.indnkeyatts) pos ORDER BY pos)
        FROM pg_index k JOIN pg_class t ON k.indrelid = t.oid JOIN pg_class i ON k.indexrelid = i.oid
        WHERE t.relnamespace = 'public'::regnamespace AND k.indisunique AND k.indisvalid AND k.indisready
    """):
        if predicate is not None and predicate != RELEASE_PREDICATES.get(index):
            continue
        keys.add((table, index if predicate is not None else None, primary, tuple(fields)))
    legacy = "environment" in required["desktop_release"]
    for name in required:
        table = Base.metadata.tables[name]
        if table.primary_key and (name, None, True, tuple(table.primary_key.columns.keys())) not in keys:
            raise ValueError("missing primary key")
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                fields = tuple(constraint.columns.keys())
                if legacy and name == "desktop_release":
                    fields = ("environment", "revision")
                if (name, None, False, fields) not in keys:
                    raise ValueError("missing unique key")
        for index in table.indexes:
            if not index.unique or (index.name == "desktop_global_batch" and "desktop_release_schedule" not in required):
                continue
            fields = tuple(expr.name if isinstance(expr, Column) else str(expr) for expr in index.expressions)
            if legacy and name == "desktop_release":
                fields = ("environment",)
            if (name, index.name, False, fields) not in keys:
                raise ValueError("missing release index")


def verify(namespace: str, phase: str) -> None:
    dsn = os.environ["GATEWAY_DATABASE_URL"]
    params = conninfo_to_dict(dsn)
    expected = {"host": f"postiz-postgres.{namespace}.svc.cluster.local",
                "port": "5432", "dbname": "gateway", "user": "gateway_app"}
    if (any(params.get(key) != value for key, value in expected.items())
            or not params.get("password")
            or params.keys() - expected.keys() - {"password", "sslmode"}
            or any(name in os.environ for name in ("PGSERVICE", "PGHOSTADDR", "PGOPTIONS"))):
        raise ValueError("invalid migration target")

    with psycopg.connect(dsn, connect_timeout=8) as db:
        privileges = db.execute("""
            SELECT r.rolcanlogin AND d.datdba = r.oid
                   AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                            OR r.rolbypassrls OR EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid))
                   AND current_schema = 'public' AND has_schema_privilege('public', 'USAGE')
                   AND has_schema_privilege('public', 'CREATE')
            FROM pg_database d JOIN pg_roles r ON r.rolname = current_user
            WHERE current_database() = 'gateway' AND d.datname = current_database()
                  AND session_user = 'gateway_app' AND current_user = session_user
        """).fetchone()
        if privileges != (True,):
            raise ValueError("expected gateway_app ownership and restricted login")

        scripts = ScriptDirectory(MIGRATION_DIRECTORY)
        head = scripts.get_current_head()
        if not head:
            raise ValueError("missing candidate revision")
        tables = dict(db.execute("SELECT tablename, tableowner FROM pg_tables WHERE schemaname = 'public'"))
        if (not tables and namespace == "uat" and phase == "before"
                and os.environ.get("MODE") == "DATABASE_ONLY"):
            # A schema can still contain views, sequences, types or routines after
            # an interrupted installation, even when pg_tables reports nothing.
            if db.execute("""
                SELECT 1 FROM pg_depend
                WHERE refclassid = 'pg_namespace'::regclass AND refobjid = 'public'::regnamespace
                LIMIT 1
            """).fetchone():
                raise ValueError("partially initialized schema")
            print(f"{namespace} gateway empty, candidate {head}")
            return
        if "alembic_version" not in tables or any(owner != "gateway_app" for owner in tables.values()):
            raise ValueError("unmanaged schema")
        versions = db.execute("SELECT version_num FROM public.alembic_version").fetchall()
        if len(versions) != 1 or versions[0][0] not in {step.revision for step in scripts.walk_revisions()}:
            raise ValueError("unknown migration revision")
        current = versions[0][0]
        if phase == "after" and current != head:
            raise ValueError("migration did not reach the candidate")
        pending = {step.revision for step in scripts.iterate_revisions(head, current)}
        required = required_columns(pending)
        check_columns(db, required)
        check_keys(db, required)
        if "desktop_release_schedule" in required:
            rows = db.execute("SELECT singleton FROM public.desktop_release_schedule LIMIT 2").fetchall()
            if rows != [(True,)]:
                raise ValueError("expected the initialized release schedule")
        print(f"{namespace} gateway {phase} migration {current}, candidate {head}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("namespace", choices=("dev", "uat"))
    parser.add_argument("phase", choices=("before", "after"))
    args = parser.parse_args()
    try:
        verify(args.namespace, args.phase)
    except Exception:
        print(f"Gateway {args.phase} migration check failed. Stop and inspect the target and schema.", file=sys.stderr)
        sys.exit(1)
