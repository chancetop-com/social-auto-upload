"""Git-revision-pinned desktop releases and serialized, durable rollout decisions."""
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from pydantic import ConfigDict, Field
from sqlalchemy import bindparam, case, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert

from . import leases
from .presence import online_status
from .presence_index import Index
from .models import DesktopTarget as Target, Identifier, ReleaseSha as Sha, WireModel
from .schema import (
    DesktopInstallation,
    DesktopRelease,
    DesktopReleaseBatch,
    DesktopReleaseSchedule,
    DesktopSession,
    desktop_release_late_report,
)

RELEASE_LOCK = 138904038


class NewRelease(WireModel):
    model_config = ConfigDict(extra="ignore")  # tolerate release CLIs that still send retired fields
    revision: Sha
    version: Identifier


def current_lock(db):
    db.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": RELEASE_LOCK})


ACTIVE = ("assigned", "draining", "staging", "switched")


class Discovery(WireModel):
    machineId: UUID
    target: Target
    revision: Sha | None = None
    sessionId: UUID | None = None
    batchId: UUID | None = None


class Progress(WireModel):
    releaseId: UUID
    machineId: UUID
    batchId: UUID
    phase: Literal["draining", "staging", "switched", "ready", "defect"]
    reason: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    sessionId: UUID | None = None
    checkWorkflowId: Identifier | None = None


def disconnect_seconds():
    return max(1, int(os.environ.get("GATEWAY_RELEASE_DISCONNECT_SECONDS", 300)))


def online_seconds():
    return max(1, int(os.environ.get("GATEWAY_RELEASE_ONLINE_SECONDS", 90)))


def _one(result) -> dict | None:
    row = result.mappings().first()
    return dict(row) if row is not None else None


def expire(db, batch_id):
    changed = db.execute(
        update(DesktopReleaseBatch)
        .where(
            DesktopReleaseBatch.batch_id == batch_id,
            DesktopReleaseBatch.phase.in_(ACTIVE),
            DesktopReleaseBatch.deadline <= func.clock_timestamp(),
        )
        .values(phase="expired")
    ).rowcount
    return changed


def lock_installation(db, machine_id):
    return _one(db.execute(
        select(*DesktopInstallation.__table__.columns, func.clock_timestamp().label("now"))
        .where(DesktopInstallation.machine_id == machine_id)
        .with_for_update()
    ))


def observe(db, machine_id, target, revision, session_id=None, *, previous, online=None, reported_at=None):
    """Record an authenticated installation, without renewing any grant."""
    # In Redis mode the installation only changes on a binding/version
    # transition or a return from offline. Track that publication separately
    # from the old database-only contact clock.
    pending = (not previous or previous["binding_revoked"]
               or previous["target"] != target or previous["revision"] != revision
               or (session_id and previous["worker_session"] != session_id)
               or (not online if online is not None else
                   (previous["now"] - previous["last_seen"]).total_seconds() >= online_seconds()))
    if not pending and online is not None:
        return False
    stmt = pg_insert(DesktopInstallation).values(
        presence_due_at=(reported_at or func.clock_timestamp()) if online is not None else None,
        machine_id=machine_id,
        target=target,
        revision=revision,
        worker_session=session_id,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[DesktopInstallation.machine_id],
        set_={
            **({"last_seen": func.clock_timestamp()} if online is None else
               {"presence_due_at": stmt.excluded.presence_due_at}),
            "binding_revoked": False,
            "target": stmt.excluded.target,
            "revision": stmt.excluded.revision,
            "worker_session": func.coalesce(
                stmt.excluded.worker_session, DesktopInstallation.worker_session
            ),
        },
    )
    db.execute(stmt)
    if pending:
        request_schedule(db)
        return True
    return False


def release_pin(row, target):
    return {
        "releaseId": row["release_id"],
        "revision": row["revision"],
        "version": row["version"],
        "target": target,
    }


def approved_release(db, target):
    # Approve each target only after it passed on its own platform.
    return _one(
        db.execute(
            select(*DesktopRelease.__table__.columns)
            .join(
                DesktopReleaseBatch,
                DesktopRelease.release_id == DesktopReleaseBatch.release_id,
            )
            .where(
                DesktopReleaseBatch.target == target,
                DesktopReleaseBatch.phase == "ready",
                DesktopRelease.pause_reason.is_(None),
            )
            .order_by(DesktopRelease.created_at.desc())
            .limit(1)
        )
    )


def published(db, presence):
    return presence is None or (presence.trusted and Index.published(db, presence, online_seconds()))


def candidate_for(db, presence):
    if presence is None:  # Local mode
        join = ""
        seen = "m.last_seen"
        # A first install has no Worker yet. Once paired,
        # supervisor contact and a Worker report must both be current.
        eligible = """CASE WHEN m.worker_session IS NULL THEN m.last_seen
                           WHEN s.reported_at IS NOT NULL THEN least(m.last_seen, s.reported_at) END"""
        args = {}
    else:
        join = '''
            JOIN unnest(CAST(:machines AS uuid[]), CAST(:contact AS timestamptz[]))
                AS device(machine_id, contact) ON device.machine_id = m.machine_id
            LEFT JOIN unnest(CAST(:sessions AS uuid[]), CAST(:seen AS timestamptz[]))
                AS worker(session_id, seen) ON worker.session_id = m.worker_session
        '''
        seen = "device.contact"
        eligible = '''CASE WHEN m.worker_session IS NULL THEN device.contact
                            WHEN worker.seen IS NOT NULL THEN least(device.contact, worker.seen) END'''
        args = {"machines": list(presence.installations), "contact": list(presence.installations.values()),
                "sessions": list(presence.confirmed), "seen": list(presence.confirmed.values())}

    # Rank in the database, returning just one row to the dispatcher. Approved
    # pins apply per platform only when the current rollout is unavailable.
    return _one(db.execute(text(f"""
        WITH approved AS (
            SELECT DISTINCT ON (b.target) b.target, r.release_id
            FROM desktop_release_batch b JOIN desktop_release r USING (release_id)
            WHERE b.phase = 'ready' AND r.pause_reason IS NULL
            ORDER BY b.target, r.created_at DESC
        )
        SELECT m.*, {eligible} AS eligible_at, pin.release_id, s.reported_at, s.report->>'freeSlots' AS slots,
               commands.occupied
        FROM desktop_installation m
        {join}
        LEFT JOIN desktop_session s ON s.session_id = m.worker_session
        CROSS JOIN LATERAL ({leases.OCCUPIED_SLOTS.format(session="s.session_id")}) commands(occupied)
        LEFT JOIN desktop_release installed ON installed.revision = m.revision
        LEFT JOIN desktop_release rollout ON NOT rollout.superseded AND rollout.pause_reason IS NULL
        LEFT JOIN approved ON approved.target = m.target
        JOIN desktop_release pin ON pin.release_id = coalesce(rollout.release_id, approved.release_id)
        LEFT JOIN LATERAL (
            SELECT b.phase FROM desktop_release_batch b
            WHERE b.release_id = pin.release_id AND b.machine_id = m.machine_id
            ORDER BY b.created_at DESC LIMIT 1
        ) last_try ON true
        WHERE NOT m.binding_revoked
          AND {eligible} > clock_timestamp() - make_interval(secs => :online_seconds)
          AND (m.revision IS NOT NULL OR approved.release_id IS NULL)
          AND (installed.release_id IS NULL OR installed.created_at < pin.created_at
               OR (rollout.release_id = installed.release_id AND last_try.phase IS DISTINCT FROM 'ready'))
        ORDER BY last_try.phase IS NOT NULL,
                 (coalesce((s.report->>'freeSlots')::int < (s.report->>'capacity')::int, false)
                  OR commands.occupied > 0),
                 {seen} DESC, m.machine_id LIMIT 1
    """), {**args, "online_seconds": online_seconds()}))


def still_eligible(db, candidate):
    # Global lock -> installation -> Worker (the claim fence) -> schedule.
    # Never lock the schedule before an installation: reports update it last.
    machine = lock_installation(db, candidate["machine_id"])
    if (not machine or machine["binding_revoked"]
            or any(machine[k] != candidate[k] for k in ("worker_session", "target", "revision"))):
        return False
    if sid := machine["worker_session"]:
        worker = _one(db.execute(select(
            DesktopSession.reported_at,
            DesktopSession.report["freeSlots"].astext.label("slots"),
        ).where(
            DesktopSession.session_id == sid, DesktopSession.client_id == machine["machine_id"],
            DesktopSession.report["mode"].astext == "worker",
        ).with_for_update()))
        if not worker or any(worker[k] != candidate[k] for k in ("reported_at", "slots")):
            return False
        if leases.occupied_slots(db, sid) != candidate["occupied"]:
            return False
    return db.scalar(select(1).where(
        DesktopRelease.release_id == candidate["release_id"],
        DesktopRelease.pause_reason.is_(None),
        ~select(1).where(DesktopReleaseBatch.phase.in_(ACTIVE)).exists(),
        func.clock_timestamp() < candidate["eligible_at"] + func.make_interval(
            0, 0, 0, 0, 0, 0, online_seconds()
        ),
    )) is not None


def assign(db, candidate):
    expired_subq = (
        select(
            case(
                (DesktopReleaseBatch.phase == "expired", DesktopReleaseBatch.batch_id),
                else_=None,
            )
        )
        .where(DesktopReleaseBatch.release_id == candidate["release_id"])
        .order_by(DesktopReleaseBatch.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    return _one(
        db.execute(
            pg_insert(DesktopReleaseBatch)
            .values(
                batch_id=uuid4(),
                release_id=candidate["release_id"],
                machine_id=candidate["machine_id"],
                target=candidate["target"],
                prior_session=candidate["worker_session"],
                phase="assigned",
                deadline=func.clock_timestamp() + func.make_interval(0, 0, 0, 0, 0, 0, disconnect_seconds()),
                replacement_for=expired_subq,
            )
            .returning(*DesktopReleaseBatch.__table__.columns)
        )
    )


# Apply the same pairing requirements during trial and after process restarts.
READY_PAIR = """
    worker.report->>'mode' = 'worker'
    AND worker.report->>'release' = :version AND worker.report->>'cliRelease' = :version
    AND worker.report @> jsonb_build_object('preparedStarts', true)
    AND cap->>'action' = 'check'
    AND worker.report->'capabilities' @> jsonb_build_array(
        jsonb_build_object('platform', cap->'platform', 'action', 'upload-video'),
        jsonb_build_object('platform', cap->'platform', 'action', 'upload-note'))
"""


def evidence(db, batch, release, body, contact):
    expected = {
        "machineId": str(batch["machine_id"]),
        "target": batch["target"],
        "batchId": str(batch["batch_id"]),
        "revision": release["revision"],
    }
    # Every confirmation needs the new paired worker. Only an explicit false
    # from that session can waive the batch-bound browser receipt.
    return db.execute(
        text(
            f"""
            SELECT worker.session_id FROM desktop_session worker
            CROSS JOIN LATERAL jsonb_array_elements(worker.report->'capabilities') cap
            WHERE worker.session_id = :worker_session_id
              AND worker.session_id IS DISTINCT FROM :prior_session
              AND worker.first_seen_at >= :batch_created_at
              AND coalesce(CAST(:contact AS timestamptz), worker.reported_at) >
                  clock_timestamp() - make_interval(secs => :online_seconds)
              AND worker.client_id = :machine_id AND worker.report->'installation' = :expected
              AND {READY_PAIR}
              AND EXISTS (SELECT 1 FROM desktop_installation m
                          WHERE m.machine_id = :machine_id AND m.worker_session = worker.session_id)
              AND ((:skip_requested AND worker.report @> jsonb_build_object('releaseCheckConfigured', false))
                   OR EXISTS (
                       SELECT 1 FROM occurrence o
                       JOIN desktop_session probe ON probe.session_id = o.target_session AND probe.session_id = o.session_id
                       WHERE o.workflow_id = :check_workflow_id AND o.task->'platform' = cap->'platform'
                         AND o.task->>'action' = 'check' AND o.state = 'succeeded'
                         AND o.created_at >= :switched_at AND probe.first_seen_at >= :switched_at
                         AND probe.client_id = worker.client_id AND probe.session_id <> worker.session_id
                         AND probe.report->>'mode' = 'self-check' AND probe.report->'installation' = :expected
                         AND probe.report->>'release' = :version AND probe.report->>'cliRelease' = :version
                         AND worker.report->'providers' @> jsonb_build_array(jsonb_build_object(
                             'provider', o.task->'provider', 'available', true, 'profiles', jsonb_build_array(
                             jsonb_build_object('profileId', o.task->'profileId'))))
                         AND o.receipt @> jsonb_build_object('platformLogin', 'valid', 'cliInvoked', true,
                             'profileVisible', true, 'cloudConnected', true, 'exitCode', 0)
                   ))
            LIMIT 1
            """
        ).bindparams(bindparam("expected", type_=JSONB)),
        {
            "skip_requested": body.checkWorkflowId is None,
            "check_workflow_id": body.checkWorkflowId,
            "worker_session_id": body.sessionId,
            "contact": contact,
            "prior_session": batch["prior_session"],
            "batch_created_at": batch["created_at"],
            "switched_at": batch["switched_at"],
            "online_seconds": online_seconds(),
            "machine_id": body.machineId,
            "expected": expected,
            "version": release["version"],
        },
    ).first()


# Used by both the shared deadline scan and the locked claim. Only the latter
# authorizes work. Interpolate fixed column names or placeholders, never values.
CLAIM_STATUS = """
    SELECT active.batch_id IS NOT NULL OR installed.pause_reason IS NOT NULL OR (
               {batch} IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM desktop_release_batch verified
                   WHERE verified.batch_id = {batch} AND verified.machine_id = m.machine_id
                     AND verified.release_id = installed.release_id AND verified.phase = 'ready'
               )
           ) AS blocked,
           CASE WHEN active.deadline > clock_timestamp() THEN active.batch_id END AS batch_id
    FROM desktop_installation m
    LEFT JOIN desktop_release installed ON installed.revision = {revision}
    LEFT JOIN desktop_release_batch active
      ON active.machine_id = m.machine_id AND active.phase = ANY(:active)
    WHERE m.machine_id = {machine} AND m.worker_session = {session} AND NOT m.binding_revoked
"""


@dataclass(frozen=True)
class ClaimStatus:
    blocked: bool = False
    batch_id: UUID | None = None


def claim_status(db, session) -> ClaimStatus | None:
    """No row means this installed Worker was replaced or revoked during the poll."""
    installation = session.get("installation")
    if not installation or session["mode"] == "self-check":
        return ClaimStatus()
    row = db.execute(text(CLAIM_STATUS.format(
        machine=":machine", session=":session", revision=":revision", batch="CAST(:batch AS uuid)",
    )), {
        "machine": installation["machineId"], "session": session["sessionId"],
        "revision": installation["revision"], "batch": installation.get("batchId"), "active": list(ACTIVE),
    }).mappings().one_or_none()
    return ClaimStatus(**row) if row else None


def details(store, release_id):
    snapshot = store.presence.snapshot() if store.presence.redis is not None else None
    with store.connect() as db:
        return release_details(db, release_id, snapshot)


def release_details(db, release_id, snapshot):
    release = _one(
        db.execute(
            select(
                DesktopRelease.release_id.label("releaseId"),
                DesktopRelease.revision,
                DesktopRelease.version,
                DesktopRelease.pause_reason.label("pauseReason"),
                DesktopRelease.superseded,
            ).where(DesktopRelease.release_id == release_id)
        )
    )
    if not release:
        raise HTTPException(404, "Unknown desktop release")
    release["batches"] = [
        dict(row)
        for row in db.execute(
            select(
                DesktopReleaseBatch.batch_id.label("batchId"),
                DesktopReleaseBatch.machine_id.label("machineId"),
                DesktopReleaseBatch.target,
                DesktopReleaseBatch.phase,
                DesktopReleaseBatch.deadline.label("validationDeadline"),
                DesktopReleaseBatch.replacement_for.label("replacementFor"),
                DesktopReleaseBatch.late_phase.label("latePhase"),
                DesktopReleaseBatch.late_at.label("lateAt"),
                DesktopReleaseBatch.late_reason.label("lateReason"),
                DesktopReleaseBatch.check_workflow.label("checkWorkflowId"),
                ((DesktopReleaseBatch.phase == "ready") & DesktopReleaseBatch.check_workflow.is_(None)).label("checkSkipped"),
            )
            .where(DesktopReleaseBatch.release_id == release_id)
            .order_by(DesktopReleaseBatch.created_at)
        ).mappings()
    ]
    release["nodes"] = [
        dict(row)
        for row in db.execute(
            text(
                f"""
                SELECT m.machine_id AS "machineId", m.target, m.revision, m.binding_revoked,
                    m.last_seen AS "lastContactAt", m.worker_session AS "workerSessionId",
                    worker.last_contact_at AS "workerLastContactAt",
                    coalesce(worker.last_contact_at > clock_timestamp() -
                             make_interval(secs => :online_seconds), false) AS "workerOnline",
                    coalesce(worker.reported_at > clock_timestamp() -
                             make_interval(secs => :online_seconds), false) AS "workerConfirmed",
                    m.last_seen > clock_timestamp() - make_interval(secs => :online_seconds) AS online,
                    worker.report->'capabilities' AS capabilities, worker.report->>'release' AS version,
                    worker.report->>'cliRelease' AS "cliRelease",
                    coalesce(m.revision = :revision AND b.phase = 'ready'
                        AND worker.client_id = m.machine_id
                        AND worker.report->'installation'->>'revision' = :revision
                        AND worker.report->'installation'->>'target' = m.target
                        AND EXISTS (
                            SELECT FROM jsonb_array_elements(worker.report->'capabilities') cap
                            WHERE {READY_PAIR}
                        ), false) AS ready
                FROM desktop_installation m
                LEFT JOIN desktop_session worker ON worker.session_id = m.worker_session
                LEFT JOIN LATERAL (
                    SELECT phase FROM desktop_release_batch
                    WHERE release_id = :release_id AND machine_id = m.machine_id
                    ORDER BY created_at DESC LIMIT 1
                ) b ON true
                ORDER BY m.machine_id
                """
            ),
            {
                "online_seconds": online_seconds(),
                "revision": release["revision"],
                "version": release["version"],
                "release_id": release_id,
            },
        ).mappings()
    ]
    trusted = published(db, snapshot)
    release["presenceStatus"] = "ready" if trusted else ("rebuilding" if snapshot.epoch else "unknown")
    if snapshot is not None:
        for node in release["nodes"]:
            installation = snapshot.installations.get(node["machineId"])
            worker = snapshot.sessions.get(node["workerSessionId"])
            node.update(lastContactAt=installation or node["lastContactAt"],
                        online=online_status(installation, trusted),
                        workerLastContactAt=worker or node["workerLastContactAt"],
                        workerOnline=online_status(worker, trusted),
                        workerConfirmed=online_status(snapshot.confirmed.get(node["workerSessionId"]), trusted))
    for node in release["nodes"]:
        if node.pop("binding_revoked"):
            node.update(online=False, workerOnline=False, workerConfirmed=False)
    online = [node for node in release["nodes"] if node["online"]]
    release["onlineReady"] = bool(
        trusted and online and not release["pauseReason"]
        and all(n["ready"] and n["workerOnline"] and n["workerConfirmed"] for n in online)
    )
    return release


def request_schedule(db):
    db.execute(update(DesktopReleaseSchedule).values(
        sequence=DesktopReleaseSchedule.sequence + 1, pending=True,
    ))


@dataclass(frozen=True)
class Summary:
    sequence: int
    pending: bool
    release_id: UUID | None
    batch_id: UUID | None
    machine_id: UUID | None
    session_id: UUID | None
    deadline: datetime | None
    now: datetime
    has_releases: bool


class Rollout:
    def __init__(self, store):
        self.store = store
        self.notify = None
        self._guard = threading.Lock()
        self._timer = None
        self._closed = False
        self._backoff = 1
        self._watched = -1

    def close(self):
        with self._guard:
            self._closed = True
            if self._timer:
                self._timer.cancel()

    def _arm(self, seconds):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if seconds is not None:
            self._timer = threading.Timer(max(seconds, .01), self.recover)
            self._timer.daemon = True
            self._timer.start()

    def _retry(self):
        self._arm(self._backoff)
        self._backoff = min(30, self._backoff * 2)

    def summary(self):
        with self.store.connect() as db:
            row = db.execute(text("""
                SELECT EXISTS (SELECT 1 FROM desktop_session WHERE invalidation_pending) AS invalidations,
                       q.sequence, q.pending, q.presence_epoch, coalesce(b.release_id, r.release_id) AS release_id,
                       b.batch_id, b.machine_id, m.worker_session AS session_id, b.deadline,
                       clock_timestamp() AS now,
                       CASE WHEN q.pending THEN EXISTS (
                           SELECT 1 FROM desktop_release WHERE pause_reason IS NULL
                       ) ELSE false END AS has_releases
                FROM desktop_release_schedule q
                LEFT JOIN desktop_release r ON NOT r.superseded AND r.pause_reason IS NULL
                LEFT JOIN desktop_release_batch b ON b.phase IN ('assigned','draining','staging','switched')
                LEFT JOIN desktop_installation m ON m.machine_id = b.machine_id
            """)).mappings().one()
            fields = dict(row)
            epoch = fields.pop("presence_epoch")
            invalidations = fields.pop("invalidations")
        if self.store.presence.redis is not None:
            self.store.presence.index.observe(epoch)
            if invalidations:
                self.store.flush_invalidations()
        return Summary(**fields)

    def watch(self, state):
        """Arm a remote assignment from a refreshed summary without rebroadcasting it."""
        with self._guard:
            if not self._closed and state.sequence > self._watched and not state.pending:
                self._watch(state)

    def watch_commit(self, sequence):
        """A peer can exit after publishing to a fleet without Workers."""
        with self._guard:
            if self._closed or sequence <= self._watched:
                return
            try:
                state = self.summary()
            except Exception:
                logging.exception("Remote release unavailable, retrying recovery")
                self._retry()
                return
            if state.pending:
                self._arm(0)
            else:
                self._watch(state)

    def _watch(self, state):
        self._watched = state.sequence
        self._arm((state.deadline - state.now).total_seconds() if state.batch_id else None)

    def recover(self):
        """Consume committed work, then set one timer based on the database clock."""
        with self._guard:
            if self._closed:
                return
            try:
                state = self.summary()
                for _ in range(3):
                    if state.batch_id and state.deadline <= state.now:
                        with self.store.connect() as db:
                            current_lock(db)
                            if expire(db, state.batch_id):
                                request_schedule(db)
                    elif state.pending:
                        if self._dispatch(state) is False:
                            break
                    else:
                        break
                    state = self.summary()
                if state.pending or (state.batch_id and state.deadline <= state.now):
                    self._retry()
                    return
                self._backoff = 1
                self._watch(state)
            except Exception:
                logging.exception("Release recovery failed, retrying committed work")
                self._retry()
                return
        if self.notify:
            try:
                self.notify(state)
            except Exception:
                logging.exception("Release notification failed after commit")

    def _dispatch(self, state):
        index = self.store.presence
        if state.batch_id or (not state.has_releases and (index.redis is None or not index.index.recovering)):
            with self.store.connect() as db:
                db.execute(update(DesktopReleaseSchedule).where(
                    DesktopReleaseSchedule.sequence == state.sequence, DesktopReleaseSchedule.pending,
                ).values(pending=False))
            return
        presence = self.store.presence.snapshot() if self.store.presence.redis is not None else None
        if presence is not None and not presence.trusted:
            return False
        with self.store.connect() as db:
            if not published(db, presence):
                return False
            candidate = candidate_for(db, presence)
        with self.store.connect() as db:
            current_lock(db)
            if candidate and not still_eligible(db, candidate):
                return
            if not db.execute(update(DesktopReleaseSchedule).where(
                DesktopReleaseSchedule.sequence == state.sequence, DesktopReleaseSchedule.pending,
                DesktopReleaseSchedule.presence_epoch == presence.epoch if presence is not None else True,
            ).values(pending=False, sequence=state.sequence + 1)).rowcount:
                return
            if candidate:
                assign(db, candidate)


def register(desktop, internal, store):
    # Capture the Pod identity once. A new connection can land on a
    # different listener after preflight, so every scoped request checks it.
    namespace = os.environ.get("GATEWAY_RELEASE_NAMESPACE")

    @internal.get("/internal/release-target")
    def release_target():
        if namespace not in ("dev", "uat"):
            raise HTTPException(503, "Gateway release namespace is unavailable")
        return {"namespace": namespace}

    def check_target(expected):
        if release_target()["namespace"] != expected:
            raise HTTPException(409, "Unexpected gateway release namespace")

    @internal.post("/internal/namespaces/{expected}/releases")
    def register_target(expected: str, release: NewRelease):
        check_target(expected)
        return {**create(release), "namespace": namespace}

    @internal.get("/internal/namespaces/{expected}/releases/{release_id}")
    def target_status(expected: str, release_id: UUID):
        check_target(expected)
        return {**details(store, release_id), "namespace": namespace}

    @internal.post("/internal/releases")
    def register_standalone(release: NewRelease):
        if namespace is not None:
            raise HTTPException(409, "Select the gateway release namespace")
        return create(release)

    def create(release: NewRelease):
        with store.connect() as db:
            current_lock(db)
            installed = _one(
                db.execute(
                    select(
                        DesktopRelease.release_id,
                        DesktopRelease.version,
                    ).where(
                        DesktopRelease.revision == release.revision,
                    )
                )
            )
            if installed:
                if installed["version"] != release.version:
                    raise HTTPException(409, "Revision already pinned to another manifest")
                release_id = installed["release_id"]
            else:
                db.execute(
                    update(DesktopReleaseBatch)
                    .where(DesktopReleaseBatch.phase.in_(ACTIVE))
                    .values(phase="superseded")
                )
                db.execute(
                    update(DesktopRelease)
                    .where(~DesktopRelease.superseded)
                    .values(superseded=True)
                )
                release_id = uuid4()
                db.execute(
                    pg_insert(DesktopRelease).values(
                        release_id=release_id,
                        revision=release.revision,
                        version=release.version,
                    )
                )
                request_schedule(db)
        if not installed:
            store.rollout.recover()
        return details(store, release_id)

    @internal.get("/internal/releases/{release_id}")
    def status(release_id: UUID):
        return details(store, release_id)

    @desktop.post("/session/release/discover")
    def discover(body: Discovery, request: Request):
        if body.machineId != request.state.client_id:
            raise HTTPException(403, "Installation belongs to another client")
        online = (store.presence.installation(body.machineId) is not None
                  if store.presence.redis is not None else None)
        with store.connect() as db:
            previous = lock_installation(db, body.machineId)
            # Discovery can never transfer a Worker binding. Only accepted reports
            # can install a new session, including during a switch.
            # A revoked binding has no session, just like a first install.
            # Only a new Worker's full report can clear that revocation.
            if previous and (previous["binding_revoked"] or previous["target"] != body.target):
                return {"assignment": None, "approved": None}
            if (body.sessionId and previous
                    and (body.sessionId != previous["worker_session"] or body.revision != previous["revision"])):
                return {"assignment": None, "approved": None}
            if body.batchId:
                db.execute(update(DesktopReleaseBatch).where(
                    DesktopReleaseBatch.batch_id == body.batchId,
                    DesktopReleaseBatch.machine_id == body.machineId,
                    DesktopReleaseBatch.target == body.target,
                    DesktopReleaseBatch.phase.in_(ACTIVE),
                    DesktopReleaseBatch.deadline > func.clock_timestamp(),
                ).values(deadline=func.clock_timestamp() + func.make_interval(
                    0, 0, 0, 0, 0, 0, disconnect_seconds()
                )))
            # Take the schedule row last, after any batch update.
            pending = observe(db, body.machineId, body.target, body.revision, previous=previous, online=online)
        store.presence.touch_installation(body.machineId)
        if pending:
            store.rollout.recover()
        with store.connect() as db:
            approved = approved_release(db, body.target)
            response = {
                "assignment": None,
                "approved": release_pin(approved, body.target) if approved else None,
            }
            assignment = _one(db.execute(
                select(*DesktopRelease.__table__.columns, DesktopReleaseBatch.batch_id)
                .join(DesktopReleaseBatch, DesktopRelease.release_id == DesktopReleaseBatch.release_id)
                .where(
                    DesktopReleaseBatch.machine_id == body.machineId,
                    DesktopReleaseBatch.target == body.target,
                    DesktopReleaseBatch.phase.in_(ACTIVE),
                    DesktopReleaseBatch.deadline > func.clock_timestamp(),
                    DesktopRelease.pause_reason.is_(None),
                )
            ))
            if assignment:
                response["assignment"] = {
                    **release_pin(assignment, body.target),
                    "batchId": assignment["batch_id"],
                }
            return response

    @desktop.post("/session/release/progress")
    def progress(body: Progress, request: Request):
        if body.machineId != request.state.client_id:
            raise HTTPException(403, "Installation belongs to another client")
        contact = None
        if body.phase == "ready" and body.sessionId and store.presence.redis is not None:
            # A poll or slot return is contact, never confirmation of a report.
            # Without trusted heartbeat evidence rely on the actual DB report.
            snapshot = store.presence.snapshot()
            if snapshot.trusted:
                contact = snapshot.confirmed.get(body.sessionId)
        with store.connect() as db:
            decision = record_progress(db, body, contact)
            if decision.contact and store.presence.redis is None:
                db.execute(update(DesktopInstallation).where(
                    DesktopInstallation.machine_id == body.machineId
                ).values(last_seen=func.clock_timestamp()))
            if decision.schedule:
                request_schedule(db)
        if decision.contact:
            store.presence.touch_installation(body.machineId)
        if decision.schedule:
            store.rollout.recover()
        return {"active": decision.active, "confirmed": decision.confirmed}


@dataclass(frozen=True)
class ProgressDecision:
    active: bool = False
    confirmed: bool = False
    schedule: bool = False
    contact: bool = False


def record_progress(db, body, contact):
    current_lock(db)
    machine = lock_installation(db, body.machineId)
    batch = _one(db.execute(select(*DesktopReleaseBatch.__table__.columns).where(
        DesktopReleaseBatch.release_id == body.releaseId,
        DesktopReleaseBatch.batch_id == body.batchId,
        DesktopReleaseBatch.machine_id == body.machineId,
    ).with_for_update()))
    if not batch:
        raise HTTPException(404, "Unknown release batch for this installation")
    release = _one(db.execute(select(*DesktopRelease.__table__.columns).where(
        DesktopRelease.release_id == body.releaseId
    )))
    active = batch["phase"] in ACTIVE
    if active and batch["deadline"] <= db.scalar(select(func.clock_timestamp())):
        expire(db, body.batchId)
        active = False

    if body.phase == "defect":
        if not body.reason or not body.reason.strip():
            raise HTTPException(422, "A release defect requires a reason")
        db.execute(update(DesktopRelease).where(
            DesktopRelease.release_id == body.releaseId
        ).values(pause_reason=func.coalesce(DesktopRelease.pause_reason, body.reason)))
        db.execute(update(DesktopReleaseBatch).where(
            DesktopReleaseBatch.release_id == body.releaseId,
            DesktopReleaseBatch.phase.in_(ACTIVE),
        ).values(phase=case((DesktopReleaseBatch.batch_id == body.batchId, "defect"), else_="paused")))
        if active:
            return ProgressDecision(schedule=True, contact=True)

    if not active:
        if batch["phase"] == "ready" and body.phase == "ready":
            return ProgressDecision(confirmed=True)
        record_late(db, body)
        return ProgressDecision(schedule=body.phase == "defect" or batch["phase"] in ACTIVE)

    if machine["target"] != batch["target"]:
        return ProgressDecision()
    changes = {}
    if body.phase == "ready":
        if batch["phase"] != "switched" or not evidence(db, batch, release, body, contact):
            return ProgressDecision(active=True)
        changes.update(confirmed_session=body.sessionId, check_workflow=body.checkWorkflowId)
    else:
        advance = ACTIVE.index(body.phase) - ACTIVE.index(batch["phase"])
        if advance > 1:
            raise HTTPException(409, "Desktop must drain, stage and switch in order")
        if advance < 0:
            return ProgressDecision(active=True)
        if body.phase == "switched":
            changes["switched_at"] = func.coalesce(DesktopReleaseBatch.switched_at, func.clock_timestamp())

    # Evidence can take time. Recheck the deadline at the actual transition,
    # keeping evidence and phase in the same conditional update.
    changed = db.execute(update(DesktopReleaseBatch).where(
        DesktopReleaseBatch.batch_id == body.batchId,
        DesktopReleaseBatch.phase == batch["phase"],
        DesktopReleaseBatch.deadline > func.clock_timestamp(),
    ).values(
        phase=body.phase,
        deadline=func.clock_timestamp() + func.make_interval(0, 0, 0, 0, 0, 0, disconnect_seconds()),
        **changes,
    )).rowcount
    if not changed:
        expire(db, body.batchId)
        record_late(db, body)
        return ProgressDecision(schedule=True)
    ready = body.phase == "ready"
    return ProgressDecision(active=not ready, confirmed=ready, schedule=ready, contact=True)


def record_late(db, body):
    db.execute(pg_insert(desktop_release_late_report).values(
        batch_id=body.batchId,
        evidence=body.model_dump(mode="json", exclude_none=True),
    ).on_conflict_do_nothing())
    db.execute(update(DesktopReleaseBatch).where(
        DesktopReleaseBatch.batch_id == body.batchId
    ).values(late_phase=body.phase, late_at=func.clock_timestamp(), late_reason=body.reason))
