"""Git-revision-pinned desktop releases and serialized, durable rollout decisions."""
import os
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
    desktop_release_late_report,
)

RELEASE_LOCK = 138904038


class NewRelease(WireModel):
    model_config = ConfigDict(extra="ignore")  # tolerate release CLIs that still send retired fields
    environment: Literal["dev"]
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


def expire(db):
    db.execute(
        update(DesktopReleaseBatch)
        .where(
            DesktopReleaseBatch.phase.in_(ACTIVE),
            DesktopReleaseBatch.deadline <= func.clock_timestamp(),
        )
        .values(phase="expired")
    )


def observe(db, machine_id, target, revision, session_id=None):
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
    db.execute(
        update(DesktopReleaseBatch)
        .where(
            DesktopReleaseBatch.machine_id == machine_id,
            DesktopReleaseBatch.phase.in_(ACTIVE),
            DesktopReleaseBatch.deadline > func.clock_timestamp(),
        )
        .values(
            deadline=func.clock_timestamp() + func.make_interval(0, 0, 0, 0, 0, 0, disconnect_seconds())
        )
    )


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


def next_batch(db, release):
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
    if not candidate:
        return None
    return assign(db, release, candidate)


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
                DesktopRelease.environment,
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
                        DesktopRelease.environment == release.environment,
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
                    environment=release.environment,
                    revision=release.revision,
                    version=release.version,
                )
            )
            expire(db)
            return details(db, release_id)

    @internal.get("/internal/releases/{release_id}")
    def status(release_id: UUID):
        with store.connect() as db:
            current_lock(db)
            expire(db)
            return details(db, release_id)

    @desktop.post("/session/release/discover")
    def discover(body: Discovery, request: Request):
        if body.machineId != request.state.client_id:
            raise HTTPException(403, "Installation belongs to another client")
        with store.connect() as db:
            current_lock(db)
            expire(db)
            # A bootstrap has no worker session yet. Accept only a live session
            # reporting the same installation as the source of occupancy information.
            session_id = None
            if body.sessionId:
                session_row = _one(
                    db.execute(
                        text(
                            """
                            SELECT session_id FROM desktop_session
                            WHERE session_id = :session_id AND client_id = :client_id
                              AND report->>'mode' = 'worker'
                              AND report->'installation' @> :expected
                              AND last_contact_at > clock_timestamp() - make_interval(secs => :online_seconds)
                            """
                        ).bindparams(bindparam("expected", type_=JSONB)),
                        {
                            "session_id": body.sessionId,
                            "client_id": body.machineId,
                            "expected": {
                                "machineId": str(body.machineId),
                                "target": body.target,
                                "revision": body.revision,
                            },
                            "online_seconds": online_seconds(),
                        },
                    )
                )
                session_id = session_row["session_id"] if session_row else None
            observe(db, body.machineId, body.target, body.revision, session_id)
            approved = approved_release(db, body.target)
            response = {
                "assignment": None,
                "approved": release_pin(approved, body.target) if approved else None,
            }
            # Catch-up on a previously approved release shares the rollout slot across all targets.
            batch = _one(
                db.execute(
                    select(*DesktopReleaseBatch.__table__.columns).where(
                        DesktopReleaseBatch.phase.in_(ACTIVE)
                    )
                )
            )
            if batch:
                release = _one(
                    db.execute(
                        select(*DesktopRelease.__table__.columns).where(
                            DesktopRelease.release_id == batch["release_id"]
                        )
                    )
                )
            else:
                release = _one(
                    db.execute(
                        select(*DesktopRelease.__table__.columns).where(
                            ~DesktopRelease.superseded,
                            DesktopRelease.pause_reason.is_(None),
                        )
                    )
                )
                if release:
                    batch = next_batch(db, release)
                if not batch and approved and body.revision and body.revision != approved["revision"]:
                    # Legacy installations have no registration. For registered revisions, only move forward.
                    newer = db.execute(
                        select(1).where(
                            DesktopRelease.revision == body.revision,
                            DesktopRelease.created_at >= approved["created_at"],
                        )
                    ).first()
                    if not newer:
                        release = approved
                        machine = _one(
                            db.execute(
                                select(*DesktopInstallation.__table__.columns).where(
                                    DesktopInstallation.machine_id == body.machineId
                                )
                            )
                        )
                        batch = assign(db, release, machine)
            if batch and batch["machine_id"] == body.machineId:
                response["assignment"] = {
                    **release_pin(release, batch["target"]),
                    "batchId": batch["batch_id"],
                }
            return response

    @desktop.post("/session/release/progress")
    def progress(body: Progress, request: Request):
        if body.machineId != request.state.client_id:
            raise HTTPException(403, "Installation belongs to another client")
        with store.connect() as db:
            current_lock(db)
            expire(db)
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
            return {"active": body.phase in ACTIVE, "confirmed": body.phase == "ready"}
