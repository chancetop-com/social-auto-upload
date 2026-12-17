"""Opt-in, signed loopback capacity and recovery runs. See capacity.md for replay."""
import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
import json
import os
import random
import ssl
import subprocess
import time
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import psycopg
import redis

from dispatch_fixture import Dispatch, Metrics
from dispatch_load import history, percentiles, timed
from gateway_fixture import credentials, live_gateway, loopback_tls
from sau_gateway.__main__ import GatewayServer
from sau_worker.worker import Settings, Worker
from test_publish_api import postiz, video
from test_recovery import db_now


@pytest.mark.asyncio
async def test_polling(fleet):
    """Boot the actual pollers, then close all inflight sockets and fail fast until recovery."""
    workers, gateway, metrics = fleet
    polls = []
    try:
        for i in range(0, len(workers), 32):
            polls.extend(asyncio.create_task(w.poll()) for w in workers[i:i + 32])
            async with asyncio.timeout(60):
                while len(metrics.ready) < len(polls):
                    await asyncio.sleep(.01)
        await metrics.observe_period("idle", IDLE)
        assert metrics.empty > 0 and not metrics.claims
        await gateway.disconnect()
        await metrics.observe_period("outage", OUTAGE)
        gateway.available = True
        await metrics.observe_recovery(workers)
    finally:
        for poll in polls:
            poll.cancel()
        await asyncio.gather(*polls, return_exceptions=True)


SIZE = int(os.getenv("DISPATCH_SIZE", "10"))
IDLE = float(os.getenv("DISPATCH_IDLE", "65"))
OUTAGE = float(os.getenv("DISPATCH_OUTAGE", "180"))
MODE = os.getenv("DISPATCH_MODE", "guarded")
CLAIM, REPORT = "/publish-task/claim", "/session/report"


def distribution(values):
    return [len(values), *percentiles(values).values()] if values else [0]


def stats():
    # Current RSS (KiB), separate from ru_maxrss which is process lifetime high-water.
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) / 1024


def log(phase, **result):
    print("SCALE", json.dumps(dict(mode=MODE, n=SIZE, phase=phase, **result)), flush=True)


class Traffic(Metrics):
    def __init__(self):
        super().__init__()
        self.traffic = []
        self.empty = 0
        self.claims = []
        self.ready = set()

    def emit(self, record):
        super().emit(record)
        self.ready.add(str(record.claim_session))

    async def request(self, request):
        path = request.url.path
        if path in (REPORT, CLAIM):
            data = [path, json.loads(request.content)["sessionId"], time.monotonic(), None, None]
            self.traffic.append(data)
            request.extensions["traffic"] = data

    async def response(self, reply):
        data = reply.request.extensions.get("traffic")
        if data:
            await reply.aread()
            data[3:] = [time.monotonic(), reply.status_code]
            if data[0] == CLAIM and reply.is_success:
                record = reply.json()["task"]
                if record is None:
                    self.empty += 1
                else:
                    self.claims.append(record)

    def begin_sample(self):
        with self.lock:
            self.baseline = {path: self.cost(path) for path in self.paths}
            self.peak = self.checked_out
            self.start = time.monotonic()
            self.cpu = time.process_time()
            self.offset = len(self.checks)

    def finish_sample(self, phase, eligible=(), **result):
        with self.lock:
            seconds = time.monotonic() - self.start
            cpu = time.process_time() - self.cpu
            peak, held = self.peak, self.checked_out
            costs = {}
            for path in self.paths:
                c = self.cost(path)
                old = self.baseline.get(path, {})
                delta = {k: round(c[k] - old.get(k, 0), 3)
                         for k in ("sql", "transactions", "writes", "queue_ms")}
                if any(delta.values()):
                    costs[path or "background"] = dict(
                        **delta, rows=dict(Counter(c["rows"]) - Counter(old.get("rows", {}))))
            checks = self.checks[self.offset:]
        latencies = defaultdict(list)
        responses = Counter()
        for path, session, sent, end, status in self.traffic:
            if end and self.start <= end <= self.start + seconds:
                responses[f"{path}/{status}"] += 1
                if path == REPORT and status == 200:
                    latencies[path].append(1000 * (end - sent))
        wakes = [(s, waiter) for s, waiter, notified in checks if notified]
        log(phase, targets_last=os.getenv("DISPATCH_LAST") == "1", seconds=round(seconds, 3), cpu=round(cpu, 3), rss=round(stats(), 1),
            costs=costs, checks=len(checks), wake_checks=len(wakes),
            waiters=len({w for _, w in wakes}), eligible=int(bool(eligible)),
            hits=int(bool(set(eligible).intersection(s for s, _ in wakes))),
            peak=peak, held=held, reports_ms=distribution(latencies[REPORT]),
            responses=responses, **result)

    async def observe_period(self, phase, seconds):
        self.begin_sample()
        await asyncio.sleep(seconds)
        self.finish_sample(phase)
        if phase != "outage":
            return
        self.restore = time.monotonic()
        for path in (CLAIM, REPORT):
            attempts = defaultdict(list)
            for route, session, sent, _, _ in self.traffic:
                if route == path and sent >= self.start:
                    attempts[session].append(sent - self.start)
            first = [v[0] for v in attempts.values()]
            steady = [b - a for v in attempts.values() for a, b in zip(v[5:], v[6:])]
            buckets = Counter(int(t * 10) for t in first)
            log("retry", path=path, first_s=distribution(first), peak_100ms=max(buckets.values(), default=0),
                attempts=sum(map(len, attempts.values())), capped_s=distribution(steady),
                counts30=[sum(i <= t < i + 30 for v in attempts.values() for t in v)
                          for i in range(0, int(seconds), 30)])

    async def observe_recovery(self, workers):
        self.begin_sample()
        reports, claims = {}, {}
        offset = len(self.traffic)
        async with asyncio.timeout(100):
            while len(claims) < len(workers):
                await asyncio.sleep(.05)
                for path, session, sent, end, status in self.traffic[offset:]:
                    if path == REPORT and status == 200:
                        reports.setdefault(session, end - self.restore)
                    if path == CLAIM and session in reports and sent >= self.restore + reports[session]:
                        claims.setdefault(session, sent - self.restore)
        self.finish_sample("recovery", first_report_s=distribution(list(reports.values())),
                           new_claim_s=distribution(list(claims.values())))


class Entry(GatewayServer):
    """Fault at the TLS listener. All healthy requests use the normal ASGI app."""
    available = True

    def __init__(self, port):
        super().__init__(port)
        app = self.config.app

        async def ingress(scope, receive, send):
            self.loop = asyncio.get_running_loop()
            if self.available or scope["type"] != "http":
                return await app(scope, receive, send)
            await receive()
            await send(dict(type="http.response.start", status=503, headers=[]))
            await send(dict(type="http.response.body", body=b""))

        self.config.app = ingress

    async def disconnect(self):
        async def cut():
            self.available = False
            sockets = list(self.server_state.connections)
            for protocol in sockets:
                protocol.transport.abort()
            log("cut", connections=len(sockets))
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(cut(), self.loop))


@pytest_asyncio.fixture
async def fleet(gateway_env, monkeypatch, tmp_path, postiz):
    random.seed(13)
    channel = "test:scale:" + uuid4().hex
    url = os.environ["GATEWAY_TEST_REDIS_URL"]
    tag = uuid4().hex
    named_url = url + ("&" if "?" in url else "?") + "client_name=" + tag
    for name, value in dict(REDIS_URL=named_url, REDIS_CHANNEL=channel, SESSION_CACHE_PREFIX=channel + ":",
                            TARGETED_WAKEUPS=int(MODE in ("guarded", "targeted")),
                            HEALTHY_RECHECKS=int(MODE != "guarded"),
                            SHARED_RECHECKS=int(MODE == "guarded"), RECHECK_SECONDS=5).items():
        monkeypatch.setenv("GATEWAY_" + name, str(value))
    monkeypatch.delenv("SAU_INSTALL_ROOT", raising=False)
    monkeypatch.delenv("SAU_WORKER_GENERATION", raising=False)
    tls, metrics = loopback_tls(tmp_path), Traffic()
    servers = []

    def capture(port):
        servers.append(Entry(port))
        return servers[-1]

    with metrics.observe(), redis.Redis.from_url(url) as observer, live_gateway(
            tls=tls, middleware=metrics.middleware, server_class=capture) as api:
        async with asyncio.timeout(10):
            while not observer.pubsub_numsub(channel)[0][1]:
                await asyncio.sleep(.01)
        context = ssl.create_default_context(cafile=tls[0])
        lab = Dispatch(api, None, tls, tmp_path, metrics)
        workers = []
        try:
            for i in range(SIZE):
                # Leave a margin below Uvicorn's 5 s keep-alive in the
                # target-last control. Reusing a socket exactly on expiry
                # can disconnect an initial poll before any task is sent.
                ttl = 2 if os.getenv("DISPATCH_LAST") == "1" else 5
                client = httpx.AsyncClient(verify=context, trust_env=False, limits=httpx.Limits(keepalive_expiry=ttl),
                    event_hooks={"request": [metrics.request], "response": [metrics.response]})
                settings = Settings.from_env({**credentials(str(UUID(int=i+1))),
                    "SAU_GATEWAY_URL": str(api.public.base_url), "SAU_CLI_PATH": str(lab.cli),
                    "SAU_DEV_CHROME_ALIASES": f"worker-{i},pair-{i//2}"})
                worker = Worker(settings, client)
                worker.installation = {"machineId": settings.auth.device_id, "revision": "a"*40,
                                       "target": "macos-arm64"}
                worker.state = tmp_path / worker.session_id
                workers.append(worker)
            metrics.lab = lab
            metrics.observer, metrics.tag = observer, tag
            yield workers, servers[0], metrics
        finally:
            await asyncio.gather(*(w.client.aclose() for w in workers))


@pytest.mark.asyncio
async def test_events(fleet, postiz, gateway_env):
    """Measure only isolated notifications as hits. Batch notifications can coalesce."""
    workers, _, metrics = fleet
    await register(workers)
    with live_gateway(tls=metrics.lab.tls, middleware=metrics.middleware) as publisher:
        for name, profiles in [
                ("exclusive", ["worker-0"]),
                ("pair", ["pair-0"]),
                ("batch", [f"worker-{i}" for i in range(8)] + ["worker-8", "worker-9"])]:
            records = await offer(workers, metrics, publisher, gateway_env, name, profiles)
            assert len(records) == len(profiles)
            metrics.begin_sample()
            for worker, record in records:
                postiz[1]["task"] = record["task"]
                receipt = await worker.finish(record)
                if record.get("operation") != "prepare":
                    assert receipt["state"] == "succeeded"
            metrics.finish_sample(name + "-finish")
        uploads = metrics.lab.uploads()
        assert len(uploads) == len(postiz[0]) == 10
        for name in ["exclusive-0", "pair-0", *(f"batch-{i}" for i in range(8))]:
            digest = sha256(name.encode()).hexdigest()
            assert sum(digest in line for line in uploads) == 1


async def offer(workers, metrics, publisher, dsn, phase, profiles):
    # Avoid a thundering herd of handshakes. Check that this request from every
    # eligible and unrelated session is waiting when we submit the first event.
    sent, records, polls = {}, [], []
    metrics.ready.clear()
    metrics.begin_sample()

    async def claim(worker):
        record = await worker.claim(30)
        if record:
            records.append((worker, record, time.monotonic()))

    try:
        # If the fleet takes a whole recheck interval to start, an early
        # candidate can claim in a timer query already underway. Isolate the
        # signal path with a matched run admitting the ten targets last.
        order = workers[10:] + workers[:10] if os.getenv("DISPATCH_LAST") == "1" else workers
        for i in range(0, SIZE, 32):
            polls.extend(asyncio.create_task(claim(w)) for w in order[i:i+32])
            async with asyncio.timeout(25):
                while len(metrics.ready) < len(polls):
                    for poll in polls[-32:]:
                        if poll.done():
                            poll.result()
                            pytest.fail('a waiter left before the load was ready')
                    await asyncio.sleep(.005)
        metrics.finish_sample(phase + "-wait")
        cutoff = db_now(dsn) + timedelta(seconds=60)
        eligible = [w.session_id for w in workers if profiles[0] in w.settings.dev_aliases]
        assert not any(poll.done() for poll in polls)
        metrics.begin_sample()
        for i, profile in enumerate(profiles):
            workflow = f"{phase}-{i}"
            task = dict(video(workflow), profileId=profile, claimDeadlineAt=cutoff.isoformat())
            task["media"][0]["url"] = "https://127.0.0.1/synthetic.mp4"
            sent[workflow] = time.monotonic()
            if i < 8:
                path, data = "occurrences", task
            else:
                path, data = "preparations", dict(task=task, expiresAt=cutoff.isoformat())
            reply = await asyncio.to_thread(publisher.internal.post, "/internal/" + path, json=data)
            reply.raise_for_status()
        # Wait for the batch including unrelated broadcast work. Keep the
        # finish/release events outside the notification window.
        while len(records) < len(profiles) and not all(p.done() for p in polls):
            await asyncio.sleep(.01)
        # Periodic checks can be continuous. Don't wait for them to stop
        # before closing the observation window.
        def notified():
            return sum(flag for _, _, flag in metrics.checks[metrics.offset:])

        settle = time.monotonic() + 6
        while True:
            before = notified()
            await asyncio.sleep(.25)
            if before == notified() and (not metrics.checked_out or time.monotonic() >= settle):
                break
        claimed = [(end - sent[r["workflowId"]]) * 1000 for _, r, end in records
                   if r.get("operation") != "prepare"]
        offered = [(end - sent[r["workflowId"]]) * 1000 for _, r, end in records
                   if r.get("operation") == "prepare"]
        metrics.finish_sample(phase, eligible if len(profiles) == 1 else (),
                              claim_ms=distribution(claimed), prep_ms=distribution(offered),
                              spread_ms=round(1000 * (max(sent.values()) - min(sent.values())), 2),
                              pending=sum(not p.done() for p in polls))
        assert {r["workflowId"] for _, r, _ in records} == sent.keys()
        assert all(r["task"]["profileId"] in w.settings.dev_aliases for w, r, _ in records)
    finally:
        for p in polls:
            p.cancel()
        done = await asyncio.gather(*polls, return_exceptions=True)
        for item in done:
            if isinstance(item, Exception):
                raise item

    with psycopg.connect(dsn) as db:
        spans = db.execute("""
            SELECT 1000 * extract(epoch FROM claimed_at-created_at)::float, claimed_at < claim_deadline
            FROM occurrence WHERE workflow_id=ANY(%s)
        """, (list(sent),)).fetchall()
        deadlines = db.execute("""
            SELECT offered_at < expires_at FROM media_preparation WHERE workflow_id=ANY(%s)
        """, (list(sent),)).fetchall()
    misses = [sum(not x[-1] for x in subset) for subset in (spans, deadlines)]
    log(phase + "-db", claim_ms=distribution([ms for ms, _ in spans if ms is not None]),
        misses=misses, counts=[len(spans), len(deadlines)])
    assert not any(misses)
    return [(w, r) for w, r, _ in records]


@pytest.mark.asyncio
async def test_history(fleet, gateway_env):
    """Use exactly the 01 seed, then take a whole warm immediate-claim pass."""
    workers, _, metrics = fleet
    await register(workers)
    history(gateway_env, [w.session_id for w in workers[:10]])
    metrics.begin_sample()
    samples = []
    for i in range(0, SIZE, 32):
        results = await asyncio.gather(*(timed(w.claim(0)) for w in workers[i:i+32]))
        assert all(record is None for record, _ in results)
        samples.extend(ms for _, ms in results)
    metrics.finish_sample("history", claim_ms=distribution(samples))
    assert metrics.empty == SIZE


async def register(workers):
    for i in range(0, SIZE, 32):
        await asyncio.gather(*(worker.report() for worker in workers[i:i + 32]))


@pytest.mark.asyncio
async def test_replacement(fleet):
    """Kill only this run's subscriber, then cancel and replace the same sessions."""
    workers, _, metrics = fleet
    await register(workers)
    for cycle in range(int(os.getenv('DISPATCH_CYCLES', '6'))):
        async with holding(workers, metrics):
            if cycle == 0:
                await resubscribe(metrics)
        await asyncio.sleep(.5)
        # Drop the driver's own completed samples before measuring retention.
        metrics.ready.clear()
        metrics.traffic.clear()
        metrics.reset()
        assert not metrics.checked_out
        log("released", cycle=cycle, held=metrics.checked_out, rss=round(stats(), 1),
            descriptors=len(os.listdir("/dev/fd")))


@asynccontextmanager
async def holding(workers, metrics):
    metrics.ready.clear()
    polls = []
    try:
        for i in range(0, SIZE, 32):
            polls.extend(asyncio.create_task(w.claim(30)) for w in workers[i:i + 32])
            async with asyncio.timeout(25):
                while len(metrics.ready) < len(polls):
                    for poll in polls[-32:]:
                        if poll.done():
                            poll.result()
                            pytest.fail('a waiter left before the load was ready')
                    await asyncio.sleep(.005)
        assert not any(p.done() for p in polls)
        yield
        assert not any(p.done() for p in polls)
    finally:
        for p in polls:
            p.cancel()
        await asyncio.gather(*polls, return_exceptions=True)


async def resubscribe(metrics):
    def subscriptions():
        return [c["id"] for c in metrics.observer.client_list("pubsub") if c["name"] == metrics.tag]

    old, = subscriptions()
    metrics.begin_sample()
    metrics.ready.clear()
    assert metrics.observer.client_kill_filter(_id=old) == 1
    async with asyncio.timeout(20):
        while not set(subscriptions()).difference([old]):
            await asyncio.sleep(.01)
        restored = time.monotonic() - metrics.start
        while len(metrics.ready) < SIZE:
            await asyncio.sleep(.01)
    metrics.finish_sample("redis", reconnected_s=round(restored, 3))


@pytest.mark.asyncio
async def test_urgent(fleet, monkeypatch, gateway_env):
    """Can two reachable urgent items behind 128 unreachable items meet their deadlines?"""
    workers, _, metrics = fleet
    await register(workers)
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=metrics.lab.tls, middleware=metrics.middleware) as silent:
        result = await urgent(workers[:2], metrics, silent, gateway_env)
    assert result == ["z-publish", "z-prepare"]


async def urgent(workers, metrics, publisher, dsn):
    metrics.ready.clear()
    metrics.begin_sample()
    polls = [asyncio.create_task(w.claim(19)) for w in workers]
    try:
        async with asyncio.timeout(5):
            while len(metrics.ready) < len(polls):
                await asyncio.sleep(.01)
        deadline = db_now(dsn) + timedelta(seconds=14)
        for i in range(129):
            for prep in (False, True):
                name = "prepare" if prep else "publish"
                if i < 128:
                    workflow, profile = f"absent-{name}-{i}", f"absent-{i}"
                else:
                    workflow, profile = "z-" + name, f"worker-{int(prep)}"
                task = dict(video(workflow), profileId=profile, claimDeadlineAt=deadline.isoformat())
                task["media"][0]["url"] = "https://127.0.0.1/synthetic.mp4"
                path = "preparations" if prep else "occurrences"
                payload = dict(task=task, expiresAt=deadline.isoformat()) if prep else task
                publisher.internal.post("/internal/" + path, json=payload).raise_for_status()
        remaining = (deadline - db_now(dsn)).total_seconds()
        result = [record and record["workflowId"] for record in await asyncio.gather(*polls)]
        metrics.finish_sample("urgent", remaining_s=round(remaining, 3), received=result)
        state = publisher.internal.get("/internal/occurrences/z-publish").raise_for_status().json()["state"]
        with psycopg.connect(dsn) as db:
            offered, expired = db.execute("""
                SELECT offered_at < expires_at, expires_at <= clock_timestamp()
                FROM media_preparation WHERE workflow_id='z-prepare'
            """).fetchone()
        log("urgent-result", publish=state, offered_in_time=offered, prep_expired=expired)
        return result
    finally:
        for poll in polls:
            poll.cancel()
        await asyncio.gather(*polls, return_exceptions=True)
