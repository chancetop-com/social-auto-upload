from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
import os
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import and_, bindparam, case, cast, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.types import BigInteger, DateTime

from . import deadlines, leases, releases
from .models import CheckReceipt, PublishReceipt, PublishTask
from .routing import Scope
from .presence import Presence
from .schema import AuthSession, Base, DesktopInstallation, DesktopSession, Occurrence, build_engine
from .session_cache import SessionCache


class Missing(Exception):
    pass


class Conflict(Exception):
    pass


@dataclass(frozen=True)
class ClaimDecision:
    task: dict | None = None
    batch_id: UUID | None = None
    may_prepare: bool = False
    scope: Scope | None = None
    expiry: deadlines.LeaseExpiry | None = None
    slot_delay: float | None = None


@dataclass(frozen=True)
class ReturnedCapacity:
    session: bool = False
    profile: bool = False


MIGRATION_LOCK_ID = 893672101
INITIAL_SCHEMA_REVISION = "0001_initial_schema"
MIGRATION_DIRECTORY = str(files("sau_gateway").joinpath("alembic"))
LEGACY_SQL_MIGRATIONS = frozenset(
    {
        "001_sessions_occurrences.sql",
        "002_publish_start.sql",
        "029_occurrence_deadlines.sql",
        "030_result_evidence.sql",
        "031_media_preparation.sql",
        "035_profile_leases.sql",
        "038_desktop_releases.sql",
        "038b_defective_desktop_packages.sql",
    }
)


def one(result) -> dict | None:
    row = result.mappings().first()
    return dict(row) if row is not None else None


def all_rows(result) -> list[dict]:
    return [dict(row) for row in result.mappings()]


def _ensure_auth_sessions(conn) -> None:
    """Add the kiosk session table when adopting a pre-Alembic SQL schema.

    Keep this DDL in sync with the single initial Alembic revision: a legacy
    database is stamped at that revision, so its schema must already match.
    """
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS sessions ("
            "token uuid PRIMARY KEY, "
            "device_id uuid NOT NULL, "
            "version text, "
            "created_at timestamptz NOT NULL DEFAULT clock_timestamp(), "
            "updated_at timestamptz NOT NULL DEFAULT clock_timestamp())"
        )
    )
    conn.execute(
        text("CREATE INDEX IF NOT EXISTS sessions_device_id ON sessions (device_id)")
    )


def _adopt_legacy_sql_schema(conn, cfg: Config) -> None:
    existing = {
        row[0]
        for row in conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        )
    }
    if "alembic_version" in existing:
        return
    if "gateway_migration" in existing:
        applied = {
            row[0] for row in conn.execute(text("SELECT name FROM gateway_migration"))
        }
        missing = sorted(LEGACY_SQL_MIGRATIONS - applied)
        if missing:
            raise RuntimeError(
                "Legacy gateway schema is missing required SQL migrations before Alembic adoption: "
                + ", ".join(missing)
            )
        # Retire every legacy ZIP release before adopting the source-pull schema.
        # Otherwise approved_release() keeps selecting an unbuildable old pin and
        # the scheduler excludes new desktops behind its ready batch.
        conn.execute(
            text(
                "UPDATE desktop_release SET superseded = true, "
                "pause_reason = COALESCE(pause_reason, 'Retired legacy ZIP release')"
            )
        )
        conn.execute(
            text(
                "UPDATE desktop_release_batch SET phase = 'superseded' "
                "WHERE phase IN ('assigned', 'draining', 'staging', 'switched')"
            )
        )
        conn.execute(text("DROP TABLE IF EXISTS desktop_package_chunk"))
        conn.execute(text("DROP TABLE IF EXISTS desktop_package"))
        conn.execute(text("ALTER TABLE desktop_release DROP COLUMN IF EXISTS packages"))
        conn.execute(text("ALTER TABLE desktop_release DROP COLUMN IF EXISTS contract_version"))
        conn.execute(text("ALTER TABLE desktop_installation DROP COLUMN IF EXISTS sha256"))
        conn.execute(text("DROP TABLE gateway_migration"))
        _ensure_auth_sessions(conn)
        command.stamp(cfg, INITIAL_SCHEMA_REVISION)
        return
    overlap = sorted(existing & set(Base.metadata.tables.keys()))
    if overlap:
        raise RuntimeError(
            "Existing gateway tables found without alembic_version or gateway_migration: "
            + ", ".join(overlap)
        )


@contextmanager
def _migration_config(dsn: str):
    engine = build_engine(dsn, null_pool=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": MIGRATION_LOCK_ID})
            cfg = Config()
            cfg.set_main_option("script_location", MIGRATION_DIRECTORY)
            cfg.attributes["connection"] = conn
            yield cfg
    finally:
        engine.dispose()


def migrate(dsn: str) -> None:
    with _migration_config(dsn) as cfg:
        _adopt_legacy_sql_schema(cfg.attributes["connection"], cfg)
        command.upgrade(cfg, "head")


def downgrade_revisions() -> tuple[str, ...]:
    scripts = ScriptDirectory(MIGRATION_DIRECTORY)
    return tuple(step.revision for step in scripts.walk_revisions(base=INITIAL_SCHEMA_REVISION))


def downgrade(dsn: str, revision: str) -> None:
    # Only full revision IDs at or above the floor are valid operator targets.
    # Alembic also accepts expressions such as "base" and "-2" which can drop every table.
    if revision not in downgrade_revisions():
        raise ValueError(f"Expected a full downgrade revision at or above {INITIAL_SCHEMA_REVISION}")
    with _migration_config(dsn) as cfg:
        command.downgrade(cfg, revision)


RECORD = (
    'workflow_id AS "workflowId", state, session_id AS "sessionId", task, receipt, '
    'claim_deadline AS "claimDeadlineAt", result_deadline AS "resultDeadlineAt", '
    'claimed_at AS "claimedAt", lease_grant_id AS "leaseGrantId", lease_expires_at AS "leaseExpiresAt", '
    'overdue_at AS "overdueAt", publish_started_at AS "publishStartedAt", receipt_history AS "receiptHistory"'
)

_OCCURRENCE_COLUMNS = (
    Occurrence.workflow_id.label("workflowId"),
    Occurrence.state,
    Occurrence.session_id.label("sessionId"),
    Occurrence.task,
    Occurrence.receipt,
    Occurrence.claim_deadline.label("claimDeadlineAt"),
    Occurrence.result_deadline.label("resultDeadlineAt"),
    Occurrence.claimed_at.label("claimedAt"),
    Occurrence.lease_grant_id.label("leaseGrantId"),
    Occurrence.lease_expires_at.label("leaseExpiresAt"),
    Occurrence.overdue_at.label("overdueAt"),
    Occurrence.publish_started_at.label("publishStartedAt"),
    Occurrence.receipt_history.label("receiptHistory"),
)


class Store:
    def __init__(self, dsn: str, *, watch_expiry=False):
        self.watch_expiry = watch_expiry
        self.rollout = releases.Rollout(self)
        self.dsn = dsn
        self.engine = build_engine(dsn)
        self.session_cache = SessionCache()
        self.presence = Presence(self, self.session_cache.redis, releases.online_seconds)
        self.lease_policy = leases.LeasePolicy.from_env()
        self.claim_seconds = int(os.environ.get("GATEWAY_CLAIM_TIMEOUT_SECONDS", 1800))
        self.result_seconds = int(os.environ.get("GATEWAY_RESULT_TIMEOUT_SECONDS", 1800))
        if min(self.claim_seconds, self.result_seconds) <= 0:
            raise ValueError("Occurrence timeouts must be positive")

    def connect(self):
        return self.engine.begin()

    def close(self):
        self.rollout.close()
        self.session_cache.close()
        self.engine.dispose()

    def ready(self):
        with self.connect() as db:
            db.execute(select(DesktopSession.client_id).limit(0))
            db.execute(select(AuthSession.token).limit(0))

    def create_auth_session(self, device_id, token=None, version=None):
        """Create or refresh a kiosk-style session.

        A known token is refreshed in place and may move to another device, exactly
        like kiosk-app-api's SessionService. An unknown or absent token gets a new
        one; callers persist the returned token.
        """
        with self.connect() as db:
            session = None
            changed = False
            if token is not None:
                existing = one(
                    db.execute(
                        select(AuthSession.token, AuthSession.device_id, AuthSession.version)
                        .where(AuthSession.token == token)
                        .with_for_update()
                    )
                )
                if existing is not None:
                    values = {}
                    if existing["device_id"] != device_id:
                        values["device_id"] = device_id
                    if existing["version"] != version:
                        values["version"] = version
                    if values:
                        values["updated_at"] = func.clock_timestamp()
                        db.execute(
                            update(AuthSession).where(AuthSession.token == token).values(**values)
                        )
                        changed = True
                    session = {"token": existing["token"], "deviceId": device_id}
            if session is None:
                new_token = uuid4()
                db.execute(
                    pg_insert(AuthSession).values(
                        token=new_token,
                        device_id=device_id,
                        version=version,
                    )
                )
                session = {"token": new_token, "deviceId": device_id}
                changed = True
        if changed:
            self.session_cache.put(session)
        return session

    def auth_session(self, token):
        cached = self.session_cache.get(token)
        if cached is not None:
            return cached
        with self.connect() as db:
            row = one(
                db.execute(
                    select(AuthSession.token, AuthSession.device_id)
                    .where(AuthSession.token == token)
                )
            )
            if row is None:
                return None
            session = {"token": row["token"], "deviceId": row["device_id"]}
        self.session_cache.put(session)
        return session

    def require_owner(self, session_id, client_id, *, with_report=False, contact=False, returning_slot=False):
        # The owner is immutable for the lifetime of the session.
        with self.connect() as db:
            # Only a new poll is a contact. Internal rechecks should neither
            # rewrite the row nor extend the lifetime of a lost connection.
            if contact or returning_slot:
                query = select(DesktopSession.report, DesktopInstallation.worker_session).outerjoin(
                    DesktopInstallation, DesktopInstallation.machine_id == DesktopSession.client_id)
            else:
                query = select(DesktopSession.report if with_report else 1)
            found = db.execute(query.where(
                DesktopSession.session_id == session_id,
                DesktopSession.client_id == client_id,
            )).first()
            if found is None:
                raise Missing()
            if returning_slot:
                return found[0] if self._current(found[0], session_id, found[1]) else None
            if contact and not self._current(found[0], session_id, found[1]):
                raise Conflict()
        if contact:
            self.record_contact(session_id, client_id, found[0])
        if with_report:
            return found[0]

    def record_contact(self, session_id, client_id, report):
        """A verified poll or a committed slot return, never a new snapshot."""
        if self.presence.redis is not None:
            self.presence.touch_session(session_id, client_id, report)
            return
        current = update(DesktopSession).where(DesktopSession.session_id == session_id,
                                               DesktopSession.client_id == client_id)
        if report["mode"] == "worker" and report.get("installation"):
            current = current.where(select(1).where(
                DesktopInstallation.machine_id == client_id, DesktopInstallation.worker_session == session_id
            ).exists())
        with self.connect() as db:
            db.execute(current.values(last_contact_at=func.clock_timestamp()))

    @staticmethod
    def _current(report, session_id, current):
        return report["mode"] != "worker" or not report.get("installation") or session_id == current

    def _lock_installation(self, db, installation, session_id):
        # Serialize the first registration as well as later handoffs. A
        # claimant holds its own session lock until task or preparation commit.
        row = releases.lock_installation(db, installation.machineId)
        if row is None:
            db.execute(pg_insert(DesktopInstallation).values(
                machine_id=installation.machineId, target=installation.target,
                revision=installation.revision).on_conflict_do_nothing())
            row = releases.lock_installation(db, installation.machineId)
        current = row["worker_session"]
        if current and current != session_id:
            self._retire(db, current)
        return row

    def _retire(self, db, session_id):
        # The UPDATE takes the same session lock as a concurrent claim.
        db.execute(update(DesktopSession).where(DesktopSession.session_id == session_id)
                   .values(invalidation_pending=self.presence.redis is not None))

    def flush_invalidations(self):
        """Drain only retired rows, outside the transaction that changed the binding."""
        pending = DesktopSession.invalidation_pending
        while self.presence.redis is not None:
            with self.connect() as db:
                rows = db.execute(select(DesktopSession.session_id, DesktopSession.client_id,
                                         DesktopSession.reported_at).where(pending).limit(128)).all()
            if not rows:
                return
            for sid, client, stamp in rows:
                if not self.presence.revoke(sid, client, stamp):
                    return
            with self.connect() as db:
                db.execute(update(DesktopSession).where(
                    pending, DesktopSession.session_id.in_([r.session_id for r in rows])
                ).values(invalidation_pending=False))
            if len(rows) < 128:
                return

    def report(self, session, client_id):
        if self.presence.redis is None:
            return self._report(session, client_id)
        with self.presence.index.admission(client_id):
            return self._report(session, client_id)

    def _report(self, session, client_id):
        install = session.installation if session.mode == "worker" else None
        online = self.presence.pair_online(session.sessionId, client_id) if install else None
        with self.connect() as db:
            previous_installation = self._lock_installation(db, install, session.sessionId) if install else None
            current = previous_installation["worker_session"] if previous_installation else None
            pending = False
            payload = session.model_dump(mode="json")
            if not session.installation:
                payload.pop("installation")
            if session.releaseCheckConfigured is None:
                payload.pop("releaseCheckConfigured")
            if session.reportSequence is None:
                payload.pop("reportSequence")
            if not session.recheckingStarts:
                payload.pop("recheckingStarts")
            if not session.draining:
                payload.pop("draining")
            previous_sequence = DesktopSession.report["reportSequence"].astext
            # Read the prior version under the upsert's row lock. Referencing
            # it in the conflict guard captures it before replacing the report.
            previous = (
                select(DesktopSession.report, DesktopSession.last_contact_at)
                .where(DesktopSession.session_id == session.sessionId)
                .with_for_update()
                .cte("previous")
            )
            stmt = pg_insert(DesktopSession).values(
                session_id=session.sessionId,
                client_id=client_id,
                report=payload,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[DesktopSession.session_id],
                set_={
                    "report": stmt.excluded.report,
                    "reported_at": func.clock_timestamp(),
                    **({"last_contact_at": func.clock_timestamp()} if self.presence.redis is None else {}),
                },
                where=and_(
                    DesktopSession.client_id == stmt.excluded.client_id,
                    DesktopSession.report["mode"].astext == stmt.excluded.report["mode"].astext,
                    DesktopSession.report["installation"].is_not_distinct_from(
                        stmt.excluded.report["installation"]
                    ),
                    # A cancelled heartbeat can still commit after a newer report.
                    # Older workers never set a sequence on their process UUID.
                    or_(previous_sequence.is_(None),
                        cast(previous_sequence, BigInteger) < (session.reportSequence or 0)),
                    select(previous).exists(),
                ),
            ).returning(
                DesktopSession.session_id.label("sessionId"),
                (DesktopSession.reported_at if self.presence.redis is not None else
                 DesktopSession.last_contact_at).label("lastContactAt"),
                select(previous.c.report).scalar_subquery().label("previous"),
            )
            if install and self.presence.redis is None:
                stmt = stmt.returning(select(previous.c.last_contact_at).scalar_subquery().label("priorContact"))
            result = one(db.execute(stmt))
            if not result:
                # A concurrent first registration can conflict with INSERT
                # while still invisible to the prior-row snapshot. Retry once
                # under the same lock, including all ownership/sequence guards.
                result = one(db.execute(stmt))
            if not result:
                raise Conflict()
            prior = result.pop("previous")
            prior_contact = result.pop("priorContact", None)
            if session.reportSequence is not None:
                result["reportSequence"] = session.reportSequence
            if install:
                # Only a new process UUID may take over. Existing session rows
                # survive replacement or revocation for authorized late receipts.
                if prior is not None and current != session.sessionId:
                    raise Conflict()
                pending = releases.observe(
                    db,
                    install.machineId,
                    install.target,
                    install.revision,
                    session.sessionId,
                    previous=previous_installation, online=online, reported_at=result["lastContactAt"],
                )
                # In database-only mode discovery can have refreshed just the
                # Supervisor. Reconsider the pair when its Worker comes back.
                if (not pending and prior_contact is not None and
                        (result["lastContactAt"] - prior_contact).total_seconds() >= releases.online_seconds()):
                    releases.request_schedule(db)
                    pending = True
        enabled, restored = self.presence.bind(session, client_id, result["lastContactAt"], current)
        if pending:
            self.rollout.recover()
        elif restored:
            self._reschedule_return()
        result.update(heartbeatEnabled=enabled, upgradePending=False)
        return result, prior is not None and Scope.from_report(prior) != Scope.from_report(payload)

    def _reschedule_return(self):
        with self.connect() as db:
            releases.request_schedule(db)
        self.rollout.recover()

    def heartbeat(self, body, client_id):
        accepted, restored = self.presence.heartbeat(body, client_id)
        if not accepted:
            return None
        if restored:
            self._reschedule_return()
        return {**body.model_dump(), "upgradePending": False}

    def revoke_binding(self, session_id):
        """Retire one installation binding, retaining the session and its grants."""
        with self.connect() as db:
            client = db.scalar(select(DesktopSession.client_id).where(
                DesktopSession.session_id == session_id,
                DesktopSession.report["mode"].astext == "worker",
                DesktopSession.report["installation"].is_not(None)))
            if client is None:
                raise Missing()
            current = db.scalar(select(DesktopInstallation.worker_session).where(
                DesktopInstallation.machine_id == client).with_for_update())
            if current == session_id:
                self._retire(db, session_id)
                db.execute(update(DesktopInstallation).where(
                    DesktopInstallation.machine_id == client).values(
                        worker_session=None, binding_revoked=True, presence_due_at=None))
        # A retry may find a previous, already committed revocation.
        self.flush_invalidations()
        return current == session_id

    def session(self, session_id):
        with self.connect() as db:
            row = one(
                db.execute(
                    select(
                        DesktopSession.report,
                        DesktopSession.reported_at.label("reportedAt"),
                        DesktopSession.last_contact_at,
                        DesktopInstallation.worker_session,
                        func.clock_timestamp().label("now"),
                    ).outerjoin(DesktopInstallation, DesktopInstallation.machine_id == DesktopSession.client_id)
                    .where(DesktopSession.session_id == session_id)
                )
            )
            if row is None:
                raise Missing()
        if self.presence.redis is None:
            contact = row["last_contact_at"]
            online = (row["now"] - row["last_contact_at"]).total_seconds() < releases.online_seconds()
        else:
            contact, online = self.presence.contact(self.presence.sessions, session_id)
        if not self._current(row["report"], session_id, row["worker_session"]):
            online = False
        return {**row["report"], "lastContactAt": contact or row["reportedAt"],
                "reportedAt": row["reportedAt"], "online": online}

    def browser_windows(self):
        """Every window reported by an online worker, freshest name per key."""
        if self.presence.redis is None:
            # Explicit database-only development mode.
            live = """
                SELECT session_id, reported_at AS confirmed
                FROM desktop_session WHERE last_contact_at >
                    clock_timestamp() - make_interval(secs => :online_seconds)
            """
            args = {"online_seconds": releases.online_seconds()}
        else:
            evidence = self.presence.snapshot()
            live = """
                SELECT * FROM unnest(CAST(:ids AS uuid[]), CAST(:times AS timestamptz[]))
                    AS online(session_id, confirmed)
            """
            args = {"ids": list(evidence.sessions),
                    "times": [evidence.confirmed.get(sid) for sid in evidence.sessions]}
        with self.connect() as db:
            rows = all_rows(db.execute(text(f"""
                WITH online AS ({live})
                SELECT provider, "profileId", name FROM (
                    SELECT DISTINCT ON (p->>'provider', profile->>'profileId')
                        p->>'provider' AS provider,
                        profile->>'profileId' AS "profileId",
                        coalesce(profile->>'name', '') AS name
                    FROM desktop_session s JOIN online USING (session_id)
                    CROSS JOIN LATERAL jsonb_array_elements(s.report->'providers') AS p
                    CROSS JOIN LATERAL jsonb_array_elements(p->'profiles') AS profile
                    WHERE s.report->>'mode' = 'worker'
                      AND (s.report->'installation' IS NULL OR EXISTS (
                          SELECT 1 FROM desktop_installation m
                          WHERE m.machine_id = s.client_id AND m.worker_session = s.session_id))
                      AND (p->>'available')::boolean
                    ORDER BY p->>'provider', profile->>'profileId',
                        coalesce(online.confirmed, s.reported_at) DESC, s.session_id
                ) visible
                ORDER BY provider, name, "profileId"
            """), args))
        return {"count": len(rows), "windows": rows}

    def enqueue(self, task, target_session=None):
        with self.connect() as db:
            payload = task.model_dump(mode="json", exclude_unset=True)
            claim_deadline = None
            if isinstance(task, PublishTask):
                claim_deadline = func.coalesce(
                    cast(payload.get("claimDeadlineAt"), DateTime(timezone=True)),
                    func.coalesce(
                        cast(payload.get("earliestPublishAt"), DateTime(timezone=True)),
                        func.clock_timestamp(),
                    )
                    + func.make_interval(0, 0, 0, 0, 0, 0, self.claim_seconds),
                )
            inserted = db.scalar(
                pg_insert(Occurrence)
                .values(
                    workflow_id=task.workflowId,
                    task=payload,
                    target_session=target_session,
                    claim_deadline=claim_deadline,
                )
                .on_conflict_do_nothing(index_elements=[Occurrence.workflow_id])
                .returning(Occurrence.workflow_id)
            )
            if inserted is None and target_session is not None:
                owner = db.scalar(select(Occurrence.target_session).where(Occurrence.workflow_id == task.workflowId))
                if owner != target_session:
                    raise Conflict()
            holder = leases.holder(db, task) if inserted is not None and not target_session else None
            return self._get(db, task.workflowId), inserted is not None, holder

    def _get(self, db, workflow_id):
        db.execute(
            update(Occurrence)
            .where(
                Occurrence.workflow_id == workflow_id,
                Occurrence.state == "pending",
                Occurrence.claim_deadline <= func.clock_timestamp(),
            )
            .values(state="timed_out", completed_at=func.clock_timestamp())
        )
        db.execute(
            update(Occurrence)
            .where(
                Occurrence.workflow_id == workflow_id,
                Occurrence.state.in_(("claimed", "started")),
                Occurrence.result_deadline <= func.clock_timestamp(),
                Occurrence.task["action"].astext != "check",
            )
            .values(state="unknown", overdue_at=func.clock_timestamp())
        )
        row = one(
            db.execute(select(*_OCCURRENCE_COLUMNS).where(Occurrence.workflow_id == workflow_id))
        )
        if row is None:
            raise Missing()
        return row

    def get(self, workflow_id):
        with self.connect() as db:
            return self._get(db, workflow_id)

    def revoke(self, ref):
        with self.connect() as db:
            row = one(
                db.execute(
                    select(
                        Occurrence.state,
                        Occurrence.publish_started_at,
                        Occurrence.receipt,
                    )
                    .where(
                        Occurrence.workflow_id == ref.workflowId,
                        Occurrence.task["organizationId"].astext == ref.organizationId,
                        Occurrence.task["postId"].astext == ref.postId,
                        Occurrence.task["action"].astext != "check",
                    )
                    .with_for_update()
                )
            )
            if row is None:
                raise Missing()
            # Postiz serializes binding revocation against its own authorize-start commit.
            # A delayed revocation still supplies definite evidence for an unstarted overdue claim.
            if (
                not row["publish_started_at"]
                and not row["receipt"]
                and row["state"] in ("pending", "claimed", "timed_out", "unknown")
            ):
                receipt = {
                    "outcome": "failed",
                    "reason": "authorization_declined",
                    "cliInvoked": False,
                    "exitCode": None,
                }
                db.execute(
                    text(
                        "UPDATE occurrence SET state = 'failed', receipt = :receipt, "
                        "receipt_history = receipt_history || jsonb_build_array(CAST(:receipt AS jsonb)), "
                        "completed_at = clock_timestamp() "
                        "WHERE workflow_id = :workflow_id"
                    ).bindparams(bindparam("receipt", type_=JSONB)),
                    {"receipt": receipt, "workflow_id": ref.workflowId},
                )
            return self._get(db, ref.workflowId)

    @staticmethod
    def _admission_block(db, session_id, report):
        # Both queues must check this under their own session row lock. A
        # delayed report can advertise a free slot after another poll took it.
        status = releases.claim_status(db, report)
        if status is None:
            raise Conflict()
        if status.blocked or report.get("draining") or not report["freeSlots"]:
            return ClaimDecision(scope=Scope.from_report(report), batch_id=status.batch_id)
        occupied, delay = leases.slot_availability(db, session_id)
        if occupied >= report["capacity"]:
            return ClaimDecision(scope=Scope.from_report(report), slot_delay=max(0, float(delay)))

    @staticmethod
    def _locked_report(db, session_id):
        report = db.scalar(select(DesktopSession.report).where(
            DesktopSession.session_id == session_id,
        ).with_for_update())
        if report is None:
            raise Missing()
        return report

    def claim(self, session_id) -> ClaimDecision:
        with self.connect() as db:
            report = self._locked_report(db, session_id)
            if denied := self._admission_block(db, session_id, report):
                return denied
            scope = Scope.from_report(report)
            visible = [
                {"provider": p["provider"], "profileId": profile["profileId"]}
                for p in report["providers"]
                if p["available"]
                for profile in p["profiles"]
            ]
            # Decide whether to consult the preparation queue from the locked
            # report, never from the potentially stale routing snapshot.
            empty = ClaimDecision(scope=scope, may_prepare=(
                report["mode"] == "worker" and report.get("preparedStarts", False)
                and bool(visible) and any(c["action"] != "check" for c in report["capabilities"])
            ))
            matching = """
                state = 'pending'
                  AND (claim_deadline IS NULL OR claim_deadline > clock_timestamp())
                  AND (task->>'action' = 'check' OR :prepared_starts)
                  AND ((target_session = :session_id) OR
                      (target_session IS NULL AND :mode = 'worker'
                       AND :visible @> jsonb_build_array(jsonb_build_object(
                            'provider', task->'provider', 'profileId', task->'profileId'))))
                  AND (target_session = :session_id
                       OR :capabilities @> jsonb_build_array(
                            jsonb_build_object('platform', task->'platform', 'action', task->'action')))
            """
            query = f"""
                SELECT workflow_id, task FROM occurrence AS pending
                WHERE {matching} AND {leases.ELIGIBLE_PROFILE.format(session=":session_id")}
                ORDER BY created_at, workflow_id LIMIT 1 FOR UPDATE SKIP LOCKED
            """
            if self.watch_expiry:
                query = deadlines.with_expiry_hint(query, matching)
            row = one(
                db.execute(
                    text(query).bindparams(
                        bindparam("visible", type_=JSONB),
                        bindparam("capabilities", type_=JSONB),
                    ),
                    {
                        "prepared_starts": report.get("preparedStarts", False),
                        "session_id": session_id,
                        "mode": report["mode"],
                        "visible": visible,
                        "capabilities": report["capabilities"],
                    },
                )
            )
            if row is None:
                return empty
            if row.get("delay") is not None:
                expiry = deadlines.LeaseExpiry(row["task"]["provider"], row["task"]["profileId"], float(row["delay"]))
                return ClaimDecision(scope=scope, may_prepare=empty.may_prepare, expiry=expiry)
            lease = leases.acquire(db, session_id, row["task"], self.lease_policy)
            if lease is None:
                return empty
            claimed = one(
                db.execute(
                    text(
                        f"""
                        WITH decision AS MATERIALIZED (SELECT clock_timestamp() AS at)
                        UPDATE occurrence SET state = 'claimed', session_id = :session_id, claimed_at = decision.at,
                            lease_grant_id = :grant_id, lease_expires_at = :expires_at,
                            result_deadline = CASE WHEN task->>'action' <> 'check' THEN
                                greatest(decision.at, (task->>'earliestPublishAt')::timestamptz)
                                + :result_seconds * interval '1 second' END
                        FROM decision
                        WHERE workflow_id = :workflow_id AND state = 'pending' AND :expires_at > decision.at
                          AND (claim_deadline IS NULL OR claim_deadline > decision.at)
                        RETURNING {RECORD}
                        """
                    ),
                    {
                        "session_id": session_id,
                        "grant_id": lease["grant_id"],
                        "expires_at": lease["expires_at"],
                        "result_seconds": self.result_seconds,
                        "workflow_id": row["workflow_id"],
                    },
                )
            )
            if claimed is None:
                db.rollback()
                return empty
            db.execute(
                text(
                    """
                    UPDATE desktop_session
                    SET report = jsonb_set(report, '{freeSlots}', to_jsonb((report->>'freeSlots')::int - 1))
                    WHERE session_id = :session_id
                    """
                ),
                {"session_id": session_id},
            )
            return ClaimDecision(task={**claimed, "renewAfterSeconds": self.lease_policy.renew_seconds})

    @staticmethod
    def _can_run(report, task, *, check_action=True, reserved=False):
        capability = {"platform": task["platform"], "action": task["action"]}
        # reserve_start already verified this workflow's window. A reconnect can
        # omit its provider while Postiz answers. An explicit negative always wins.
        rechecking = (reserved and task["provider"] in ("bitbrowser", "adspower")
                      and task["workflowId"] in report.get("recheckingStarts", ())
                      and not any(p["provider"] == task["provider"] for p in report["providers"]))
        return (
            report["mode"] == "worker"
            and report.get("preparedStarts", False)
            and (not check_action or capability in report["capabilities"])
            and (rechecking or any(
                p["available"]
                and p["provider"] == task["provider"]
                and any(profile["profileId"] == task["profileId"] for profile in p["profiles"])
                for p in report["providers"]
            ))
        )

    def reserve_start(self, body):
        with self.connect() as db:
            db.execute(
                select(1).where(DesktopSession.session_id == body.sessionId).with_for_update()
            )
            row = one(
                db.execute(
                    update(Occurrence)
                    .where(
                        Occurrence.workflow_id == body.workflowId,
                        Occurrence.session_id == body.sessionId,
                        Occurrence.state == "claimed",
                        Occurrence.start_requested_at.is_(None),
                        Occurrence.result_deadline > func.clock_timestamp(),
                        Occurrence.task["action"].astext != "check",
                    )
                    .values(start_requested_at=func.clock_timestamp())
                    .returning(Occurrence.task, Occurrence.result_deadline)
                )
            )
            if row is None:
                raise Conflict()
            report = self._locked_report(db, body.sessionId)
            if self._can_run(report, row["task"], check_action=False) and leases.holds(db, body):
                ref = {key: row["task"][key] for key in ("workflowId", "postId", "organizationId")}
                return {**ref, "resultDeadlineAt": row["result_deadline"].isoformat()}
            self._decline(db, body)

    def _decline(self, db, body):
        self._settle(
            db,
            body,
            "claimed",
            "failed",
            PublishReceipt(outcome="failed", cliInvoked=False, exitCode=None),
        )

    def deny_start(self, body):
        with self.connect() as db:
            self._settle(
                db,
                body,
                "claimed",
                "failed",
                PublishReceipt(
                    outcome="failed",
                    cliInvoked=False,
                    exitCode=None,
                    reason="authorization_declined",
                ),
            )

    def start(self, body, latest, refresh=False):
        with self.connect() as db:
            task = latest.model_dump(mode="json", exclude_unset=True)
            previous = self._get(db, body.workflowId)["task"]
            identity = (
                "workflowId",
                "postId",
                "channelId",
                "organizationId",
                "bindingId",
                "provider",
                "profileId",
                "platform",
            )
            if (
                any(task[key] != previous[key] for key in identity)
                or not self._can_run(self._locked_report(db, body.sessionId), task, reserved=True)
                or not leases.holds(db, body)
            ):
                self._decline(db, body)
                return None
            if refresh:
                updated = one(
                    db.execute(
                        update(Occurrence)
                        .where(
                            Occurrence.workflow_id == body.workflowId,
                            Occurrence.session_id == body.sessionId,
                            Occurrence.state == "claimed",
                            Occurrence.start_requested_at.is_not(None),
                            Occurrence.result_deadline > func.clock_timestamp(),
                        )
                        .values(start_requested_at=None, task=task)
                        .returning(Occurrence.task)
                    )
                )
                if updated is None:
                    raise Conflict()
                return updated["task"]
            if body.mediaFailed or body.preparedMedia != latest.media:
                self._decline(db, body)
                return None
            row = one(
                db.execute(
                    text(
                        """
                        UPDATE occurrence SET state = 'started', publish_started_at = clock_timestamp(), task = :task
                        WHERE workflow_id = :workflow_id AND session_id = :session_id
                          AND state = 'claimed' AND start_requested_at IS NOT NULL
                          AND result_deadline > clock_timestamp()
                          AND EXISTS (SELECT 1 FROM profile_lease l WHERE l.grant_id = occurrence.lease_grant_id
                                      AND l.expires_at > clock_timestamp())
                        RETURNING task
                        """
                    ).bindparams(bindparam("task", type_=JSONB)),
                    {"task": task, "workflow_id": body.workflowId, "session_id": body.sessionId},
                )
            )
            if row is None:
                raise Conflict()
            return row["task"]

    def _settle(self, db, body, expected, state, receipt):
        stored = receipt.model_dump(exclude_unset=True)
        row = one(
            db.execute(
                text(
                    """
                    UPDATE occurrence
                    SET state = :state,
                        receipt = :stored,
                        receipt_history = receipt_history || jsonb_build_array(CAST(:stored AS jsonb)),
                        overdue_at = coalesce(overdue_at, CASE WHEN state IN ('claimed', 'started')
                            AND task->>'action' <> 'check' AND result_deadline <= clock_timestamp()
                            THEN result_deadline END),
                        completed_at = clock_timestamp()
                    WHERE workflow_id = :workflow_id AND session_id = :session_id AND state = :expected
                    RETURNING lease_grant_id, lease_expires_at > clock_timestamp() AS live
                    """
                ).bindparams(bindparam("stored", type_=JSONB)),
                {
                    "state": state,
                    "stored": stored,
                    "workflow_id": body.workflowId,
                    "session_id": body.sessionId,
                    "expected": expected,
                },
            )
        )
        if row is None:
            raise Conflict()
        # Commands with a grant return capacity through complete/release, never a receipt.
        if expected == "unknown" or row["lease_grant_id"] is not None:
            return ReturnedCapacity()
        leases.return_slot(db, body.sessionId)
        return ReturnedCapacity(session=True, profile=bool(row["live"]))

    def finish(self, result):
        with self.connect() as db:
            row = one(
                db.execute(
                    select(*_OCCURRENCE_COLUMNS)
                    .where(Occurrence.workflow_id == result.workflowId)
                    .with_for_update()
                )
            )
            if row is None:
                raise Missing()
            if row["sessionId"] != result.sessionId:
                raise Conflict()
            receipt = result.receipt
            prior = row["receipt"] or {}
            if row["receipt"] is not None and prior.get("outcome") not in ("unknown", "processing"):
                return row, ReturnedCapacity()
            if row["task"]["action"] == "check":
                if not isinstance(receipt, CheckReceipt) or row["state"] != "claimed":
                    raise Conflict()
                state = "succeeded" if receipt.platformLogin == "valid" else "failed"
            else:
                if not isinstance(receipt, PublishReceipt) or not row["publishStartedAt"]:
                    raise Conflict()
                if receipt.outcome == "processing":
                    if row["state"] == "started" and not prior:
                        progress = receipt.model_dump(exclude_unset=True)
                        db.execute(
                            text(
                                """
                                UPDATE occurrence
                                SET receipt = :progress,
                                    receipt_history = receipt_history || jsonb_build_array(CAST(:progress AS jsonb))
                                WHERE workflow_id = :workflow_id
                                """
                            ).bindparams(bindparam("progress", type_=JSONB)),
                            {"progress": progress, "workflow_id": result.workflowId},
                        )
                    return self._get(db, result.workflowId), ReturnedCapacity()
                if prior.get("outcome") == "unknown" and receipt.outcome == "unknown":
                    return row, ReturnedCapacity()
                if row["state"] not in ("started", "unknown"):
                    raise Conflict()
                if (
                    receipt.outcome in ("published", "prepared")
                    and row["task"]["noPublish"] != (receipt.outcome == "prepared")
                ):
                    raise Conflict()
                state = "succeeded" if receipt.outcome == "published" else receipt.outcome
            capacity = self._settle(db, result, row["state"], state, receipt)
            return self._get(db, result.workflowId), capacity
