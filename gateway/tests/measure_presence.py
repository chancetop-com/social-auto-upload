"""Signed desktop replay. Run only against a disposable local lab, see capacity.md."""

import argparse
import asyncio
import ctypes
import gc
import json
import os
import platform
import random
import re
import ssl
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from math import ceil
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import redis
import redis.asyncio.connection
from dispatch_fixture import Dispatch, Metrics
from gateway_fixture import (
    SHARED_CLIENT_ID,
    SHARED_SECRET_KEY,
    live_gateway,
    loopback_tls,
)
from psycopg.conninfo import conninfo_to_dict
from sau_gateway.database import migrate
from sau_gateway.releases import RELEASE_LOCK
from sau_gateway.routing import Registry
from sau_worker import __version__
from sqlalchemy import Engine, event

LIMIT = 48
WINDOW = 5
CLAIM = "/publish-task/claim"
REPORT = "/session/report"
DISCOVER = "/session/release/discover"
HEARTBEAT = "/session/heartbeat"
now = time.monotonic


def percentiles(samples):
    s = sorted(samples)
    return {f"p{p}": round(s[ceil(p * len(s) / 100) - 1], 3) for p in (50, 95, 99)} if s else {}


def process_info():
    """Resident bytes and open descriptors in this combined process on macOS."""
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    task = (ctypes.c_uint64 * 32)()
    fds = (ctypes.c_int32 * 8192)()
    pid = os.getpid()
    assert libproc.proc_pidinfo(pid, 4, 0, task, ctypes.sizeof(task)) > 0
    nfds = libproc.proc_pidinfo(pid, 1, 0, fds, ctypes.sizeof(fds)) // 8
    assert 0 < nfds < 4096
    return {"rss_bytes": task[1], "fds": nfds, "sockets": fds[1 : 2 * nfds : 2].count(2)}


class Observe(Metrics):
    def reset(self):
        super().reset()
        self.sql_lock_ms = defaultdict(list)
        self.lock_samples = defaultdict(float)
        self.lock_owner = {}
        self.redis_batches = Counter()
        self.redis_commands = defaultdict(Counter)
        self.waiters = self.waiter_peak = 0
        self.parked_without_db = 0
        self.lock_peak = self.lock_probes = 0
        self.resource_peaks = Counter()

    def middleware(self, app):
        measured = super().middleware(app)
        if not getattr(self, "trace_heartbeats", False):
            return measured
        previous = {}
        self.heartbeat_gaps = []
        self.heartbeat_errors = []
        self.redis_failures = []
        self.gc_pauses = []

        async def interval(scope, receive, send):
            # Capture the initial report too, so a late first heartbeat has
            # a measured origin. No identities or request bodies are exported.
            if scope.get("path") not in (REPORT, HEARTBEAT):
                return await measured(scope, receive, send)
            body = bytearray()
            arrived = now()

            async def incoming():
                message = await receive()
                body.extend(message.get("body", b""))
                return message

            async def outgoing(message):
                if message["type"] == "http.response.start" and body:
                    sid = json.loads(body)["sessionId"]
                    gap = round(arrived - previous[sid], 3) if sid in previous else None
                    if gap is not None and scope["path"] == HEARTBEAT:
                        self.heartbeat_gaps.append(gap)
                    if message["status"] == 200:
                        previous[sid] = now()
                    else:
                        self.heartbeat_errors.append({"status": message["status"], "since_ack_s": gap})
                await send(message)

            return await measured(scope, incoming, outgoing)
        return interval

    def before_sql(self, conn, cursor, sql, *args):
        if "pg_advisory_xact_lock(" in sql:
            self.lock_owner[conn.connection.driver_connection.info.backend_pid] = (self.route.get(), now())

    def executed(self, conn, cursor, sql, *args):
        if "pg_advisory_xact_lock(" in sql and (
            item := self.lock_owner.pop(conn.connection.driver_connection.info.backend_pid, None)
        ):
            route, t = item
            self.sql_lock_ms[route].append((now() - t) * 1000)
        super().executed(conn, cursor, sql, *args)

    def redis_send(self, data):
        # A packed send corresponds to one Redis client exchange, possibly pipelined.
        # Record only the RESP command names, never request arguments or keys.
        route = self.route.get()
        packet = data if isinstance(data, bytes) else b"".join(data)
        names = re.findall(rb"(?:^|\r\n)\*\d+\r\n\$\d+\r\n([a-zA-Z_]+)(?=\r\n)", packet)
        with self.lock:
            self.redis_batches[route] += 1
            self.redis_commands[route].update(name.decode().upper() for name in names)

    @contextmanager
    def probes(self):
        sync_send = redis.connection.Connection.send_packed_command
        async_send = redis.asyncio.connection.Connection.send_packed_command
        register = Registry.register

        def measured_sync(connection, command, *args, **kwargs):
            self.redis_send(command)
            return sync_send(connection, command, *args, **kwargs)

        async def measured_async(connection, command, *args, **kwargs):
            self.redis_send(command)
            return await async_send(connection, command, *args, **kwargs)

        @contextmanager
        def measured_register(registry, *args, **kwargs):
            with register(registry, *args, **kwargs) as waiter:
                self.waiters += 1
                self.waiter_peak = max(self.waiter_peak, self.waiters)
                try:
                    yield waiter
                finally:
                    self.waiters -= 1

        with ExitStack() as s:
            if getattr(self, "trace_heartbeats", False):
                # Distinguish a genuinely late request from the Redis generation
                # fence. Record exception names and pauses, never keys or bodies.
                execute = redis.Redis.execute_command
                origin = now()
                gc_started = origin

                def measured_command(client, name, *args, **kwargs):
                    start = now()
                    try:
                        return execute(client, name, *args, **kwargs)
                    except (OSError, redis.RedisError) as exc:
                        self.redis_failures.append({
                            "start_s": round(start - origin, 3), "elapsed_s": round(now() - start, 3),
                            "error": type(exc).__name__, "command": str(name).split(" ")[0], "path": self.route.get(),
                        })
                        raise

                def collection(phase, details):
                    nonlocal gc_started
                    if phase == "start":
                        gc_started = now()
                    elif now() - gc_started > .05:
                        self.gc_pauses.append({
                            "start_s": round(gc_started - origin, 3), "elapsed_s": round(now() - gc_started, 3),
                        })

                s.enter_context(patch.object(redis.Redis, "execute_command", measured_command))
                gc.callbacks.append(collection)
                s.callback(gc.callbacks.remove, collection)
            s.enter_context(patch.object(Registry, "register", measured_register))
            s.enter_context(patch.object(redis.connection.Connection, "send_packed_command", measured_sync))
            s.enter_context(patch.object(redis.asyncio.connection.Connection, "send_packed_command", measured_async))
            event.listen(Engine, "before_cursor_execute", self.before_sql)
            s.callback(event.remove, Engine, "before_cursor_execute", self.before_sql)
            yield

    async def sample_resources(self, db, stop):
        previous = now()
        while not stop.is_set():
            rows = await db.execute(
                """SELECT pid FROM pg_locks WHERE locktype='advisory'
                AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                AND objid=%s AND NOT granted""",
                (RELEASE_LOCK,),
            )
            pids = [pid for (pid,) in await rows.fetchall()]
            sampled = now()
            self.lock_probes += 1
            self.lock_peak = max(self.lock_peak, len(pids))
            for pid in pids:
                path = self.lock_owner.get(pid, ("unattributed_lock",))[0]
                self.lock_samples[path] += (sampled - previous) * 1000
            previous = sampled
            if self.waiters and not self.checked_out:
                self.parked_without_db = max(self.parked_without_db, self.waiters)
            self.resource_peaks |= Counter(process_info())
            await asyncio.sleep(0.02)

    def detail(self, route):
        lock = self.sql_lock_ms[route]
        return {
            **self.cost(route),
            "pool_blocks": len(self.queues[route]),
            "lock_calls": len(lock),
            "lock_sql_ms": round(sum(lock), 3),
            "lock_wait_estimate_ms": round(self.lock_samples[route], 3),
            "redis_packed_sends": self.redis_batches[route],
            "redis_commands": dict(self.redis_commands[route]),
        }


async def send(w, path, seq):
    if path == CLAIM:
        reply = await w.post(path, {"sessionId": w.session_id, "waitSeconds": 0, "acceptPreparation": True})
        assert reply["task"] is None and not reply.get("upgradePending")
    if path == REPORT:
        reply = await w.post(path, {**w.last_report, "reportSequence": seq})
        assert reply["sessionId"] == w.session_id and reply["reportSequence"] == seq
        assert not reply.get("upgradePending")
    if path == HEARTBEAT:
        body = {"sessionId": w.session_id, "snapshotVersion": w.report_sequence, "heartbeatSeq": seq}
        reply = await w.post(path, body)
        assert all(reply[k] == v for k, v in body.items()) and reply["upgradePending"] is False
    if path == DISCOVER:
        reply = await w.post(path, {**w.installation, "sessionId": w.session_id})
        assert reply["assignment"] is None and reply["approved"]["revision"] == w.installation["revision"]


async def warm(dispatch, db, workers, mode):
    # Real HMAC login, paired installed Worker snapshots, disposable CLI and provider aliases.
    for i in range(0, len(workers), 24):
        await asyncio.gather(*(w.report() for w in workers[i : i + 24]))
    assert all(w.ready and w.report_sequence == 1 for w in workers)
    # Seed the *history* of completed installations. No batchId on the steady-state snapshot.
    release = uuid4()
    with db.transaction():
        db.execute(
            "INSERT INTO desktop_release (release_id,revision,version) VALUES (%s,%s,%s)",
            (release, workers[0].installation["revision"], __version__),
        )
        rows = db.execute(
            """INSERT INTO desktop_release_batch
            (batch_id,release_id,machine_id,target,phase,deadline,switched_at,confirmed_session)
            SELECT gen_random_uuid(),%s,machine_id,target,'ready',now(),now(),worker_session
              FROM desktop_installation""",
            (release,),
        ).rowcount
        assert rows == len(workers)

    def verify(api=None):
        status = (api or dispatch.api).internal.get("/internal/releases/" + str(release)).raise_for_status().json()
        if api is not None:
            return status
        assert status["onlineReady"] and len(status["nodes"]) == len(workers)
        assert all(node["ready"] and node["online"] for node in status["nodes"])

    verify()
    await send(workers[-1], CLAIM, 0)
    if mode in ("installed", "event", "v3"):
        await send(workers[-1], HEARTBEAT if mode == "v3" else REPORT, 2)
    if mode == "installed":
        await send(workers[-1], DISCOVER, 0)
    return verify


def arrivals(n, mode, trial):
    rng = random.Random(8000 + trial)
    result = []
    for path, count in [
        (CLAIM, round(n * WINDOW / 27.5)),
        (HEARTBEAT if mode == "v3" else REPORT, round(n * WINDOW / 30)),
        (DISCOVER, n if mode == "installed" else 0),
    ]:
        for i, worker in enumerate(rng.sample(range(n), count)):
            result.append(((i + 0.5) * WINDOW / count, path, worker))
    return sorted(result)


def traffic(samples, elapsed):
    scheduled, entered, finished = zip(*samples)
    before = sum(t <= WINDOW for t in entered)
    done = sum(t <= WINDOW for t in finished)
    return {
        "requests": len(samples),
        "entered_by_5s": before,
        "finished_by_5s": done,
        "offered_rps": len(samples) / WINDOW,
        "entered_rps_5s": before / WINDOW,
        "finished_rps_5s": done / WINDOW,
        "drained_rps": round(len(samples) / elapsed, 3),
        "latency_ms": percentiles((end - start) * 1000 for start, end in zip(entered, finished)),
        "arrival_to_finish_ms": percentiles((end - t) * 1000 for t, end in zip(scheduled, finished)),
        "client_delay_ms": percentiles((start - t) * 1000 for t, start in zip(scheduled, entered)),
    }


async def bench(dispatch, workers, pg, cache, args):
    m = dispatch.metrics
    schedule = arrivals(args.nodes, args.mode, args.trial)
    pending = asyncio.Semaphore(LIMIT)
    active = active_peak = 0
    samples = defaultdict(list)
    stop = asyncio.Event()

    async def one(t, path, index):
        nonlocal active, active_peak
        async with pending:
            active += 1
            active_peak = max(active_peak, active)
            entered = now() - start
            await send(workers[index], path, 3)
            samples[path].append((t, entered, now() - start))
            active -= 1

    redis_before = cache.info("memory")["used_memory"]
    eviction_before = cache.info("stats")["evicted_keys"]
    before = process_info()
    async with await psycopg.AsyncConnection.connect(pg, autocommit=True) as sampler:
        with m.probes():
            m.reset()
            timestamp = datetime.now(timezone.utc).isoformat()
            cpu_start, start = time.process_time(), now()
            monitor = asyncio.create_task(m.sample_resources(sampler, stop))
            try:
                async with asyncio.TaskGroup() as group:
                    for t, path, worker in schedule:
                        await asyncio.sleep(max(0, start + t - now()))
                        group.create_task(one(t, path, worker))
                    await asyncio.sleep(max(0, start + WINDOW - now()))
                elapsed = now() - start
                cpu = time.process_time() - cpu_start
            finally:
                stop.set()
                await monitor
    assert sum(map(len, samples.values())) == len(schedule)
    assert active == m.waiters == m.checked_out == 0
    assert len(m.checks) == len(samples[CLAIM]) and m.peak <= 15
    routes = set(m.paths) | set(samples) | set(m.redis_batches) | set(m.lock_samples)
    paths = {
        (route or "background"): {**m.detail(route), **(traffic(samples[route], elapsed) if route in samples else {})}
        for route in routes
    }
    return {
        **vars(args),
        "started_utc": timestamp,
        "window_s": WINDOW,
        "inflight_limit": LIMIT,
        "elapsed_s": round(elapsed, 4),
        "overrun_s": round(elapsed - WINDOW, 4),
        "cpu_s": round(cpu, 4),
        "inflight_peak": active_peak,
        "pool_peak": m.peak,
        "pool_held_end": m.checked_out,
        "waiter_peak": m.waiter_peak,
        "waiters_end": m.waiters,
        "lock_probes": m.lock_probes,
        "lock_waiters_peak": m.lock_peak,
        "claim_checks": len(m.checks),
        "before": before,
        "peak": m.resource_peaks,
        "after": process_info(),
        "redis_server_before_bytes": redis_before,
        "redis_server_after_bytes": cache.info("memory")["used_memory"],
        "redis_db_keys": cache.dbsize(),
        "evictions": cache.info("stats")["evicted_keys"] - eviction_before,
        "paths": paths,
        **{
            k: round(sum(p.get(k, 0) for p in paths.values()), 3)
            for k in (
                "sql",
                "transactions",
                "writes",
                "queue_ms",
                "pool_blocks",
                "lock_calls",
                "lock_sql_ms",
                "lock_wait_estimate_ms",
                "redis_packed_sends",
            )
        },
        "total_http": traffic([s for rows in samples.values() for s in rows], elapsed),
    }


async def main(args):
    pg = os.environ["GATEWAY_TEST_DATABASE_URL"]
    url = os.environ["GATEWAY_TEST_REDIS_URL"]
    opts = conninfo_to_dict(pg)
    parts = urlsplit(url)
    if not (
        __debug__
        and opts.get("host") == opts.get("hostaddr", "127.0.0.1") == parts.hostname == "127.0.0.1"
        and re.fullmatch("run_[0-9a-f]{32}", opts["dbname"])
        and parts.scheme == "redis"
        and not parts.query
        and 1 <= int(parts.path[1:]) <= 127
    ):
        raise SystemExit("Use disposable loopback test databases and enable assertions")
    channel = "test:bench:" + uuid4().hex
    os.environ.update(
        GATEWAY_DATABASE_URL=pg,
        GATEWAY_REDIS_URL=url,
        GATEWAY_REDIS_CHANNEL=channel,
        GATEWAY_SESSION_CACHE_PREFIX=channel + ":auth:",
        GATEWAY_PRESENCE_NAMESPACE=channel,
        GATEWAY_AUTH_CLIENT_ID=SHARED_CLIENT_ID,
        GATEWAY_AUTH_SECRET_KEY=SHARED_SECRET_KEY,
    )
    migrate(pg)
    metrics = Observe()
    metrics.trace_heartbeats = args.duration and args.mode == "v3"
    with (
        tempfile.TemporaryDirectory() as root,
        redis.Redis.from_url(url) as cache,
        psycopg.connect(pg, autocommit=True) as db,
    ):
        tls = loopback_tls(Path(root))
        options = {}
        if args.mode == "fault":
            from dispatch_scale import Entry

            servers = []

            def capture(port):
                servers.append(Entry(port))
                return servers[-1]

            options["server_class"] = capture
        with metrics.observe(), live_gateway(tls=tls, middleware=metrics.middleware, **options) as api:
            deadline = now() + 5
            while not cache.pubsub_numsub(channel)[0][1]:
                assert now() < deadline, "Redis startup timeout"
                await asyncio.sleep(0.01)
            batch = not args.duration and args.mode in ("installed", "event", "v3")
            limit = LIMIT if batch else args.nodes + LIMIT
            limits = httpx.Limits(
                max_connections=limit, max_keepalive_connections=limit, keepalive_expiry=60 if batch else 2
            )
            async with httpx.AsyncClient(
                verify=ssl.create_default_context(cafile=tls[0]), trust_env=False, limits=limits
            ) as client:
                dispatch = Dispatch(api, client, tls, Path(root), metrics)
                if args.mode == "fault":
                    dispatch.entry = servers[0]
                workers = [dispatch.worker("node-" + str(i)) for i in range(args.nodes)]
                verify = await warm(dispatch, db, workers, args.mode)
                await asyncio.sleep(0.2)
                if batch:
                    result = await bench(dispatch, workers, pg, cache, args)
                    verify()
                else:
                    from presence_scenarios import replay

                    result = await replay(dispatch, workers, pg, cache, args, verify)
                result["redis_version"] = cache.info("server")["redis_version"]
                result["pg_version"] = db.info.server_version
                result["python"] = platform.python_version()
                print(json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("nodes", type=int, choices=[10, 100, 300, 1000, 3000, 10000])
    parser.add_argument("trial", type=int)
    parser.add_argument(
        "--mode",
        choices=["installed", "event", "v3", "steady", "dual", "parked", "fault", "load", "quiet"],
        default="v3",
    )
    parser.add_argument("--version", required=True)
    parser.add_argument("--duration", type=int, help="seconds after long-poll warmup (installed/event/v3)")
    parser.add_argument("--client-pools", type=int, default=1,
                        help="partition duration clients without increasing aggregate connections")
    args = parser.parse_args()
    if not 1 <= args.client_pools <= min(args.nodes, LIMIT) or (args.client_pools > 1 and not args.duration):
        parser.error("use 1 to min(nodes, 48) client pools in duration mode")
    if args.duration is not None and (args.duration <= 0 or args.mode not in ("installed", "event", "v3")):
        parser.error("supply positive --duration only for installed/event/v3")
    asyncio.run(main(args))
