"""Loss-tolerant wake-ups for one Gateway process. PostgreSQL arbitrates claims."""
import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import math
import os
import random
import time
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from .deadlines import ExpiryTimers, has_urgent_work, urgent_candidates
from .routing import Registry, UpgradeNotice


log = logging.getLogger(__name__)


class Wakeups:
    def __init__(self, stopping):
        self.stopping = stopping
        self.targeted = os.environ.get("GATEWAY_TARGETED_WAKEUPS", "1") == "1"
        self.healthy_rechecks = os.environ.get("GATEWAY_HEALTHY_RECHECKS", "0") != "0"
        self.shared = not self.healthy_rechecks and os.environ.get("GATEWAY_SHARED_RECHECKS", "1") == "1"
        url = os.environ.get("GATEWAY_REDIS_URL")
        self.channel = os.environ.get("GATEWAY_REDIS_CHANNEL")
        if url and not self.channel:
            raise ValueError("Set GATEWAY_REDIS_CHANNEL to an environment-specific service channel")
        # Redis-py can reconnect inside its failure callback even with zero retries.
        # Surface the disconnect so this listener alone controls retry timing.
        self.redis = Redis.from_url(
            url, socket_connect_timeout=1, retry=Retry(NoBackoff(), 0, supported_errors=())
        ) if url else None
        self.recheck = float(os.environ.get("GATEWAY_RECHECK_SECONDS", 5))
        if not math.isfinite(self.recheck) or not 0 < self.recheck <= 30:
            raise ValueError("GATEWAY_RECHECK_SECONDS must be positive and at most 30")
        self.active = asyncio.Event()
        self.registry = Registry()
        self.background = set()
        self.started = False
        self.expiries = ExpiryTimers(self.registry)
        # Assume degraded until Redis confirms the subscription. With no URL
        # local delivery is intentional and there is nothing to reconnect.
        self.degraded_since = time.monotonic() if self.redis else None

    def _schedule(self, waiter, delay):
        # A tick due during a DB call already guarantees another check.
        if waiter.tick.done():
            return
        if waiter.recheck:
            waiter.recheck.cancel()
        waiter.recheck = asyncio.get_running_loop().call_later(delay, waiter.tick.set_result, None)

    def _disconnected(self):
        if self.degraded_since is not None:
            return
        self.degraded_since = time.monotonic()
        for waiter in self.registry.waiters:
            self._schedule(waiter, random.uniform(0, self.recheck))

    def _subscribed(self):
        # Replace any degraded timers, including on transparent resubscription.
        # Spread catch-up across at most 100 batches within the next second.
        count = len(self.registry.waiters)
        if self.degraded_since is not None:
            elapsed = time.monotonic() - self.degraded_since
            self.degraded_since = None
            log.info("Redis subscribed after %.3f s with %d pending polls", elapsed, count,
                     extra={"degraded_seconds": elapsed, "catch_up_waiters": count})
        if not count:
            return
        batch_size = math.ceil(count / 100)
        spacing = min(.05, min(1, self.recheck) * batch_size / count)
        for i, waiter in enumerate(self.registry.waiters):
            self._schedule(waiter, (i // batch_size) * spacing)

    async def drain(self):
        # No new registrations after stopping. Leave most of Uvicorn's 20 s
        # grace period for in-flight transactions and committed responses.
        await self.stopping.wait()
        pending = sorted(self.registry.waiters, key=lambda waiter: waiter.order)
        batch = max(1, math.ceil(len(pending) / 50))
        for offset in range(0, len(pending), batch):
            if offset:
                await asyncio.sleep(.1)
            for waiter in pending[offset:offset + batch]:
                waiter.retired.set_result(None)

    async def wait(self, waiter, deadline, disconnect, *, slot_delay=None):
        """Return whether there is time to recheck within the original request."""
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        if self.shared:
            self.active.set()
        if waiter.recheck is None:
            if self.degraded_since is not None:
                self._schedule(waiter, random.uniform(0, self.recheck))
            elif self.healthy_rechecks:
                self._schedule(waiter, self.recheck)
        # Reuse this poll's timeout. A renewal, release or takeover will
        # be decided by the next locked claim, never by this timer.
        if slot_delay is not None:
            remaining = min(remaining, slot_delay)
        notice = asyncio.create_task(waiter.signal.wait())
        try:
            await asyncio.wait((notice, waiter.tick, disconnect, waiter.retired), timeout=remaining,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            notice.cancel()
            await asyncio.gather(notice, return_exceptions=True)
        if self.stopping.is_set():
            # A broadcast or timed check during drain cannot release all
            # pending polls at once. Still honor disconnect and original timeout.
            await asyncio.wait((disconnect, waiter.retired), timeout=deadline - loop.time(),
                               return_when=asyncio.FIRST_COMPLETED)
            return False
        # Timed checks must not count as notification hits.
        if waiter.tick.done():
            waiter.tick = loop.create_future()
            waiter.recheck = None
            if self.degraded_since is not None or self.healthy_rechecks:
                self._schedule(waiter, self.recheck)
        return waiter.upgrade is not None or loop.time() < deadline

    async def publish(self, notice=None):
        # The caller has exited the write transaction. A failed notification has no effect on its outcome.
        if not self.targeted:
            notice = None
        self.registry.notify(notice)
        await self._send(notice)

    def _committed(self, notice):
        # Always route upgrades by installation and session, even when task
        # notifications are configured to broadcast.
        if self.stopping.is_set():
            return
        self.registry.notify(notice)
        self._spawn(self._send(notice))

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def _send(self, notice):
        if self.redis:
            try:
                data = notice.model_dump_json(exclude_none=True) if notice else "ready"
                await asyncio.wait_for(self.redis.publish(self.channel, data), timeout=1)
            except (RedisError, asyncio.TimeoutError, OSError):
                pass

    async def listen(self, rollout):
        cap = 1
        while True:
            try:
                async with self.redis.pubsub() as subscription:
                    await subscription.subscribe(self.channel)
                    async for notice in subscription.listen():
                        if notice["type"] == "subscribe":
                            cap = 1
                            self._subscribed()
                            if self.started:
                                # Do not block the subscription while recovering
                                # assignments missed during the outage.
                                self._spawn(asyncio.to_thread(rollout.recover))
                        elif notice["type"] == "message":
                            commit = self.registry.receive(notice["data"])
                            if commit and commit.batchId:
                                self._spawn(asyncio.to_thread(rollout.watch_commit, commit.sequence))
            except (RedisError, OSError):
                pass
            self._disconnected()
            # Also back off on end of stream without an explicit error.
            await asyncio.sleep(random.uniform(0, cap))
            cap = min(30, cap * 2)

    async def guard_deadlines(self, store):
        while True:
            await self.active.wait()
            self.active.clear()
            await asyncio.sleep(self.recheck)
            if not self.registry.waiters:
                continue
            self.active.set()
            if self.degraded_since is not None:
                continue  # the disconnected listener already schedules full checks
            try:
                if await asyncio.to_thread(has_urgent_work, store) and self.registry.waiters:
                    candidates = await asyncio.to_thread(urgent_candidates, store, **self.registry.waiting_sessions())
                    for session, kind in candidates:
                        self.registry.wake_session(session, kind)
            except SQLAlchemyError:
                log.warning("Deadline check failed. Retrying at the next interval.")

    @asynccontextmanager
    async def lifespan(self, app, store):
        loop = asyncio.get_running_loop()

        def committed(state):
            # The scheduler runs on request threads and deadline timers.
            notice = UpgradeNotice(id=uuid4(), sequence=state.sequence, machineId=state.machine_id,
                                   sessionId=state.session_id, batchId=state.batch_id)
            loop.call_soon_threadsafe(self._committed, notice)

        store.rollout.notify = committed
        drain = asyncio.create_task(self.drain())
        guard = asyncio.create_task(self.guard_deadlines(store)) if self.shared else None
        listener = asyncio.create_task(self.listen(store.rollout)) if self.redis else None
        try:
            await asyncio.to_thread(store.rollout.recover)
            self.started = True
            yield
        finally:
            store.rollout.notify = None
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
            if guard:
                guard.cancel()
                with suppress(asyncio.CancelledError):
                    await guard
            self.expiries.close()
            for waiter in self.registry.waiters:
                if waiter.recheck:
                    waiter.recheck.cancel()
            if listener:
                listener.cancel()
                with suppress(asyncio.CancelledError):
                    await listener
                await asyncio.gather(*self.background, return_exceptions=True)
                await self.redis.aclose()
