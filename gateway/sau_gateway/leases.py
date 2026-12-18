"""Live physical profile ownership, independent of an occurrence's result history."""
from dataclasses import dataclass
import os
from uuid import uuid4

from sqlalchemy import text


@dataclass(frozen=True)
class LeasePolicy:
    renew_seconds: int
    validity_seconds: int

    @classmethod
    def from_env(cls):
        renew = int(os.environ.get("GATEWAY_PROFILE_RENEW_SECONDS", 300))
        validity = int(os.environ.get("GATEWAY_PROFILE_LEASE_SECONDS", 900))
        if not 0 < renew < validity:
            raise ValueError("Profile renewal must be positive and shorter than lease validity")
        return cls(renew, validity)


ELIGIBLE_PROFILE = """
    NOT EXISTS (
        SELECT 1 FROM profile_lease lease
        WHERE lease.provider = pending.task->>'provider' AND lease.profile_id = pending.task->>'profileId'
          AND lease.expires_at > clock_timestamp()
          AND (lease.session_id != {session} OR EXISTS (
              SELECT 1 FROM occurrence member WHERE member.lease_grant_id = lease.grant_id
                AND member.command_ended_at IS NULL AND member.task->>'platform' = pending.task->>'platform'
          ))
    ) AND NOT EXISTS (
        SELECT 1 FROM occurrence legacy WHERE legacy.lease_grant_id IS NULL
        AND legacy.lease_expires_at > clock_timestamp() AND legacy.state IN ('claimed', 'started')
        AND legacy.task->>'provider' = pending.task->>'provider'
        AND legacy.task->>'profileId' = pending.task->>'profileId'
    )
"""


def holder(db, task):
    # A hint for choosing a first candidate only. Never lock or reserve on enqueue.
    return db.scalar(
        text("""
            SELECT session_id FROM profile_lease
            WHERE provider = :provider AND profile_id = :profile_id AND expires_at > clock_timestamp()
        """),
        {"provider": task.provider, "profile_id": task.profileId},
    )


_LIVE_COMMANDS = """
    FROM occurrence o LEFT JOIN profile_lease l ON l.grant_id = o.lease_grant_id
    WHERE o.session_id = {session} AND o.command_ended_at IS NULL AND (
         l.expires_at > clock_timestamp() OR (o.lease_grant_id IS NULL
         AND o.lease_expires_at > clock_timestamp() AND o.state IN ('claimed', 'started')))
"""
OCCUPIED_SLOTS = "SELECT count(*) " + _LIVE_COMMANDS


def slot_availability(db, session_id):
    # Same indexed scan as the occupancy count. A lost delivery can leave
    # the Worker advertising a slot still covered by an unexpired grant.
    return db.execute(text("""
        SELECT count(*), extract(epoch FROM
            min(coalesce(l.expires_at, o.lease_expires_at)) - clock_timestamp())
    """ + _LIVE_COMMANDS.format(session=":session_id")), {"session_id": session_id}).one()


def occupied_slots(db, session_id):
    return db.scalar(text(OCCUPIED_SLOTS.format(session=":session_id")), {"session_id": session_id})


def acquire(db, session_id, task, policy):
    provider = task["provider"]
    profile_id = task["profileId"]
    grant = uuid4()
    # The unique physical identity serializes first acquisition and takeover even
    # when the two selected pending rows, merchants and platforms all differ.
    db.execute(
        text(
            """
            INSERT INTO profile_lease (provider, profile_id, grant_id, session_id, expires_at)
            VALUES (:provider, :profile_id, :grant, :session_id,
                    clock_timestamp() + :validity_seconds * interval '1 second')
            ON CONFLICT (provider, profile_id) DO NOTHING
            """
        ),
        {
            "provider": provider,
            "profile_id": profile_id,
            "grant": grant,
            "session_id": session_id,
            "validity_seconds": policy.validity_seconds,
        },
    )
    lease = db.execute(
        text(
            """
            SELECT grant_id, session_id, expires_at FROM profile_lease
            WHERE provider = :provider AND profile_id = :profile_id FOR UPDATE
            """
        ),
        {"provider": provider, "profile_id": profile_id},
    ).mappings().first()
    takeover = db.execute(
        text(
            """
            UPDATE profile_lease
            SET grant_id = :grant, session_id = :session_id,
                expires_at = clock_timestamp() + :validity_seconds * interval '1 second'
            WHERE provider = :provider AND profile_id = :profile_id AND expires_at <= clock_timestamp()
            RETURNING grant_id, session_id, expires_at
            """
        ),
        {
            "grant": grant,
            "session_id": session_id,
            "validity_seconds": policy.validity_seconds,
            "provider": provider,
            "profile_id": profile_id,
        },
    ).mappings().first()
    lease = takeover or lease
    if lease["session_id"] != session_id:
        return None
    busy = db.execute(
        text(
            """
            SELECT 1 FROM occurrence
            WHERE lease_grant_id = :grant_id AND command_ended_at IS NULL AND task->>'platform' = :platform
            """
        ),
        {"grant_id": lease["grant_id"], "platform": task["platform"]},
    ).first()
    if busy:
        return None
    # A joining command gets a full first-renewal window, even when the
    # previous member is just about to finish and stop its heartbeat.
    row = db.execute(
        text(
            """
            UPDATE profile_lease
            SET idle_after = NULL, expires_at = clock_timestamp() + :validity_seconds * interval '1 second'
            WHERE grant_id = :grant_id AND expires_at > clock_timestamp()
            RETURNING grant_id, expires_at
            """
        ),
        {"validity_seconds": policy.validity_seconds, "grant_id": lease["grant_id"]},
    ).mappings().first()
    return dict(row) if row is not None else None


def renew(db, body, policy):
    # One row is the authority for every platform. Only a running member
    # can extend it; an expired former owner must never revive its grant.
    db.execute(
        text(
            "SELECT 1 FROM profile_lease WHERE grant_id = :grant_id AND session_id = :session_id FOR UPDATE"
        ),
        {"grant_id": body.leaseGrantId, "session_id": body.sessionId},
    )
    row = db.execute(
        text(
            """
            UPDATE profile_lease l
            SET expires_at = clock_timestamp() + :validity_seconds * interval '1 second'
            WHERE l.grant_id = :grant_id AND l.session_id = :session_id AND l.expires_at > clock_timestamp()
              AND EXISTS (SELECT 1 FROM occurrence o WHERE o.workflow_id = :workflow_id
                          AND o.lease_grant_id = l.grant_id AND o.command_ended_at IS NULL)
            RETURNING expires_at
            """
        ),
        {
            "validity_seconds": policy.validity_seconds,
            "grant_id": body.leaseGrantId,
            "session_id": body.sessionId,
            "workflow_id": body.workflowId,
        },
    ).mappings().first()
    return row["expires_at"] if row else None


def return_slot(db, session_id):
    # A zero-capacity withdrawal can commit before either kind of completion.
    # The caller records contact only after this transaction commits.
    db.execute(
        text(
            """
            UPDATE desktop_session
            SET report = CASE WHEN report->>'draining' = 'true' THEN report ELSE jsonb_set(
                    report,
                    '{freeSlots}',
                    to_jsonb(least((report->>'capacity')::int, (report->>'freeSlots')::int + 1))
                ) END
            WHERE session_id = :session_id
            """
        ),
        {"session_id": session_id},
    )


def complete(db, body):
    # Serialize with the claimant's next poll/report before taking the physical lock.
    db.execute(
        text("SELECT 1 FROM desktop_session WHERE session_id = :session_id FOR UPDATE"),
        {"session_id": body.sessionId},
    )
    locked = db.execute(
        text("SELECT 1 FROM profile_lease WHERE grant_id = :grant_id AND session_id = :session_id FOR UPDATE"),
        {"grant_id": body.leaseGrantId, "session_id": body.sessionId},
    ).first()
    if not locked:
        return None
    ended = db.execute(
        text(
            """
            UPDATE occurrence o SET command_ended_at = clock_timestamp() FROM profile_lease l
            WHERE workflow_id = :workflow_id AND o.session_id = :session_id
              AND o.lease_grant_id = :grant_id AND o.command_ended_at IS NULL
              AND l.grant_id = o.lease_grant_id AND l.expires_at > clock_timestamp()
            RETURNING workflow_id
            """
        ),
        {
            "workflow_id": body.workflowId,
            "session_id": body.sessionId,
            "grant_id": body.leaseGrantId,
        },
    ).first()
    if not ended:
        return None
    return_slot(db, body.sessionId)
    idle = db.execute(
        text(
            """
            UPDATE profile_lease l SET idle_after = :workflow_id
            WHERE l.grant_id = :grant_id AND NOT EXISTS (
                SELECT 1 FROM occurrence o WHERE o.lease_grant_id = l.grant_id AND o.command_ended_at IS NULL)
            RETURNING grant_id
            """
        ),
        {"workflow_id": body.workflowId, "grant_id": body.leaseGrantId},
    ).first()
    return bool(idle)


def release(db, body):
    # idle_after fences a delayed closure observation from an earlier quiet period.
    return db.execute(
        text(
            """
            UPDATE profile_lease SET expires_at = clock_timestamp(), idle_after = NULL
            WHERE grant_id = :grant_id AND session_id = :session_id
              AND idle_after = :workflow_id AND expires_at > clock_timestamp()
            RETURNING provider, profile_id
            """
        ),
        {
            "grant_id": body.leaseGrantId,
            "session_id": body.sessionId,
            "workflow_id": body.workflowId,
        },
    ).first()


def holds(db, body):
    row = db.execute(
        text(
            """
            SELECT 1 FROM profile_lease l JOIN occurrence o ON l.grant_id = o.lease_grant_id
            WHERE o.workflow_id = :workflow_id AND l.session_id = :session_id
              AND o.command_ended_at IS NULL AND l.expires_at > clock_timestamp()
            FOR UPDATE OF l
            """
        ),
        {"workflow_id": body.workflowId, "session_id": body.sessionId},
    ).first()
    return bool(row)
