"""Optional recovery hints. Only normal claim transactions grant work."""
import asyncio
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import text

from .leases import ELIGIBLE_PROFILE, OCCUPIED_SLOTS
from .releases import ACTIVE, CLAIM_STATUS
from .routing import ProfileNotice


@dataclass(frozen=True)
class LeaseExpiry:
    provider: str
    profile: str
    seconds: float


def with_expiry_hint(query, matching):
    # Keep SKIP LOCKED and the physical lease predicates on the ordinary
    # candidate. On a miss, also return the earliest known blocker of matching
    # backlog, without taking its lock or adding a DB round trip.
    return f"""
        WITH ready AS ({query})
        SELECT workflow_id, task, NULL AS delay FROM ready
        UNION ALL
        (SELECT NULL, pending.task,
                extract(epoch FROM (lease.expires_at - clock_timestamp())) AS delay
         FROM occurrence AS pending JOIN profile_lease AS lease
           ON lease.provider = pending.task->>'provider' AND lease.profile_id = pending.task->>'profileId'
         WHERE NOT EXISTS (SELECT 1 FROM ready) AND {matching}
           AND lease.expires_at > clock_timestamp()
           AND lease.expires_at <= clock_timestamp() + interval '30 seconds'
         ORDER BY lease.expires_at LIMIT 1)
    """


class ExpiryTimers:
    """Coalesce all contenders for a physical profile into a single hint."""

    def __init__(self, registry):
        self.registry = registry
        self.timers = {}

    def arm(self, expiry):
        key = expiry.provider, expiry.profile
        loop = asyncio.get_running_loop()
        at = loop.time() + expiry.seconds
        if previous := self.timers.get(key):
            if previous.when() <= at:
                return
            previous.cancel()
        elif len(self.timers) >= 4096:
            return
        self.timers[key] = loop.call_at(at, self._wake, key)

    def _wake(self, key):
        del self.timers[key]
        # A renewal or takeover may have committed since the hint was read.
        # Normal matching and the locked claim run again, including re-arming.
        self.registry.notify(ProfileNotice(id=uuid4(), kind="profile", provider=key[0], profileId=key[1]))

    def close(self):
        for timer in self.timers.values():
            timer.cancel()
        self.timers.clear()


# Only publications have a claim deadline. Session-bound self-checks are
# deliberately excluded from this profile-based recovery path.
DUE_TASK = """
    pending.state = 'pending' AND pending.target_session IS NULL
    AND pending.claim_deadline > statement_timestamp()
    AND pending.claim_deadline <= statement_timestamp() + interval '35 seconds'
"""
DUE_PREPARATION = """
    pending.offered_at IS NULL AND pending.expires_at > statement_timestamp()
    AND pending.expires_at <= statement_timestamp() + interval '35 seconds'
    AND NOT EXISTS (SELECT 1 FROM occurrence o WHERE o.workflow_id = pending.workflow_id)
"""


def has_urgent_work(store):
    # No inventory expansion or per-session reads on an idle instance.
    with store.connect() as db:
        return db.scalar(text(f"""
            SELECT EXISTS (SELECT 1 FROM occurrence pending WHERE {DUE_TASK})
                OR EXISTS (SELECT 1 FROM media_preparation pending WHERE {DUE_PREPARATION})
        """))


ROUTE = "r.provider, r.profile, pending.task->>'platform', pending.task->>'action'"
MATCH = """
    r.provider = pending.task->>'provider' AND r.profile = pending.task->>'profileId'
    AND r.capabilities @> jsonb_build_array(jsonb_build_object(
        'platform', pending.task->'platform', 'action', pending.task->'action'))
"""


def urgent_candidates(store, sessions, preparers):
    # A positive index hit may be full while a missed report made another
    # session eligible. Consult live inventory in one batch. Prefer claimable
    # work before limiting routes, but keep spare room for expiry hints.
    status = CLAIM_STATUS.format(
        machine="s.client_id", session="s.session_id", revision="s.report->'installation'->>'revision'",
        batch="(s.report->'installation'->>'batchId')::uuid",
    )
    with store.connect() as db:
        return db.execute(text(f"""
            WITH available AS MATERIALIZED (
                SELECT s.session_id, s.report, w.priority
                FROM unnest(CAST(:sessions AS uuid[])) WITH ORDINALITY w(id, priority)
                JOIN desktop_session s ON s.session_id = w.id
                WHERE s.report->>'mode' = 'worker' AND (s.report->>'freeSlots')::int > 0
                  AND s.report->'preparedStarts' = 'true'::jsonb
                  AND NOT coalesce((s.report->>'draining')::boolean, false)
                  -- Filter before DISTINCT ON. One stale waiter would otherwise
                  -- consume a route's only wakeup for this entire scan.
                  AND (s.report->'installation' IS NULL OR EXISTS (
                      SELECT 1 FROM ({status}) admission WHERE NOT admission.blocked
                  ))
                  AND ({OCCUPIED_SLOTS.format(session="s.session_id")}) < (s.report->>'capacity')::int
            ), routes AS MATERIALIZED (
                SELECT s.session_id, s.priority, s.report->'capabilities' AS capabilities,
                       provider->>'provider' AS provider, profile->>'profileId' AS profile
                FROM available s
                CROSS JOIN jsonb_array_elements(s.report->'providers') provider
                CROSS JOIN jsonb_array_elements(provider->'profiles') profile
                WHERE provider->'available' = 'true'::jsonb
            ), tasks AS (
                SELECT DISTINCT ON ({ROUTE}) r.session_id, pending.claim_deadline,
                       pending.workflow_id, ({ELIGIBLE_PROFILE.format(session="r.session_id")}) AS claimable
                FROM occurrence pending JOIN routes r ON {MATCH}
                WHERE {DUE_TASK}
                ORDER BY {ROUTE}, claimable DESC, pending.claim_deadline, r.priority
            ), preparations AS (
                SELECT DISTINCT ON ({ROUTE}) r.session_id, pending.expires_at, pending.workflow_id
                FROM media_preparation pending JOIN routes r ON {MATCH}
                LEFT JOIN profile_lease l ON l.provider = r.provider AND l.profile_id = r.profile
                                         AND l.expires_at > statement_timestamp()
                WHERE {DUE_PREPARATION} AND r.session_id = ANY(:preparers)
                ORDER BY {ROUTE}, pending.expires_at, (l.session_id = r.session_id) DESC, r.priority
            )
            (SELECT session_id, 'task' FROM tasks
             ORDER BY claimable DESC, claim_deadline, workflow_id LIMIT 128)
            UNION ALL
            (SELECT session_id, 'preparation' FROM preparations
             ORDER BY expires_at, workflow_id LIMIT 128)
        """), {"sessions": sessions, "preparers": preparers, "active": list(ACTIVE)}).all()
