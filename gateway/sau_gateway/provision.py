"""Initialize the dedicated gateway database on the existing Postiz PostgreSQL server."""

import os
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict


class ProvisionError(Exception):
    pass


def provision(dsn: str, host: str, port: str) -> None:
    # The administrator password must only be used against the configured Postiz server.
    target = conninfo_to_dict(dsn)
    expected = {"user": "gateway_app", "dbname": "gateway", "host": host}
    if (any(target.get(k) != v for k, v in expected.items())
            or target.get("port", "5432") != port or not target.get("password")
            or target.keys() - {"host", "port", "user", "password", "dbname", "sslmode"}):
        raise ProvisionError("gateway-database must identify gateway_app on the configured Postiz server")

    # PGPASSWORD is mounted only in this init container. The application and migrations
    # always connect as gateway_app. Keep one session lock across CREATE DATABASE,
    # which PostgreSQL requires to run outside a transaction.
    with psycopg.connect(host=host, port=port, dbname="postgres", user="postiz",
                         connect_timeout=8, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(hashtext('publish-task-gateway-provision'))")
        role = admin.execute("""
            SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                   OR rolbypassrls OR EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)),
                   rolpassword IS NULL
              FROM pg_authid r WHERE rolname = 'gateway_app'
        """).fetchone()
        if role and not role[0]:
            raise ProvisionError("gateway_app must be a dedicated unprivileged login")
        owner = admin.execute("""
            SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'gateway'
        """).fetchone()
        if owner and owner[0] != "gateway_app":
            raise ProvisionError("the existing gateway database has another owner")
        if not role or role[1]:
            verifier = admin.pgconn.encrypt_password(target["password"].encode(), b"gateway_app",
                                                     b"scram-sha-256").decode("ascii")
            change = ("ALTER ROLE gateway_app PASSWORD {}" if role else
                      "CREATE ROLE gateway_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                      "NOREPLICATION NOBYPASSRLS PASSWORD {}")
            admin.execute(sql.SQL(change).format(sql.Literal(verifier)))
        if not owner:
            admin.execute("CREATE DATABASE gateway OWNER gateway_app")
        admin.execute("REVOKE CONNECT, TEMPORARY ON DATABASE gateway FROM PUBLIC")

    # In particular, an already initialized role must match the Secret. A rollout
    # must not silently change the password of a role that is already in use.
    with psycopg.connect(dsn, connect_timeout=8) as gateway:
        gateway.execute("SELECT 1")


if __name__ == "__main__":
    try:
        provision(os.environ["GATEWAY_DATABASE_URL"], os.environ.get("PGHOST", "postiz-postgres"),
                  os.environ.get("PGPORT", "5432"))
    except ProvisionError as exc:
        sys.exit(str(exc))
    except psycopg.Error as exc:
        # libpq and SQL errors may include connection options or a password verifier.
        sys.exit(f"Gateway PostgreSQL provision failed ({exc.sqlstate or type(exc).__name__})")
