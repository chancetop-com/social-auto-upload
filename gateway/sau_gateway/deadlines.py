"""Optional recovery hints. Only normal claim transactions grant work."""
import asyncio
from dataclasses import dataclass
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from .leases import OCCUPIED_SLOTS
from .routing import ProfileNotice, TaskNotice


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


# Only expand live inventory when the ordinary bounded read fills a page.
# Match before LIMIT, so work for offline profiles cannot occlude every
# local route. Reports on another instance may have changed without notice.
LOCAL_ROUTES = f"""
    WITH available AS MATERIALIZED (
        SELECT session_id, report FROM desktop_session s
        WHERE s.session_id = ANY(:sessions) AND s.report->>'mode' = 'worker'
          AND (s.report->>'freeSlots')::int > 0
          AND ({OCCUPIED_SLOTS.format(session="s.session_id")}) < (s.report->>'capacity')::int
    ), routes AS MATERIALIZED (
        SELECT provider->>'provider' AS provider, profile->>'profileId' AS profile,
               capability->>'platform' AS platform, capability->>'action' AS action,
               s.session_id = ANY(:preparers) AS prepares
        FROM available s
        CROSS JOIN jsonb_array_elements(s.report->'providers') provider
        CROSS JOIN jsonb_array_elements(provider->'profiles') profile
        CROSS JOIN jsonb_array_elements(s.report->'capabilities') capability
        WHERE provider->'available' = 'true'::jsonb
          AND (capability->>'action' = 'check' OR s.report->'preparedStarts' = 'true'::jsonb)
    )
"""
ROUTE = "task->>'provider', task->>'profileId', task->>'platform', task->>'action'"


def due_notices(store, waiting=None):
    # Only overflow needs live inventory and grouping. One busy route cannot
    # fill a second page and hide an entirely different available profile.
    if waiting is None:
        formal = preparation = ""
        task_order = "claim_deadline, workflow_id"
        prep_order = "expires_at, workflow_id"
    else:
        formal = f"""
            AND (target_session = ANY(:sessions) OR (target_session IS NULL AND
                 ({ROUTE}) IN (SELECT provider, profile, platform, action FROM routes)))
            GROUP BY target_session, {ROUTE}
        """
        preparation = f"""
            AND ({ROUTE}) IN (SELECT provider, profile, platform, action FROM routes WHERE prepares)
            GROUP BY {ROUTE}
        """
        task_order = "min(claim_deadline), min(workflow_id)"
        prep_order = "min(expires_at), min(workflow_id)"
    with store.connect() as db:
        rows = db.execute(text(f"""
            {LOCAL_ROUTES if waiting is not None else ""}
            SELECT work.*, lease.session_id AS holder
            FROM (
                (SELECT 'task' AS kind, target_session, {ROUTE} FROM occurrence
                 WHERE state = 'pending' AND claim_deadline > statement_timestamp()
                   AND claim_deadline <= statement_timestamp() + interval '35 seconds'
                 {formal}
                 ORDER BY {task_order} LIMIT 128)
                UNION ALL
                (SELECT 'preparation', NULL, {ROUTE} FROM media_preparation p
                 WHERE offered_at IS NULL AND expires_at > statement_timestamp()
                   AND expires_at <= statement_timestamp() + interval '35 seconds'
                   AND NOT EXISTS (SELECT 1 FROM occurrence o WHERE o.workflow_id = p.workflow_id)
                 {preparation}
                 ORDER BY {prep_order} LIMIT 128)
            ) work(kind, target_session, provider, profile, platform, action)
            LEFT JOIN profile_lease lease
              ON lease.provider = work.provider AND lease.profile_id = work.profile
             AND lease.expires_at > statement_timestamp()
        """), waiting or {}).all()
    if waiting is None and any(sum(row.kind == kind for row in rows) >= 128 for kind in ("task", "preparation")):
        return None  # One additional bounded read with current waiting sessions.
    notices = []
    for row in rows:
        try:
            notices.append(TaskNotice(id=uuid4(), kind=row.kind, provider=row.provider, profileId=row.profile,
                                      platform=row.platform, action=row.action, sessionId=row.target_session,
                                      holderId=row.holder))
        except ValidationError:
            # Ignore malformed legacy routing data just as on Redis.
            continue
    return notices


def fresh_candidates(store, missing, sessions, preparers):
    # A missed report can leave even a zero-slot or windowless waiter
    # eligible. Consult live sessions in one batch only on a routing miss.
    routes = [dict(provider=n.provider, profile=n.profileId, platform=n.platform,
                   action=n.action, kind=n.kind, holder=str(n.holderId) if n.holderId else None) for n in missing]
    with store.connect() as db:
        return db.execute(text("""
            SELECT DISTINCT ON (r.provider, r.profile, r.platform, r.action, r.kind)
                s.session_id, r.kind
            FROM desktop_session s CROSS JOIN jsonb_to_recordset(:routes) AS r(
                provider text, profile text, platform text, action text, kind text, holder uuid)
            WHERE s.session_id = ANY(:sessions) AND (r.kind = 'task' OR s.session_id = ANY(:preparers))
              AND s.report->>'mode' = 'worker' AND (s.report->>'freeSlots')::int > 0
              AND s.report->'preparedStarts' = 'true'::jsonb
              AND s.report->'capabilities' @> jsonb_build_array(
                    jsonb_build_object('platform', r.platform, 'action', r.action))
              AND s.report->'providers' @> jsonb_build_array(jsonb_build_object(
                    'available', true, 'provider', r.provider,
                    'profiles', jsonb_build_array(jsonb_build_object('profileId', r.profile))))
            ORDER BY r.provider, r.profile, r.platform, r.action, r.kind,
                     (s.session_id = r.holder) DESC, s.session_id
            LIMIT 128
        """).bindparams(bindparam("routes", type_=JSONB)),
            {"routes": routes, "sessions": sessions, "preparers": preparers}).all()
