"""Check Jenkins' migration target without disclosing libpq options or SQL errors."""
import argparse
import os
import sys

from alembic.script import ScriptDirectory
import psycopg
from psycopg.conninfo import conninfo_to_dict

from sau_gateway.database import MIGRATION_DIRECTORY
from sau_gateway.schema import Base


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
        if not {"occurrence", "desktop_session", "sessions"} <= tables.keys():
            raise ValueError("incomplete schema")
        if current == head:
            columns = set(db.execute("""
                SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'
            """))
            for table in Base.metadata.tables.values():
                if any((table.name, column.name) not in columns for column in table.columns):
                    raise ValueError("missing candidate column")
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
