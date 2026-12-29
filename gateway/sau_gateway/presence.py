"""Short-lived contact evidence. Only a committed report can install a binding."""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import os
from threading import Lock
from time import monotonic
from uuid import UUID

from redis.exceptions import RedisError

from .presence_index import Index


@dataclass(frozen=True)
class Snapshot:
    trusted: bool
    sessions: dict[UUID, datetime]
    installations: dict[UUID, datetime]
    confirmed: dict[UUID, datetime]
    epoch: int = 0


def online_status(contact, trusted):
    """Missing live contact is evidence of absence only in a complete index."""
    return True if contact is not None else (False if trusted else None)


def _instant(score):
    return datetime.fromtimestamp(float(score) / 1e6, timezone.utc)


class CorruptIndex(Exception):
    pass


class WrongDevice(Exception):
    pass


# Redis TIME is authoritative for contact. Unix microseconds are exactly
# representable as sorted-set scores. Sequences, in contrast, can be int64.
_CONTACT = """
local clock = redis.call('TIME')
local now = clock[1] .. string.format('%06d', clock[2])
local sid, device, version, ttl = unpack(ARGV)
local function touch(key, id, prefix)
    redis.call('ZADD', key, 'GT', now, id)
    redis.call('HSET', KEYS[#KEYS], prefix .. id, redis.call('ZSCORE', key, id))
end
local function confirm(paired)
    local result = 1
    if paired == '1' then
        -- Membership can expire between the pre-transaction read and this
        -- publication. Report a return once, atomically with both touches.
        -- Polling can keep a session online after its confirmation expires.
        local worker = redis.call('HGET', KEYS[4], 'confirmed')
        local supervisor = redis.call('HGET', KEYS[#KEYS], 'm' .. device)
        local cutoff = (clock[1] - ttl) * 1000000 + clock[2]
        if not worker or not supervisor or worker ~= redis.call('HGET', KEYS[2], sid)
            or math.min(tonumber(worker), tonumber(supervisor)) <= cutoff then
            result = 2
        end
    end
    touch(KEYS[1], sid, 's')
    local confirmed = redis.call('HGET', KEYS[2], sid)
    if not confirmed or confirmed < now then
        confirmed = now
        redis.call('HSET', KEYS[2], sid, confirmed)
    end
    redis.call('HSET', KEYS[4], 'confirmed', confirmed)
    if paired == '1' then
        touch(KEYS[3], device, 'm')
        redis.call('EXPIRE', KEYS[5], ttl)
    end
    redis.call('EXPIRE', KEYS[4], ttl)
    return result
end
"""

_BIND = _CONTACT + """
local paired, stamp, previous = ARGV[5], ARGV[6], ARGV[7]
-- A delayed post-commit callback must never rewind the snapshot or
-- supersede a newer installation generation.
local committed = redis.call('HGET', KEYS[4], 'stamp')
if committed and stamp <= committed then return 0 end
redis.call('HSET', KEYS[4], 'epoch', ARGV[#ARGV])
if paired == '1' then
    local generation = redis.call('HGET', KEYS[5], 'stamp')
    if generation and stamp <= generation then return 0 end
    if previous ~= '' and previous ~= sid then
        redis.call('ZREM', KEYS[1], previous)
        redis.call('HDEL', KEYS[2], previous)
        redis.call('HDEL', KEYS[#KEYS], 's' .. previous)
        redis.call('DEL', KEYS[6])
    end
    redis.call('HSET', KEYS[5], 'session', sid, 'stamp', stamp)
end
redis.call('HSET', KEYS[4], 'device', device, 'version', version, 'paired', paired, 'stamp', stamp)
return confirm(paired)
"""

_HEARTBEAT = _CONTACT + """
local owner, snapshot, paired, stamp, confirmed, last, lastVersion = unpack(
    redis.call('HMGET', KEYS[4], 'device', 'version', 'paired', 'stamp', 'confirmed', 'seq', 'seqVersion'))
if not owner or redis.call('HGET', KEYS[4], 'epoch') ~= ARGV[#ARGV] then return 0 end
if owner ~= device then return -1 end
if version ~= snapshot or not stamp or stamp <= ARGV[6] then return 0 end
if not confirmed or confirmed ~= redis.call('HGET', KEYS[2], sid) then return 0 end
if paired == '1' then
    local current, generation = unpack(redis.call('HMGET', KEYS[5], 'session', 'stamp'))
    if current ~= sid or generation ~= stamp then return 0 end
end
local seq = ARGV[5]
if last and seq < last then return 0 end
if last == seq then
    if lastVersion == version then return 1 end
    return 0
end
redis.call('HSET', KEYS[4], 'seq', seq, 'seqVersion', version)
return confirm(paired)
"""


_TOUCH_SESSION = _CONTACT + """
-- A DB-verified poll or slot return can outlive a cached binding.
-- Neither reinstalls heartbeat eligibility or renews an installation.
if ARGV[3] == '1' then
    local current = redis.call('HGET', KEYS[5], 'session')
    if current and current ~= sid then return 0 end
end
touch(KEYS[1], sid, 's')
return 1
"""

_TOUCH_INSTALLATION = _CONTACT + """
touch(KEYS[3], ARGV[1], 'm')
return now
"""

_REVOKE = """
local current = redis.call('HGET', KEYS[5], 'stamp')
if current and ARGV[2] < current then return 0 end
redis.call('HSET', KEYS[5], 'session', '', 'stamp', ARGV[2])
redis.call('EXPIRE', KEYS[5], ARGV[3])
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[#KEYS], 's' .. ARGV[1])
redis.call('DEL', KEYS[4])
return 1
"""


_PRUNE = """
local clock = redis.call('TIME')
local cutoff = (clock[1] - ARGV[1]) * 1000000 + clock[2]
local function prune(key, confirmed)
    local expired = redis.call('ZRANGEBYSCORE', key, '-inf', cutoff, 'LIMIT', 0, 256)
    if #expired > 0 then
        redis.call('ZREM', key, unpack(expired))
        if confirmed then redis.call('HDEL', confirmed, unpack(expired)) end
        local prefix = confirmed and 's' or 'm'
        for i,id in ipairs(expired) do expired[i] = prefix .. id end
        redis.call('HDEL', KEYS[#KEYS], unpack(expired))
    end
    return #expired
end
return math.max(prune(KEYS[1], KEYS[2]), prune(KEYS[3]))
"""


class Presence:
    def __init__(self, store, redis, online_seconds):
        self.redis = redis
        # A failed post-commit write can leave the previous snapshot in Redis.
        # Retain the commit watermark locally until it expires or is replaced.
        self._failed = OrderedDict()
        self._lock = Lock()
        self.online_seconds = online_seconds
        # All keys touched by an atomic operation share a Redis cluster hash tag.
        channel = os.environ.get("GATEWAY_PRESENCE_NAMESPACE") or os.environ.get("GATEWAY_REDIS_CHANNEL", "")
        self.prefix = "postiz:gateway:{" + sha256(channel.encode()).hexdigest() + "}:presence:"
        self.sessions = self.prefix + "sessions"
        self.confirmed = self.prefix + "confirmed"
        self.installations = self.prefix + "installations"
        if redis is not None:
            self.index = Index(store, redis, [self.sessions, self.confirmed, self.installations,
                                              self.prefix + "index"], online_seconds)
            try:
                self.index.ensure()
            except (RedisError, OSError):
                self.index.failed()
            self._bind = self.index.script(_BIND)
            self._heartbeat = self.index.script(_HEARTBEAT)
            # Revocation is also replayed by the scheduler itself. It cannot
            # restore online evidence or recursively start another recovery.
            self._revoke = self.index.script(_REVOKE, wake_scheduler=False)
            self._touch_session = self.index.script(_TOUCH_SESSION)
            self._touch_installation = self.index.script(_TOUCH_INSTALLATION)
            self._prune = self.index.script(_PRUNE)

    async def cleanup(self):
        delay = min(30, self.online_seconds())
        while True:
            await asyncio.sleep(delay)
            try:
                count = await asyncio.to_thread(
                    self._prune, keys=[self.sessions, self.confirmed, self.installations],
                    args=[self.online_seconds()])
                delay = .1 if count == 256 else min(30, self.online_seconds())
            except (OSError, RedisError):
                delay = min(30, self.online_seconds())

    def _invalidate(self, session_id, stamp):
        with self._lock:
            previous = self._failed.pop(session_id, ("", 0))
            self._failed[session_id] = (max(previous[0], stamp), monotonic() + self.online_seconds())

    def _watermark(self, session_id):
        with self._lock:
            now = monotonic()
            while self._failed and next(iter(self._failed.values()))[1] <= now:
                self._failed.popitem(last=False)
            return self._failed.get(session_id, ("", 0))[0]

    def _keys(self, session_id, client_id):
        return [self.sessions, self.confirmed, self.installations, self.prefix + str(session_id),
                self.prefix + 'worker:' + str(client_id)]

    def bind(self, session, client_id, committed, previous):
        if self.redis is None:
            return False, False
        paired = session.mode == "worker" and session.installation is not None
        try:
            keys = self._keys(session.sessionId, client_id)
            keys.append(self.prefix + str(previous or session.sessionId))
            accepted = self._bind(keys=keys, args=[
                str(session.sessionId), str(client_id), session.reportSequence or 0,
                self.online_seconds(), int(paired), committed.isoformat(), str(previous or "")])
            return bool(accepted and session.reportSequence), accepted == 2
        except (OSError, RedisError):
            self._invalidate(session.sessionId, committed.isoformat())
            if previous and previous != session.sessionId:
                self._invalidate(previous, committed.isoformat())
            return False, False

    def touch_installation(self, machine_id):
        """Record an accepted, committed Supervisor contact independently of the Worker."""
        if self.redis is not None:
            try:
                return _instant(self._touch_installation(keys=[self.sessions, self.confirmed, self.installations], args=[str(machine_id)]))
            except (OSError, RedisError, ValueError):
                pass
        return None

    def touch_session(self, session_id, client_id, verified):
        if self.redis is not None:
            try:
                paired = verified["mode"] == "worker" and verified.get("installation") is not None
                self._touch_session(keys=self._keys(session_id, client_id),
                                    args=[str(session_id), str(client_id), int(paired)])
            except (OSError, RedisError):
                pass

    def revoke(self, session_id, client_id, stamp):
        if self.redis is not None:
            try:
                self._revoke(keys=self._keys(session_id, client_id),
                             args=[str(session_id), stamp.isoformat(), self.online_seconds()])
                return True
            except (OSError, RedisError):
                self._invalidate(session_id, stamp.isoformat())
                return False

    def heartbeat(self, body, client_id):
        if self.redis is None:
            return False, False
        try:
            result = self._heartbeat(keys=self._keys(body.sessionId, client_id), args=[
                str(body.sessionId), str(client_id), body.snapshotVersion,
                self.online_seconds(), f"{body.heartbeatSeq:019d}", self._watermark(body.sessionId)])
        except (OSError, RedisError):
            return False, False
        if result == -1:
            raise WrongDevice()
        return bool(result), result == 2

    def contact(self, index, identifier):
        """Return last evidence and tri-state online status using the same clock as writes."""
        if self.redis is not None:
            try:
                result = self.index.lookup(index, identifier)
                if result is None:
                    return None, None
                score, (seconds, micros), start = result
                if score is None:
                    return None, online_status(None, start == b"0")
                cutoff = (int(seconds) - self.online_seconds()) * 1_000_000 + int(micros)
                contact = _instant(score)
                return contact, online_status(contact if int(score) > cutoff else None, start == b"0")
            except (OSError, RedisError, ValueError):
                self.index.failed()
        return None, None

    def pair_online(self, session_id, machine_id):
        # A claim or returned slot only restores the Worker. A Supervisor
        # discovery only restores the installation. Either may have lapsed.
        if self.redis is None:
            return None
        return self.session(session_id) is not None and self.installation(machine_id) is not None

    def session(self, session_id):
        contact, online = self.contact(self.sessions, session_id)
        return contact if online else None

    def installation(self, machine_id):
        contact, online = self.contact(self.installations, machine_id)
        return contact if online else None

    def _online(self, key, cutoff):
        # Concurrent scores can move while paging; SCAN guarantees coverage of
        # members present for the whole walk. Collapse duplicates by maximum.
        rows = {}
        cursor = 0
        while True:
            cursor, page = self.redis.zscan(key, cursor, count=256)
            if page:
                # An old sorted set can have the right count but stale scores.
                # Compare both live and expired members against the separately
                # retained contact stamp, in one transaction per page.
                members = [member for member, _ in page]
                tag = b's' if key == self.sessions else b'm'
                with self.redis.pipeline() as pipe:
                    scores, expected = (pipe.zmscore(key, members).hmget(
                        self.index.keys[-1], [tag + member for member in members]).execute())
                for member, score, stamp in zip(members, scores, expected):
                    if (int(stamp) if stamp else None) != score:
                        raise CorruptIndex()
                    if score is not None and score > cutoff:
                        identifier = UUID(member.decode())
                        rows[identifier] = max(rows.get(identifier, 0), score)
            if not cursor:
                break
        return {identifier: _instant(score) for identifier, score in rows.items()}

    def snapshot(self):
        if self.redis is not None:
            try:
                start = self.index.ensure()
                epoch = self.index.epoch
                seconds, micros = self.redis.time()
                cutoff = (seconds - self.online_seconds()) * 1_000_000 + micros
                try:
                    sessions = self._online(self.sessions, cutoff)
                    installations = self._online(self.installations, cutoff)
                except CorruptIndex:
                    self.index.invalidate(epoch)
                    return Snapshot(False, {}, {}, {}, self.index.epoch)
                confirmed = {}
                missing = 0
                ids = list(sessions)
                for offset in range(0, len(ids), 256):
                    page = ids[offset:offset + 256]
                    # Compare confirmations and TTL bindings atomically per
                    # page. Ignore expired confirmations kept alive by polls.
                    with self.redis.pipeline() as pipe:
                        pipe.hmget(self.confirmed, [str(sid) for sid in page])
                        for sid in page:
                            pipe.hget(self.prefix + str(sid), "confirmed")
                        scores, *bindings, clock = pipe.time().execute()
                    expires = (clock[0] - self.online_seconds()) * 1_000_000 + clock[1]
                    for sid, score, bound in zip(page, scores, bindings):
                        if score and int(score) > expires:
                            if bound == score:
                                confirmed[sid] = _instant(score)
                            else:
                                missing += 1
                    if missing > 1:
                        self.index.invalidate(epoch)
                        return Snapshot(False, {}, {}, {}, self.index.epoch)
                if self.index.inspected() is None or self.index.epoch != epoch:
                    return Snapshot(False, {}, {}, {})
                if start and start <= cutoff:
                    sample = Snapshot(False, sessions, installations, confirmed, epoch)
                    with self.index.store.connect() as db:
                        complete = self.index.published(db, sample, self.online_seconds())
                    if complete and self.index.complete(epoch):
                        start = 0
                return Snapshot(not start, sessions, installations, confirmed, epoch)
            except (OSError, RedisError, ValueError):
                self.index.failed()
        return Snapshot(False, {}, {}, {})
