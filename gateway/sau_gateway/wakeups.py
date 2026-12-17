"""Loss-tolerant wake-ups for one Gateway process. PostgreSQL arbitrates claims."""
import asyncio
from contextlib import asynccontextmanager, suppress
import math
import os

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .routing import Registry


class Wakeups:
    def __init__(self):
        self.targeted = os.environ.get("GATEWAY_TARGETED_WAKEUPS", "0") == "1"
        url = os.environ.get("GATEWAY_REDIS_URL")
        self.channel = os.environ.get("GATEWAY_REDIS_CHANNEL")
        if url and not self.channel:
            raise ValueError("Set GATEWAY_REDIS_CHANNEL to an environment-specific service channel")
        self.redis = Redis.from_url(url, socket_connect_timeout=1) if url else None
        self.recheck = float(os.environ.get("GATEWAY_RECHECK_SECONDS", 5))
        if not math.isfinite(self.recheck) or not 0 < self.recheck <= 30:
            raise ValueError("GATEWAY_RECHECK_SECONDS must be positive and at most 30")
        self.registry = Registry()

    async def wait(self, waiter, deadline, disconnect, stop):
        """Return whether there is time to recheck within the original request."""
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        notice = asyncio.create_task(waiter.signal.wait())
        try:
            await asyncio.wait((notice, disconnect, stop), timeout=min(remaining, self.recheck),
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            notice.cancel()
            await asyncio.gather(notice, return_exceptions=True)
        return loop.time() < deadline

    async def publish(self, notice=None):
        # The caller has exited the write transaction. A failed notification has no effect on its outcome.
        if not self.targeted:
            notice = None
        self.registry.notify(notice)
        if self.redis:
            try:
                data = notice.model_dump_json(exclude_none=True) if notice else "ready"
                await asyncio.wait_for(self.redis.publish(self.channel, data), timeout=1)
            except (RedisError, asyncio.TimeoutError, OSError):
                pass

    async def listen(self):
        while True:
            try:
                async with self.redis.pubsub() as subscription:
                    await subscription.subscribe(self.channel)
                    async for notice in subscription.listen():
                        if notice["type"] == "subscribe":
                            self.registry.notify()
                        elif notice["type"] == "message":
                            self.registry.receive(notice["data"])
            except (RedisError, OSError):
                await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(self, app):
        listener = asyncio.create_task(self.listen()) if self.redis else None
        try:
            yield
        finally:
            if listener:
                listener.cancel()
                with suppress(asyncio.CancelledError):
                    await listener
                await self.redis.aclose()
