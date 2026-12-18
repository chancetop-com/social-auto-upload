"""Local dispatch lab. Only the Postiz endpoint, browser aliases and CLI are simulated."""
import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, contextmanager, ExitStack
from contextvars import ContextVar
import logging
import os
import re
import ssl
import time
from uuid import uuid4
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
import redis
from sqlalchemy import Engine, event
from sqlalchemy.util.queue import Queue
from sqlalchemy.pool import QueuePool

from gateway_fixture import credentials, live_gateway, loopback_tls
from sau_worker import __version__
from sau_worker.worker import Settings, Worker


class Metrics(logging.Handler):
    """Collect completed claim checks separately from SQL volume or HTTP responses."""

    def __init__(self):
        super().__init__()
        self.route = ContextVar("route", default=None)
        self.checked_out = 0
        self.reset()

    def middleware(self, app):
        async def measure(scope, receive, send):
            token = self.route.set(scope.get("path"))
            try:
                await app(scope, receive, send)
            finally:
                self.route.reset(token)
        return measure

    def reset(self):
        with self.lock:
            assert self.checked_out == 0
            self.started = time.monotonic()
            self.peak = 0
            self.checks = []
            self.paths = defaultdict(Counter)
            self.rows = defaultdict(Counter)
            self.queues = defaultdict(list)

    def cost(self, path):
        with self.lock:
            counts = self.paths[path]
            return {**{key: counts[key] for key in ("sql", "transactions", "writes", "pool_peak")},
                    "rows": dict(self.rows[path]),
                    "queue_ms": round(sum(self.queues[path]), 3)}

    def sample(self, eligible=()):
        """One isolated event or idle interval. Aggregate hits/eligible_events across samples."""
        with self.lock:
            wakes = [waiter for _, waiter, notified in self.checks if notified]
            return {
                "ms": round(1000 * (time.monotonic() - self.started), 2),
                "checks": len(self.checks), "notified_checks": len(wakes),
                "waiters": len(set(wakes)), "eligible_events": int(bool(eligible)),
                "hits": int(bool(self.woken.intersection(eligible))),
                "pool_peak": self.peak, "held": self.checked_out,
                "paths": {path: self.cost(path) for path in self.paths if path},
            }

    def emit(self, record):
        self.checks.append((str(record.claim_session), record.waiter_id, record.notified))

    @property
    def woken(self):
        return {session for session, _, notified in self.checks if notified}

    async def wait_checks(self, count, timeout=10):
        until = time.monotonic() + timeout
        while len(self.checks) < count:
            assert time.monotonic() < until, (len(self.checks), count)
            await asyncio.sleep(.01)

    def checkout(self, *args):
        with self.lock:
            self.checked_out += 1
            self.peak = max(self.peak, self.checked_out)
            counts = self.paths[self.route.get()]
            counts["held"] += 1
            counts["pool_peak"] = max(counts["pool_peak"], counts["held"])

    def checkin(self, *args):
        with self.lock:
            self.checked_out -= 1
            self.paths[self.route.get()]["held"] -= 1

    def begin(self, connection):
        with self.lock:
            self.paths[self.route.get()]["transactions"] += 1

    def executed(self, connection, cursor, statement, *args):
        with self.lock:
            counts = self.paths[self.route.get()]
            counts["sql"] += 1
            if (cursor.statusmessage or "").startswith(("UPDATE ", "DELETE ", "INSERT ")):
                counts["writes"] += cursor.rowcount
                match = re.search(r"\b(?:INSERT INTO|UPDATE|DELETE FROM)\s+(\w+)", statement, re.I)
                self.rows[self.route.get()][match[1] if match else "other"] += cursor.rowcount

    @contextmanager
    def observe(self):
        log = logging.getLogger("sau_gateway.claim")
        # Time blocking QueuePool waits separately from connection creation and pre-ping.
        get = Queue.get

        def timed_get(queue, block=True, timeout=None):
            if not block:
                return get(queue, block, timeout)
            started = time.monotonic()
            try:
                return get(queue, block, timeout)
            finally:
                elapsed = (time.monotonic() - started) * 1000
                with self.lock:
                    self.queues[self.route.get()].append(elapsed)

        with ExitStack() as cleanup:
            cleanup.callback(log.setLevel, log.level)
            log.setLevel(logging.DEBUG)
            log.addHandler(self)
            cleanup.callback(log.removeHandler, self)
            cleanup.enter_context(patch.object(Queue, "get", timed_get))
            for source, name, callback in [
                (QueuePool, "checkout", self.checkout), (QueuePool, "checkin", self.checkin),
                (Engine, "begin", self.begin), (Engine, "after_cursor_execute", self.executed),
            ]:
                event.listen(source, name, callback)
                cleanup.callback(event.remove, source, name, callback)
            yield


class Dispatch:
    def __init__(self, api, client, tls, tmp_path, metrics):
        self.api = api
        self.client = client
        self.tls = tls
        self.metrics = metrics
        self.calls = tmp_path / "calls"
        self.cli = tmp_path / "cli"
        self.cli.write_text(f"""#!/bin/sh
case "$1 $2" in
  '--version ') echo 'sau {__version__}' ;;
  'media predownload') exit 0 ;;
  *' check') echo valid ;;
  'tiktok upload-video')
    echo "$*" >> "$(dirname "$0")/calls"
    echo 'TikTok video upload submitted: synthetic.mp4' ;;
  *) exit 2 ;;
esac
if test -n "$SAU_WINDOW_CLOSED_FILE"; then touch "$SAU_WINDOW_CLOSED_FILE"; fi
""")
        self.cli.chmod(0o700)

    def uploads(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def worker(self, profiles, *, capacity=1, self_check=False, **settings):
        env = {**credentials(str(uuid4())), "SAU_GATEWAY_URL": str(self.api.public.base_url),
               "SAU_CLI_PATH": str(self.cli), "SAU_DEV_CHROME_ALIASES": profiles,
               "WORKER_MAX_CONCURRENCY": str(capacity), **settings}
        worker = Worker(Settings.from_env(env), self.client, self_check=self_check)
        worker.state = self.cli.parent / worker.session_id
        worker.installation = {"machineId": env["SAU_DEVICE_ID"], "revision": "a" * 40, "target": "macos-arm64"}
        return worker


@pytest_asyncio.fixture
async def dispatch(gateway_env, monkeypatch, tmp_path):
    async with dispatch_lab(monkeypatch, tmp_path) as lab:
        yield lab


@asynccontextmanager
async def dispatch_lab(monkeypatch, tmp_path):
    url = os.getenv("GATEWAY_TEST_REDIS_URL")
    if not url:
        pytest.skip("set GATEWAY_TEST_REDIS_URL for dispatch tests")
    channel = "test:dispatch:" + uuid4().hex
    monkeypatch.setenv("GATEWAY_REDIS_URL", url)
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", channel)
    # Keep commands available when an experiment isolates the notification channel.
    monkeypatch.setenv("GATEWAY_PRESENCE_NAMESPACE", channel)
    monkeypatch.setenv("GATEWAY_SESSION_CACHE_PREFIX", channel + ":")
    monkeypatch.delenv("SAU_INSTALL_ROOT", raising=False)
    monkeypatch.delenv("SAU_WORKER_GENERATION", raising=False)
    metrics = Metrics()
    tls = loopback_tls(tmp_path)
    with metrics.observe(), redis.Redis.from_url(url) as observer, live_gateway(tls=tls, middleware=metrics.middleware) as api:
        until = time.monotonic() + 5
        while not observer.pubsub_numsub(channel)[0][1]:
            assert time.monotonic() < until, "Redis listener did not subscribe"
            await asyncio.sleep(.01)
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=None, keepalive_expiry=60)
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=tls[0]),
                                     trust_env=False, limits=limits) as client:
            yield Dispatch(api, client, tls, tmp_path, metrics)
