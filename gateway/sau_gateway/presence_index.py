"""One durable generation across Gateway instances, independent of Pub/Sub."""
from contextlib import contextmanager
import logging
from threading import Lock
from time import monotonic

from fastapi import HTTPException
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


# Only cardinalities are checked on the request path. A missing index must
# never look like a valid empty set, including during a second recovery.
_FENCE = """
local function valid()
    return redis.call('HGET', KEYS[#KEYS], 'epoch') == ARGV[#ARGV]
        and redis.call('ZCARD', KEYS[1]) == tonumber(redis.call('HGET', KEYS[#KEYS], 'sessions'))
        and redis.call('ZCARD', KEYS[3]) == tonumber(redis.call('HGET', KEYS[#KEYS], 'installations'))
        and redis.call('HLEN', KEYS[2]) == tonumber(redis.call('HGET', KEYS[#KEYS], 'confirmed'))
end
"""

_BEGIN = _FENCE + """
if not valid() then return redis.error_reply('PRESENCE invalid index') end
local function apply()
"""
_END = """
end
local result = apply()
redis.call('HSET', KEYS[#KEYS], 'sessions', redis.call('ZCARD', KEYS[1]),
    'confirmed', redis.call('HLEN', KEYS[2]), 'installations', redis.call('ZCARD', KEYS[3]))
local start = tonumber(redis.call('HGET', KEYS[#KEYS], 'start'))
if start and start > 0 and result ~= 0 and result ~= -1 then
    local now = redis.call('TIME')
    local cutoff = (now[1] - ARGV[#ARGV-1]) * 1000000 + now[2]
    if start <= cutoff and tonumber(redis.call('HGET', KEYS[#KEYS], 'probe') or '0') < tonumber(now[1]) then
        redis.call('HSET', KEYS[#KEYS], 'probe', now[1])
        return {result, 1}
    end
end
return {result, 0}
"""

_LOOKUP = _FENCE + """
if not valid() then return false end
local score = redis.call('ZSCORE', KEYS[tonumber(ARGV[1])], ARGV[2])
local stamp = redis.call('HGET', KEYS[4], ARGV[3] .. ARGV[2])
if score ~= stamp then return 0 end
return {score, redis.call('TIME'), redis.call('HGET', KEYS[4], 'start')}
"""

_CHECK = _FENCE + """
if not valid() or redis.call('HGET', KEYS[4], 'server') ~= ARGV[1] then return false end
return redis.call('HGET', KEYS[4], 'start')
"""

_START = """
local epoch = redis.call('HGET', KEYS[4], 'epoch')
if epoch and tonumber(epoch) >= tonumber(ARGV[1]) then return end
redis.call('UNLINK', unpack(KEYS))
local now = redis.call('TIME')
local start = ARGV[2] == '1' and '0' or now[1] .. string.format('%06d', now[2])
redis.call('HSET', KEYS[4], 'epoch', ARGV[1], 'start', start, 'server', ARGV[3],
           'sessions', 0, 'installations', 0, 'confirmed', 0)
"""

_COMPLETE = _FENCE + """
if valid() then redis.call('HSET', KEYS[4], 'start', '0') return 1 end
return 0
"""


class Index:
    def __init__(self, store, redis, keys, window):
        self.window = window
        self.store = store
        self.redis = redis
        self.keys = keys
        self.epoch = 0
        self._floor = 0
        self._retry = self._delay = 0
        self._probe = False
        self._rebuilding = False
        self._inflight = set()
        self._reports = Lock()
        self._lock = Lock()
        self._start = redis.register_script(_START)
        self._check = redis.register_script(_CHECK)
        self._lookup = redis.register_script(_LOOKUP)
        self._complete = redis.register_script(_COMPLETE)

    @property
    def recovering(self):
        return bool(self._delay or self._rebuilding or self.epoch < self._floor)

    @property
    def needs_check(self):
        return bool(self._delay or self.epoch < self._floor)

    @contextmanager
    def admission(self, device):
        # An outage drives Workers back to full reports. Leave connections
        # available for leases and receipts, coalescing concurrent retries.
        if not self.recovering:
            yield
            return
        with self._reports:
            if len(self._inflight) >= 8 or device in self._inflight:
                raise HTTPException(503, "Presence recovering", headers={"Retry-After": "1"})
            self._inflight.add(device)
        try:
            # Reserve the early recovery probe for a subsequent full report.
            # An outage discovered by this report's lookup must not also
            # consume the probe during its post-commit binding.
            if self.needs_check:
                try:
                    self.ensure(report=True)
                except (RedisError, OSError):
                    self.failed()
            yield
        finally:
            with self._reports:
                self._inflight.remove(device)

    def observe(self, epoch):
        self._floor = max(self._floor, epoch)

    def failed(self):
        # Close the admission fence once per outage, including on processes
        # that only saw a failed post-commit write. Reopen after inspection.
        with self._lock:
            if self._retry > monotonic():
                return
            if not self._delay:
                self._probe = True
                try:
                    self.observe(self._advance())
                except SQLAlchemyError:
                    logging.exception("Failed to persist presence outage")
            self._delay = min(10, self._delay * 2 or .25)
            self._retry = monotonic() + self._delay

    def _advance(self):
        # A downgrade drops the schedule but may leave Redis intact. Anchor
        # each generation to this database transaction so recreating the row
        # cannot reuse the previous generation within the same cluster.
        with self.store.connect() as db:
            epoch = db.scalar(text("""
                UPDATE desktop_release_schedule
                SET presence_epoch = greatest(presence_epoch + 1, txid_current()),
                    sequence = sequence + 1, pending = true
                WHERE presence_epoch = :old RETURNING presence_epoch
            """), {"old": self.epoch})
            return epoch or db.scalar(text("SELECT presence_epoch FROM desktop_release_schedule"))

    def script(self, body, *, wake_scheduler=True):
        command = self.redis.register_script(_BEGIN + body + _END)

        def execute(*, keys, args):
            if self.needs_check:
                self.ensure()
            try:
                result, probe = command(keys=[*keys, self.keys[-1]], args=[*args, self.window(), self.epoch])
            except ResponseError as exc:
                if not str(exc).startswith("PRESENCE"):
                    raise
                self.ensure()
                result, probe = command(keys=[*keys, self.keys[-1]], args=[*args, self.window(), self.epoch])

            if probe and wake_scheduler:
                self.store.rollout.recover()
            return result

        def guarded(**kwargs):
            try:
                return execute(**kwargs)
            except (RedisError, OSError):
                self.failed()
                raise
        return guarded

    def _server(self):
        # A persistent Redis restart may restore apparently complete but old
        # sorted sets. Check the server identity and eviction watermark only
        # on audits, never on every heartbeat or new long poll.
        return self.redis.info("server")["run_id"] + ":" + str(self.redis.info("stats")["evicted_keys"])

    def lookup(self, key, identifier):
        """Check the generation, counts and this member's evidence in one read."""
        if self.needs_check:
            self.ensure()
        epoch = self.epoch
        position, tag = (1, "s") if key == self.keys[0] else (3, "m")
        result = self._lookup(keys=self.keys, args=[position, str(identifier), tag, epoch])
        if result is None:
            self.ensure()
        elif result == 0:
            self.invalidate(epoch)
        elif epoch == self.epoch and not self.needs_check:
            return result

    def inspected(self):
        return self._check(keys=self.keys, args=[self._server(), self.epoch])

    def ensure(self, *, report=False):
        # The SQL compare-and-set elects one generation even when several
        # Gateways detect a loss. No Redis I/O inside that transaction.
        with self._lock:
            if self._retry > monotonic():
                if not report or not self._probe:
                    raise ResponseError("PRESENCE circuit open")
                self._probe = False
            if not self.epoch or self._delay:
                with self.store.connect() as db:
                    self.observe(db.scalar(text("SELECT presence_epoch FROM desktop_release_schedule")))
            self.epoch = max(self._floor, self.epoch)
            start = self.inspected()
            if start is None:
                # If the durable generation moved while Redis was down, a
                # second CAS is harmless and fences a restored Redis backup.
                creating = not self.epoch
                self.epoch = self._advance()
                fresh = False
                if creating:
                    with self.store.connect() as db:
                        fresh = not db.scalar(text("SELECT EXISTS (SELECT 1 FROM desktop_installation)"))
                self._start(keys=self.keys, args=[self.epoch, int(fresh), self._server()])
                start = self.inspected()
                if start is None:
                    raise ResponseError("PRESENCE recovery superseded")
            self._delay = self._retry = 0
            self._rebuilding = bool(int(start))
            return int(start)

    def invalidate(self, epoch):
        with self._lock:
            if epoch != self.epoch:
                return
            self.epoch = self._advance()
            self._start(keys=self.keys, args=[self.epoch, 0, self._server()])
            self._rebuilding = True

    def complete(self, epoch):
        if self._complete(keys=self.keys, args=[epoch]):
            self._rebuilding = False
            return True
        return False

    @staticmethod
    def published(db, snapshot, seconds):
        # A dispatcher may have read Redis immediately before a registration
        # committed. Do not consume its durable wake before the new data appears.
        return db.scalar(text("""
            SELECT presence_epoch = :epoch AND NOT EXISTS (
                SELECT 1 FROM desktop_installation m
                LEFT JOIN desktop_session s ON s.session_id = m.worker_session
                WHERE m.presence_due_at > clock_timestamp() - make_interval(secs => :seconds)
                  AND (m.machine_id <> ALL(CAST(:devices AS uuid[]))
                       OR (s.reported_at = m.presence_due_at AND s.session_id <> ALL(CAST(:sessions AS uuid[]))))
            ) FROM desktop_release_schedule
        """), {"epoch": snapshot.epoch, "seconds": seconds, "devices": list(snapshot.installations),
               "sessions": list(snapshot.sessions)})
