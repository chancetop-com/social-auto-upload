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
    if changed:
        request_schedule(db)
    return changed


def lock_installation(db, machine_id):
    return _one(db.execute(
        select(*DesktopInstallation.__table__.columns, func.clock_timestamp().label("now"))
        .where(DesktopInstallation.machine_id == machine_id)
        .with_for_update()
    ))


def observe(db, machine_id, target, revision, session_id=None, *, previous):
    """Record an authenticated installation, without renewing any grant."""
    stmt = pg_insert(DesktopInstallation).values(
        machine_id=machine_id,
        target=target,
        revision=revision,
        worker_session=session_id,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[DesktopInstallation.machine_id],
        set_={
            "last_seen": func.clock_timestamp(),
            "target": stmt.excluded.target,
            "revision": stmt.excluded.revision,
            "worker_session": func.coalesce(
                stmt.excluded.worker_session, DesktopInstallation.worker_session
            ),
        },
    )
    db.execute(stmt)
    if (not previous or previous["target"] != target or previous["revision"] != revision
            or (session_id and previous["worker_session"] != session_id)
            or (previous["now"] - previous["last_seen"]).total_seconds() >= online_seconds()):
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


def candidate_for(db, release):
    # Reserve an online candidate even if a different desktop happened to poll first.
    # Prefer idle and untried nodes. Once it is the last node a busy machine still wins.
    candidate = _one(
        db.execute(
            text(
                """
                SELECT m.*
                FROM desktop_installation m
                LEFT JOIN desktop_session s ON s.session_id = m.worker_session
                LEFT JOIN LATERAL (
                    SELECT b.batch_id, b.phase FROM desktop_release_batch b
                    WHERE b.release_id = :release_id AND b.machine_id = m.machine_id
                    ORDER BY b.created_at DESC LIMIT 1
                ) last_try ON true
                WHERE m.last_seen > clock_timestamp() - make_interval(secs => :online_seconds)
                  AND NOT (coalesce(last_try.phase = 'ready', false) AND m.revision = :revision)
                  AND (m.revision IS NOT NULL OR NOT EXISTS (
                      SELECT 1 FROM desktop_release_batch b
                      JOIN desktop_release r USING (release_id)
                      WHERE b.target = m.target AND b.phase = 'ready' AND r.pause_reason IS NULL
                  ))
                ORDER BY last_try.batch_id IS NOT NULL,
                    coalesce((s.report->>'freeSlots')::int < (s.report->>'capacity')::int, false),
                    m.last_seen DESC, m.machine_id LIMIT 1
                """
            ),
            {
                "release_id": release["release_id"],
                "online_seconds": online_seconds(),
                "revision": release["revision"],
            },
        )
    )
    return candidate


def next_batch(db, release):
    candidate = candidate_for(db, release)
    return assign(db, release, candidate) if candidate else None


def assign(db, release, candidate):
    expired_subq = (
        select(
            case(
                (DesktopReleaseBatch.phase == "expired", DesktopReleaseBatch.batch_id),
                else_=None,
            )
        )
        .where(DesktopReleaseBatch.release_id == release["release_id"])
        .order_by(DesktopReleaseBatch.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    return _one(
        db.execute(
            pg_insert(DesktopReleaseBatch)
            .values(
                batch_id=uuid4(),
                release_id=release["release_id"],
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


def evidence(db, batch, release, body):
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
            """
            SELECT worker.session_id FROM desktop_session worker
            CROSS JOIN LATERAL jsonb_array_elements(worker.report->'capabilities') cap
            WHERE worker.session_id = :worker_session_id
              AND worker.session_id IS DISTINCT FROM :prior_session
              AND worker.first_seen_at >= :batch_created_at
              AND worker.last_contact_at > clock_timestamp() - make_interval(secs => :online_seconds)
              AND worker.client_id = :machine_id AND worker.report->>'mode' = 'worker'
              AND worker.report->'installation' = :expected
              AND worker.report->>'release' = :version AND worker.report->>'cliRelease' = :version
              AND EXISTS (SELECT 1 FROM desktop_installation m
                          WHERE m.machine_id = :machine_id AND m.worker_session = worker.session_id)
              AND worker.report @> jsonb_build_object('preparedStarts', true)
              AND cap->>'action' = 'check'
              AND worker.report->'capabilities' @> jsonb_build_array(
                  jsonb_build_object('platform', cap->'platform', 'action', 'upload-video'),
                  jsonb_build_object('platform', cap->'platform', 'action', 'upload-note'))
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
            "prior_session": batch["prior_session"],
            "batch_created_at": batch["created_at"],
            "switched_at": batch["switched_at"],
            "online_seconds": online_seconds(),
            "machine_id": body.machineId,
            "expected": expected,
            "version": release["version"],
        },
    ).first()


def blocked_claim(db, session):
    installation = session.get("installation")
    if not installation or session["mode"] == "self-check":
        return False
    # An old in-flight long poll must not race the drain. The caller already holds
    # the session row. New work becomes eligible after validation; old claims keep
    # using their original start, lease and result paths.
    if db.execute(
        select(1).where(
            DesktopRelease.revision == installation["revision"],
            DesktopRelease.pause_reason.is_not(None),
        )
    ).first():
        return True
    if installation.get("batchId"):
        ready = db.execute(
            select(1)
            .select_from(
                DesktopReleaseBatch.__table__.join(
                    DesktopRelease,
                    DesktopReleaseBatch.release_id == DesktopRelease.release_id,
                )
            )
            .where(
                DesktopReleaseBatch.batch_id == installation["batchId"],
                DesktopReleaseBatch.machine_id == installation["machineId"],
                DesktopReleaseBatch.phase == "ready",
                DesktopRelease.revision == installation["revision"],
            )
        ).first()
        if not ready:
            return True
    return (
        db.execute(
            select(1)
            .where(
                DesktopReleaseBatch.machine_id == installation["machineId"],
                DesktopReleaseBatch.phase.in_(ACTIVE),
            )
            .limit(1)
        ).first()
        is not None
    )


def details(db, release_id):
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
                """
                SELECT m.machine_id AS "machineId", m.target, m.revision,
                    m.last_seen AS "lastContactAt",
                    m.last_seen > clock_timestamp() - make_interval(secs => :online_seconds) AS online,
                    s.report->'capabilities' AS capabilities, s.report->>'release' AS version,
                    coalesce(m.revision = :revision AND b.phase = 'ready', false) AS ready
                FROM desktop_installation m
                LEFT JOIN desktop_session s ON s.session_id = m.worker_session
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
                "release_id": release_id,
            },
        ).mappings()
    ]
    online = [node for node in release["nodes"] if node["online"]]
    release["onlineReady"] = bool(
        online and not release["pauseReason"] and all(n["ready"] for n in online)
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


class Rollout:
    def __init__(self, store):
        self.store = store
        self.notify = None
        self._guard = threading.Lock()
        self._timer = None
        self._closed = False
        self._backoff = 1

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
                SELECT q.sequence, q.pending, coalesce(b.release_id, r.release_id) AS release_id,
                       b.batch_id, b.machine_id, m.worker_session AS session_id, b.deadline,
                       clock_timestamp() AS now
                FROM desktop_release_schedule q
                LEFT JOIN desktop_release r ON NOT r.superseded AND r.pause_reason IS NULL
                LEFT JOIN desktop_release_batch b ON b.phase IN ('assigned','draining','staging','switched')
                LEFT JOIN desktop_installation m ON m.machine_id = b.machine_id
            """)).mappings().one()
            return Summary(**row)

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
                            expire(db, state.batch_id)
                    elif state.pending:
                        self._dispatch(state)
                    else:
                        break
                    state = self.summary()
                if state.pending or (state.batch_id and state.deadline <= state.now):
                    self._retry()
                    return
                self._backoff = 1
                self._arm((state.deadline - state.now).total_seconds() if state.batch_id else None)
            except Exception:
                logging.exception("Release recovery failed, retrying committed work")
                self._retry()
                return
        if self.notify:
            try:
                self.notify(state.machine_id, state.session_id, state.batch_id, state.sequence)
            except Exception:
                logging.exception("Release notification failed after commit")

    def _dispatch(self, state):
        if state.batch_id:
            with self.store.connect() as db:
                db.execute(update(DesktopReleaseSchedule).where(
                    DesktopReleaseSchedule.sequence == state.sequence, DesktopReleaseSchedule.pending,
                ).values(pending=False))
            return
        with self.store.connect() as db:
            release = _one(db.execute(select(*DesktopRelease.__table__.columns).where(
                DesktopRelease.release_id == state.release_id,
            )))
            candidate = candidate_for(db, release) if release else None
        with self.store.connect() as db:
            current_lock(db)
            if candidate:
                machine = _one(db.execute(select(*DesktopInstallation.__table__.columns).where(
                    DesktopInstallation.machine_id == candidate["machine_id"],
                    DesktopInstallation.last_seen > func.clock_timestamp() - func.make_interval(
                        0, 0, 0, 0, 0, 0, online_seconds()
                    ),
                ).with_for_update()))
                if not machine or any(machine[k] != candidate[k] for k in ("worker_session", "target", "revision")):
                    return
                if machine["worker_session"]:
                    db.execute(select(DesktopSession.session_id).where(
                        DesktopSession.session_id == machine["worker_session"],
                    ).with_for_update())
            if not db.execute(update(DesktopReleaseSchedule).where(
                DesktopReleaseSchedule.sequence == state.sequence, DesktopReleaseSchedule.pending
            ).values(pending=False, sequence=state.sequence + 1)).rowcount:
                return
            if candidate:
                assign(db, release, candidate)


def register(desktop, internal, store):
    @internal.post("/internal/releases")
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
                return details(db, installed["release_id"])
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
        store.rollout.recover()
        with store.connect() as db:
            return details(db, release_id)

    @internal.get("/internal/releases/{release_id}")
    def status(release_id: UUID):
        with store.connect() as db:
            return details(db, release_id)

    @desktop.post("/session/release/discover")
    def discover(body: Discovery, request: Request):
        if body.machineId != request.state.client_id:
            raise HTTPException(403, "Installation belongs to another client")
        with store.connect() as db:
            previous = lock_installation(db, body.machineId)
            # Discovery can never transfer a Worker binding. Only accepted reports
            # can install a new session, including during a switch.
            if (body.sessionId and previous and previous["worker_session"]
                    and body.sessionId != previous["worker_session"]):
                return {"assignment": None, "approved": None}
            pending = observe(db, body.machineId, body.target, body.revision, previous=previous)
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
        with store.connect() as db:
            current_lock(db)
            expire(db, body.batchId)
            batch = _one(
                db.execute(
                    select(*DesktopReleaseBatch.__table__.columns).where(
                        DesktopReleaseBatch.release_id == body.releaseId,
                        DesktopReleaseBatch.batch_id == body.batchId,
                        DesktopReleaseBatch.machine_id == body.machineId,
                    )
                )
            )
            if not batch:
                raise HTTPException(404, "Unknown release batch for this installation")
            release = _one(
                db.execute(
                    select(*DesktopRelease.__table__.columns).where(
                        DesktopRelease.release_id == body.releaseId
                    )
                )
            )
            if body.phase == "defect":
                if not body.reason or not body.reason.strip():
                    raise HTTPException(422, "A release defect requires a reason")
                db.execute(
                    update(DesktopRelease)
                    .where(DesktopRelease.release_id == body.releaseId)
                    .values(pause_reason=func.coalesce(DesktopRelease.pause_reason, body.reason))
                )
                db.execute(
                    update(DesktopReleaseBatch)
                    .where(
                        DesktopReleaseBatch.release_id == body.releaseId,
                        DesktopReleaseBatch.batch_id != body.batchId,
                        DesktopReleaseBatch.phase.in_(ACTIVE),
                    )
                    .values(phase="paused")
                )
            if batch["phase"] not in ACTIVE:
                if batch["phase"] == "ready" and body.phase == "ready":
                    return {"active": False, "confirmed": True}
                db.execute(
                    pg_insert(desktop_release_late_report)
                    .values(
                        batch_id=body.batchId,
                        evidence=body.model_dump(mode="json", exclude_none=True),
                    )
                    .on_conflict_do_nothing()
                )
                db.execute(
                    update(DesktopReleaseBatch)
                    .where(DesktopReleaseBatch.batch_id == body.batchId)
                    .values(
                        late_phase=body.phase,
                        late_at=func.clock_timestamp(),
                        late_reason=body.reason,
                    )
                )
                return {"active": False, "confirmed": False}
            if body.phase == "ready":
                if batch["phase"] != "switched" or not evidence(db, batch, release, body):
                    return {"active": True, "confirmed": False}
                db.execute(
                    update(DesktopReleaseBatch)
                    .where(DesktopReleaseBatch.batch_id == body.batchId)
                    .values(
                        confirmed_session=body.sessionId,
                        check_workflow=body.checkWorkflowId,
                    )
                )
            elif body.phase in ACTIVE and ACTIVE.index(body.phase) > ACTIVE.index(batch["phase"]) + 1:
                raise HTTPException(409, "Desktop must drain, stage and switch in order")
            elif body.phase in ACTIVE and ACTIVE.index(body.phase) < ACTIVE.index(batch["phase"]):
                return {"active": True, "confirmed": False}
            switched_at = (
                func.coalesce(DesktopReleaseBatch.switched_at, func.clock_timestamp())
                if body.phase == "switched"
                else DesktopReleaseBatch.switched_at
            )
            db.execute(
                update(DesktopReleaseBatch)
                .where(DesktopReleaseBatch.batch_id == body.batchId)
                .values(
                    phase=body.phase,
                    deadline=func.clock_timestamp() + func.make_interval(0, 0, 0, 0, 0, 0, disconnect_seconds()),
                    switched_at=switched_at,
                )
            )
            if body.phase in ("ready", "defect"):
                request_schedule(db)
        if body.phase in ("ready", "defect"):
            store.rollout.recover()
        return {"active": body.phase in ACTIVE, "confirmed": body.phase == "ready"}
