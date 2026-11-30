from importlib.resources import files
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import and_, bindparam, case, cast, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.types import DateTime

from . import leases, releases
from .models import CheckReceipt, PublishReceipt, PublishTask
from .schema import Base, ClientDevice, ClientSession, DesktopSession, Occurrence, build_engine


class Missing(Exception):
    pass


class Conflict(Exception):
    pass


class InvalidSessionToken(Exception):
    pass


class DeviceMismatch(Exception):
    pass


class DeviceRevoked(Exception):
    pass


MIGRATION_LOCK_ID = 893672101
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
        # next_batch() excludes new desktops behind its ready batch.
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
        conn.execute(text("ALTER TABLE desktop_installation DROP COLUMN IF EXISTS sha256"))
        conn.execute(text("DROP TABLE gateway_migration"))
        command.stamp(cfg, "0001_initial_schema")
        return
    overlap = sorted(existing & set(Base.metadata.tables.keys()))
    if overlap:
        raise RuntimeError(
            "Existing gateway tables found without alembic_version or gateway_migration: "
            + ", ".join(overlap)
        )


def migrate(dsn: str) -> None:
    engine = build_engine(dsn, null_pool=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": MIGRATION_LOCK_ID})
            cfg = Config()
            cfg.set_main_option("script_location", str(files("sau_gateway").joinpath("alembic")))
            cfg.attributes["connection"] = conn
            _adopt_legacy_sql_schema(conn, cfg)
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()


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
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.engine = build_engine(dsn)
        self.lease_policy = leases.LeasePolicy.from_env()
        self.claim_seconds = int(os.environ.get("GATEWAY_CLAIM_TIMEOUT_SECONDS", 1800))
        self.result_seconds = int(os.environ.get("GATEWAY_RESULT_TIMEOUT_SECONDS", 1800))
        if min(self.claim_seconds, self.result_seconds) <= 0:
            raise ValueError("Occurrence timeouts must be positive")

    def connect(self):
        return self.engine.begin()

    def close(self):
        self.engine.dispose()

    def ready(self):
        with self.connect() as db:
            db.execute(select(DesktopSession.client_id).limit(0))
            db.execute(select(ClientDevice.active).limit(0))
            db.execute(select(ClientSession.token).limit(0))

    def create_auth_session(self, device_id, token=None, version=None):
        with self.connect() as db:
            db.execute(
                pg_insert(ClientDevice)
                .values(device_id=device_id, active=True)
                .on_conflict_do_nothing(index_elements=[ClientDevice.device_id])
            )
            device = one(
                db.execute(
                    select(ClientDevice.active)
                    .where(ClientDevice.device_id == device_id)
                    .with_for_update()
                )
            )
            if device is None or not device["active"]:
                raise DeviceRevoked()
            if token is not None:
                existing = one(
                    db.execute(
                        select(
                            ClientSession.token,
                            ClientSession.device_id,
                            ClientSession.active,
                        ).where(ClientSession.token == token)
                    )
                )
                if existing is not None:
                    if not existing["active"]:
                        raise InvalidSessionToken()
                    if existing["device_id"] != device_id:
                        raise DeviceMismatch()
                    values = {"updated_at": func.clock_timestamp()}
                    if version is not None:
                        values["version"] = version
                    db.execute(
                        update(ClientSession)
                        .where(ClientSession.token == token)
                        .values(**values)
                    )
                    return {"token": existing["token"], "deviceId": existing["device_id"]}
            revoked_session = db.execute(
                select(1)
                .where(
                    ClientSession.device_id == device_id,
                    ClientSession.active.is_(False),
                )
                .limit(1)
            ).first()
            if revoked_session is not None:
                raise DeviceRevoked()
            new_token = uuid4()
            db.execute(
                pg_insert(ClientSession).values(
                    token=new_token,
                    device_id=device_id,
                    version=version,
                    active=True,
                )
            )
            return {"token": new_token, "deviceId": device_id}

    def auth_session(self, token):
        with self.connect() as db:
            row = one(
                db.execute(
                    select(
                        ClientSession.token,
                        ClientSession.device_id,
                    )
                    .join(ClientDevice, ClientDevice.device_id == ClientSession.device_id)
                    .where(
                        ClientSession.token == token,
                        ClientSession.active.is_(True),
                        ClientDevice.active.is_(True),
                    )
                )
            )
            if row is None:
                return None
            return {"token": row["token"], "deviceId": row["device_id"]}

    def require_owner(self, session_id, client_id):
        # The owner is immutable for the lifetime of the session.
        with self.connect() as db:
            found = db.execute(
                select(1).where(
                    DesktopSession.session_id == session_id,
                    DesktopSession.client_id == client_id,
                )
            ).first()
            if not found:
                raise Missing()

    def report(self, session, client_id):
        with self.connect() as db:
            if session.installation:
                releases.current_lock(db)
            payload = session.model_dump(mode="json")
            if not session.installation:
                payload.pop("installation")
            stmt = pg_insert(DesktopSession).values(
                session_id=session.sessionId,
                client_id=client_id,
                report=payload,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[DesktopSession.session_id],
                set_={
                    "report": stmt.excluded.report,
                    "last_contact_at": func.clock_timestamp(),
                },
                where=and_(
                    DesktopSession.client_id == stmt.excluded.client_id,
                    DesktopSession.report["mode"].astext == stmt.excluded.report["mode"].astext,
                    DesktopSession.report["installation"].is_not_distinct_from(
                        stmt.excluded.report["installation"]
                    ),
                ),
            ).returning(
                DesktopSession.session_id.label("sessionId"),
                DesktopSession.last_contact_at.label("lastContactAt"),
            )
            result = one(db.execute(stmt))
            if not result:
                raise Conflict()
            if (install := session.installation) and session.mode == "worker":
                releases.observe(
                    db,
                    install.machineId,
                    install.target,
                    install.revision,
                    session.sessionId,
                )
            return result

    def session(self, session_id):
        with self.connect() as db:
            row = one(
                db.execute(
                    select(
                        DesktopSession.report,
                        DesktopSession.last_contact_at.label("lastContactAt"),
                    ).where(DesktopSession.session_id == session_id)
                )
            )
            if row is None:
                raise Missing()
            return {**row["report"], "lastContactAt": row["lastContactAt"]}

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
            db.execute(
                pg_insert(Occurrence)
                .values(
                    workflow_id=task.workflowId,
                    task=payload,
                    target_session=target_session,
                    claim_deadline=claim_deadline,
                )
                .on_conflict_do_nothing(index_elements=[Occurrence.workflow_id])
            )
            return self._get(db, task.workflowId)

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

    def claim(self, session_id):
        with self.connect() as db:
            row = one(
                db.execute(
                    update(DesktopSession)
                    .where(DesktopSession.session_id == session_id)
                    .values(last_contact_at=func.clock_timestamp())
                    .returning(DesktopSession.report)
                )
            )
            if row is None:
                raise Missing()
            report = row["report"]
            if not report["freeSlots"] or releases.blocked_claim(db, report):
                return None
            # The session row serializes concurrent polls even if a stale report advertises free slots.
            if leases.occupied_slots(db, session_id) >= report["capacity"]:
                return None
            visible = [
                {"provider": p["provider"], "profileId": profile["profileId"]}
                for p in report["providers"]
                if p["available"]
                for profile in p["profiles"]
            ]
            row = one(
                db.execute(
                    text(
                        f"""
                        SELECT workflow_id, task FROM occurrence AS pending
                        WHERE state = 'pending'
                          AND (claim_deadline IS NULL OR claim_deadline > clock_timestamp())
                          AND task->>'release' = :release
                          AND (task->>'contractVersion')::integer = :contract_version
                          AND (task->>'action' = 'check' OR (:prepared_starts AND task->>'release' = :cli_release))
                          AND ((target_session = :session_id) OR
                              (target_session IS NULL AND :mode = 'worker'
                               AND :visible @> jsonb_build_array(jsonb_build_object(
                                    'provider', task->'provider', 'profileId', task->'profileId'))))
                          AND (target_session = :session_id
                               OR :capabilities @> jsonb_build_array(
                                    jsonb_build_object('platform', task->'platform', 'action', task->'action')))
                          AND {leases.ELIGIBLE_PROFILE}
                        ORDER BY created_at, workflow_id LIMIT 1 FOR UPDATE SKIP LOCKED
                        """
                    ).bindparams(
                        bindparam("visible", type_=JSONB),
                        bindparam("capabilities", type_=JSONB),
                    ),
                    {
                        "release": report["release"],
                        "contract_version": report["contractVersion"],
                        "prepared_starts": report.get("preparedStarts", False),
                        "cli_release": report.get("cliRelease"),
                        "session_id": session_id,
                        "mode": report["mode"],
                        "visible": visible,
                        "capabilities": report["capabilities"],
                    },
                )
            )
            if row is None:
                return None
            lease = leases.acquire(db, session_id, row["task"], self.lease_policy)
            if lease is None:
                return None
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
                return None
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
            return {**claimed, "renewAfterSeconds": self.lease_policy.renew_seconds}

    def _can_run(self, db, session_id, task, *, check_action=True):
        report = db.execute(
            select(DesktopSession.report)
            .where(DesktopSession.session_id == session_id)
            .with_for_update()
        ).scalar_one()
        capability = {"platform": task["platform"], "action": task["action"]}
        return (
            report["mode"] == "worker"
            and report["contractVersion"] == task["contractVersion"]
            and report["release"] == report["cliRelease"] == task["release"]
            and report.get("preparedStarts", False)
            and (not check_action or capability in report["capabilities"])
            and any(
                p["available"]
                and p["provider"] == task["provider"]
                and any(profile["profileId"] == task["profileId"] for profile in p["profiles"])
                for p in report["providers"]
            )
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
            if self._can_run(db, body.sessionId, row["task"], check_action=False) and leases.holds(db, body):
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
                "release",
                "contractVersion",
            )
            if (
                any(task[key] != previous[key] for key in identity)
                or not self._can_run(db, body.sessionId, task)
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
                    RETURNING workflow_id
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
        if expected == "unknown":
            return
        db.execute(
            text(
                """
                UPDATE desktop_session
                SET last_contact_at = clock_timestamp(),
                    report = jsonb_set(
                        report,
                        '{freeSlots}',
                        to_jsonb(least((report->>'capacity')::int, (report->>'freeSlots')::int + 1))
                    )
                WHERE session_id = :session_id
                  AND EXISTS (SELECT 1 FROM occurrence WHERE workflow_id = :workflow_id AND lease_grant_id IS NULL)
                """
            ),
            {"session_id": body.sessionId, "workflow_id": body.workflowId},
        )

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
                return row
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
                    return self._get(db, result.workflowId)
                if prior.get("outcome") == "unknown" and receipt.outcome == "unknown":
                    return row
                if row["state"] not in ("started", "unknown"):
                    raise Conflict()
                if (
                    receipt.outcome in ("published", "prepared")
                    and row["task"]["noPublish"] != (receipt.outcome == "prepared")
                ):
                    raise Conflict()
                state = "succeeded" if receipt.outcome == "published" else receipt.outcome
            self._settle(db, result, row["state"], state, receipt)
            return self._get(db, result.workflowId)
