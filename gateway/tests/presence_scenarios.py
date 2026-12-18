"""Longer V3 trials run by measure_presence.py, using the same counters as each short batch."""

import asyncio
import multiprocessing
import time
import ssl
from contextlib import AsyncExitStack, asynccontextmanager
from collections import Counter, defaultdict
from datetime import datetime, timezone

import httpx
import psycopg
from gateway_fixture import live_gateway
from measure_presence import (
    CLAIM,
    DISCOVER,
    HEARTBEAT,
    LIMIT,
    REPORT,
    Observe,
    now,
    percentiles,
    process_info,
    send,
)


class Sample:
    """Observe both sides of a measurement boundary, including existing long polls."""

    def __init__(self, metrics, client=None):
        self.m = metrics
        self.sends = defaultdict(list)
        self.replies = defaultdict(list)
        if client:
            self.attach_worker(client)

    def attach_worker(self, client):
        client.event_hooks["request"].append(self.request)
        client.event_hooks["response"].append(self.response)

    def attach(self, internal):
        internal.event_hooks["request"].append(self.admitted)
        internal.event_hooks["response"].append(self.completed)

    async def request(self, request):
        self.admitted(request)

    def admitted(self, request):
        request.extensions["admitted"] = now()
        self.sends[request.url.path].append(request.extensions["admitted"])

    async def response(self, response):
        await response.aread()
        self.completed(response)

    def completed(self, response):
        req = response.request
        self.replies[req.url.path].append((response.status_code, now() - req.extensions["admitted"]))

    def begin(self):
        m = self.m
        with m.lock:
            parked = m.waiters
            # Reset interval counters, preserving the live gauges for any
            # outstanding requests (including busy legacy pool checkouts).
            held = m.checked_out
            by_path = {key: row["held"] for key, row in m.paths.items() if row["held"]}
            m.checked_out = 0
            m.reset()
            m.peak = m.checked_out = held
            for key, count in by_path.items():
                m.paths[key].update(held=count, pool_peak=count)
            m.waiters = m.waiter_peak = parked
        self.sends.clear()
        self.replies.clear()
        self.timestamp = datetime.now(timezone.utc).isoformat()
        self.cpu, self.start = time.process_time(), now()

    def finish(self):
        elapsed = now() - self.start
        m = self.m
        paths = {}
        for path in set(m.paths) | set(m.redis_batches) | set(self.sends) | set(self.replies):
            started = len(self.sends[path])
            replies = self.replies[path]
            codes = Counter(code for code, _ in replies)
            buckets = Counter(int((sent - self.start) * 10) for sent in self.sends[path])
            paths[path or "background"] = {
                **m.detail(path),
                "started": started,
                "finished": len(replies),
                "started_rps": round(started / elapsed, 3),
                "finished_rps": round(len(replies) / elapsed, 3),
                "peak_100ms": max(buckets.values(), default=0),
                "statuses": dict(codes),
                "errors": sum(v for k, v in codes.items() if k >= 400),
                "latency_ms": percentiles(d * 1000 for _, d in replies),
            }
        return {
            "started_utc": self.timestamp,
            "elapsed_s": round(elapsed, 3),
            "cpu_s": round(time.process_time() - self.cpu, 3),
            "peak": m.resource_peaks,
            "after": process_info(),
            "pool_peak": m.peak,
            "pool_held_end": m.checked_out,
            "waiter_peak": m.waiter_peak,
            "waiters_end": m.waiters,
            "parked_without_db": m.parked_without_db,
            "claim_checks": len(m.checks),
            "paths": paths,
            "lock_probes": m.lock_probes,
            "lock_waiters_peak": m.lock_peak,
        }


async def settled(sample, count):
    # Align the sample edges at a quiet instant. Include one outstanding
    # poll per worker in both edges, so HTTP and claim costs are comparable.
    async with asyncio.timeout(15):
        while True:
            m = sample.m
            if (
                m.waiters == count
                and m.checked_out == 0
                and len(sample.sends[CLAIM]) == count + len(sample.replies[CLAIM])
                and len(sample.sends[HEARTBEAT]) == len(sample.replies[HEARTBEAT])
            ):
                await asyncio.sleep(0.02)
                if m.waiters == count and m.checked_out == 0:
                    return
            await asyncio.sleep(0.01)


async def released(m):
    async with asyncio.timeout(10):
        while m.waiters or m.checked_out:
            await asyncio.sleep(0.02)


async def cancel_polls(polls, metrics):
    for poll in polls:
        poll.cancel()
    await asyncio.gather(*polls, return_exceptions=True)
    await released(metrics)


@asynccontextmanager
async def client_pools(workers, count, dispatch, sample):
    """One event loop, same total socket budget, smaller independent HTTP/1.1 queues."""
    async with AsyncExitStack() as cleanup:
        if count > 1:
            await dispatch.client.aclose()
            context = ssl.create_default_context(cafile=dispatch.tls[0])
            for i in range(count):
                members = workers[i::count]
                limit = len(members) + LIMIT // count + int(i < LIMIT % count)
                limits = httpx.Limits(max_connections=limit, max_keepalive_connections=limit, keepalive_expiry=2)
                client = await cleanup.enter_async_context(
                    httpx.AsyncClient(verify=context, trust_env=False, limits=limits))
                sample.attach_worker(client)
                for worker in members:
                    worker.client = client
        yield


async def sustained(sample, workers, args):
    """One real signed poll per node. Only the old install monitor waits after each reply."""
    m = sample.m
    start = now()
    tasks = []

    async def stream(worker, path, offset):
        due = start + offset
        sequence = 3  # warm() uses 1 and 2
        last_ack = None
        while True:
            await asyncio.sleep(max(0, due - now()))
            sent = now()
            try:
                if path == CLAIM:
                    assert await worker.claim() is None
                else:
                    await send(worker, path, sequence)
            except httpx.HTTPError as error:
                # Keep the original request deadline. Retain an interrupted
                # interval and its counters, never silently drop a failed node.
                failed = {"path": path, "error": type(error).__name__,
                          "schedule_delay_s": round(sent - due, 3), "http_s": round(now() - sent, 3),
                          "since_ack_s": round(now() - last_ack, 3) if last_ack is not None else None}
                if isinstance(error, httpx.HTTPStatusError):
                    failed["status"] = error.response.status_code
                return failed
            last_ack = now()
            sequence += 1
            if path == CLAIM:
                due = last_ack
            elif path == DISCOVER:
                due = last_ack + 5
            else:
                due += 30

    try:
        for i, worker in enumerate(workers):
            fraction = i / len(workers)
            tasks.append(asyncio.create_task(stream(worker, CLAIM, 25 * fraction)))
            path = HEARTBEAT if args.mode == "v3" else REPORT
            tasks.append(asyncio.create_task(stream(worker, path, 30 * fraction)))
            if args.mode == "installed":
                tasks.append(asyncio.create_task(stream(worker, DISCOVER, 5 * fraction)))
        # Exercise every path for every node before measuring. Busy samples
        # include HTTP requests crossing the boundary, reported separately.
        await asyncio.sleep(max(0, start + 31 - now()))
        with m.lock:
            parked, held = m.waiters, m.checked_out
            sample.begin()
        done, _ = await asyncio.wait(tasks, timeout=args.duration, return_when=asyncio.FIRST_COMPLETED)
        failures = [task.result() for task in done]
        with m.lock:
            result = sample.finish()
        if failures:
            result["interrupted"] = failures
        if m.trace_heartbeats:
            result["server_max_heartbeat_gap_s"] = max(m.heartbeat_gaps, default=0)
            result["server_heartbeat_failures"] = m.heartbeat_errors[:]
            result["redis_failures"] = m.redis_failures[:]
            result["gc_pauses_over_50ms"] = m.gc_pauses[:]
    finally:
        await cancel_polls(tasks, m)
    return dict(result, initial_waiters=parked, initial_connections=held, warm_s=round(sample.start - start, 3),
                after_cancel=process_info(), remaining_waiters=m.waiters, remaining_connections=m.checked_out)


async def steady(sample, workers):
    m = sample.m
    polls = []
    try:
        for w in workers:
            polls.append(asyncio.create_task(w.poll()))
            await asyncio.sleep(0.05)
        await m.wait_checks(len(workers), timeout=30)
        await settled(sample, len(workers))
        sample.begin()
        await asyncio.sleep(181)
        # Keep the exact same number of requests outstanding at each boundary.
        async with asyncio.timeout(10):
            while (
                m.waiters != len(workers)
                or m.checked_out
                or len(sample.sends[CLAIM]) != len(sample.replies[CLAIM])
                or len(sample.sends[HEARTBEAT]) != len(sample.replies[HEARTBEAT])
                or len(m.checks) != len(sample.sends[CLAIM])
            ):
                await asyncio.sleep(0.01)
        result = sample.finish()
        assert all(w.ready for w in workers)
        assert not any(p.done() for p in polls)
    finally:
        await cancel_polls(polls, m)
    result.update(waiters_end=m.waiters, pool_held_end=m.checked_out, after_cancel=process_info())
    return result


async def replay(dispatch, workers, pg, cache, args, verify):
    sample = Sample(dispatch.metrics, dispatch.client)
    sample.attach(dispatch.api.internal)
    m = sample.m
    before = cache.info("memory")["used_memory"]
    evictions = cache.info("stats")["evicted_keys"]
    async with await psycopg.AsyncConnection.connect(pg, autocommit=True) as sampler:
        stop = asyncio.Event()
        with m.probes():
            monitor = asyncio.create_task(m.sample_resources(sampler, stop))
            try:
                if args.duration:
                    async with client_pools(workers, args.client_pools, dispatch, sample):
                        result = await sustained(sample, workers, args)
                    # Keep failed samples. The offline count belongs in the
                    # result even when another stream failed with HTTPError.
                    try:
                        status = verify(dispatch.api)
                    except httpx.HTTPError as error:
                        result.setdefault("interrupted", []).append(
                            {"path": "/internal/releases", "error": type(error).__name__})
                    else:
                        nodes = status["nodes"]
                        result.update(
                            nodes_after_cancel=len(nodes),
                            online_after_cancel=sum(bool(node["online"]) for node in nodes),
                            ready_after_cancel=sum(bool(node["ready"]) for node in nodes),
                            all_ready_after_cancel=status["onlineReady"],
                        )
                elif args.mode == "fault":
                    result = await fault(sample, workers, dispatch, verify)
                elif args.mode == "load":
                    result = await load(sample, workers, dispatch)
                elif args.mode == "dual":
                    result = await dual(sample, workers, pg, dispatch.tls)
                    verify()
                elif args.mode == "quiet":
                    result = await quiet(sample, workers)
                    verify()
                elif args.mode == "parked":
                    result = await parked(sample, workers)
                elif args.mode == "steady":
                    result = await steady(sample, workers)
                    verify()
                else:
                    raise ValueError(args.mode)
            finally:
                stop.set()
                await monitor
    result.update(
        vars(args),
        redis_server_before_bytes=before,
        redis_server_after_bytes=cache.info("memory")["used_memory"],
        redis_db_keys=cache.dbsize(),
        evictions=cache.info("stats")["evicted_keys"] - evictions,
    )
    return result


async def parked(sample, workers):
    """Hold one poll per worker without synchronizing 1,000 TLS handshakes."""
    m = sample.m
    polls = []
    sample.begin()
    try:
        for i in range(0, len(workers), 24):
            polls.extend(asyncio.create_task(w.claim(30)) for w in workers[i : i + 24])
            await m.wait_checks(len(polls))
        await asyncio.sleep(1)
        plateau = process_info()
        held = m.checked_out
        assert all(not p.done() for p in polls)
    finally:
        await cancel_polls(polls, m)
    await asyncio.sleep(0.5)
    return dict(sample.finish(), plateau=plateau, held=held)


async def pulse(w, sequence, version=1):
    body = {"sessionId": w.session_id, "heartbeatSeq": sequence, "snapshotVersion": version}
    reply = await w.post(HEARTBEAT, body)
    assert all(reply[k] == v for k, v in body.items())
    return reply


async def quiet(sample, workers):
    # Expire the summary during silence. Then stagger heartbeats before and
    # after a capacity change, with no waiting claims in either interval.
    sample.begin()
    await asyncio.sleep(11)
    result = {"silent": sample.finish()}
    for sequence, key in enumerate(("heartbeats", "full"), 1):
        if sequence == 2:
            for i in range(0, len(workers), 12):
                await asyncio.gather(
                    *(
                        w.post(REPORT, {**w.last_report, "reportSequence": 2, "freeSlots": 0})
                        for w in workers[i : i + 12]
                    )
                )
        sample.begin()
        for i, w in enumerate(workers):
            await asyncio.sleep(max(0, sample.start + i * 12 / len(workers) - now()))
            reply = await pulse(w, sequence, version=sequence)
            assert not reply["upgradePending"]
        result[key] = sample.finish()
    return result


async def peer_gateway(pipe, pg, tls):
    """Run a second process with gateway instrumentation and no simulated fleet."""
    metrics = Observe()
    sample = Sample(metrics)
    async with await psycopg.AsyncConnection.connect(pg, autocommit=True) as sampler:
        stop = asyncio.Event()
        with metrics.observe(), live_gateway(tls=tls, middleware=metrics.middleware) as api, metrics.probes():
            monitor = asyncio.create_task(metrics.sample_resources(sampler, stop))
            try:
                pipe.send(str(api.public.base_url))
                while True:
                    command = await asyncio.to_thread(pipe.recv)
                    if command == "stop":
                        return
                    if command == "begin":
                        sample.begin()
                        pipe.send(process_info())
                    if command == "plateau":
                        pipe.send((process_info(), metrics.checked_out))
                    if command == "finish":
                        await released(metrics)
                        pipe.send(sample.finish())
            finally:
                stop.set()
                await monitor


def peer_main(pipe, pg, tls):
    asyncio.run(peer_gateway(pipe, pg, tls))


async def dual(sample, workers, pg, tls):
    ctx = multiprocessing.get_context("spawn")
    local, remote = ctx.Pipe()
    peer = ctx.Process(target=peer_main, args=(remote, pg, tls))
    peer.start()
    remote.close()

    async def exchange(command=None):
        if command:
            local.send(command)
        return await asyncio.wait_for(asyncio.to_thread(local.recv), 15)

    cycles = []
    try:
        url = await exchange()
        for worker in workers[1::2]:
            worker.settings.gateway = url
        for seq in (1, 2):
            polls = []
            before = process_info()
            remote_before = await exchange("begin")
            sample.begin()
            try:
                for i in range(0, len(workers), 24):
                    polls.extend(asyncio.create_task(w.claim(30)) for w in workers[i : i + 24])
                    await sample.m.wait_checks(len(polls) // 2)
                await asyncio.sleep(max(1, sample.start + 11 - now()))
                assert all(not p.done() for p in polls)
                plateau, held = process_info(), sample.m.checked_out
                remote_plateau, remote_held = await exchange("plateau")
                # Exercise each process's summary TTL with simultaneous requests.
                await asyncio.gather(*(pulse(w, seq) for w in workers[:10]))
            finally:
                await cancel_polls(polls, sample.m)
            after_cancel = process_info()
            remote_cancel, _ = await exchange("plateau")
            await asyncio.sleep(9)
            gateway = await exchange("finish")
            cycles.append(
                {
                    "driver": dict(
                        sample.finish(), before=before, plateau=plateau, held=held, after_cancel=after_cancel
                    ),
                    "gateway": dict(
                        gateway,
                        before=remote_before,
                        plateau=remote_plateau,
                        held=remote_held,
                        after_cancel=remote_cancel,
                    ),
                }
            )
        # HTTPX can keep idle TLS transports after both cohorts have
        # completed. Close them before asking Uvicorn to drain the peer.
        await workers[0].client.aclose()
    finally:
        if peer.is_alive():
            local.send("stop")
        local.close()
        await asyncio.to_thread(peer.join, 15)
        if peer.is_alive():
            peer.terminate()
            peer.join()
    assert peer.exitcode == 0
    return {"cycles": cycles}


async def load(sample, workers, dispatch):
    """Upgrade one batch at a time via the protocol, then queue work for the new sessions."""
    from os import environ
    from unittest.mock import patch
    from uuid import uuid4

    from sau_worker import __version__
    from test_publish_api import video

    # Drop just the upgrade notice. Both Gateways share the presence namespace.
    by_machine = {w.installation["machineId"]: w for w in workers}
    for w in workers:
        await w.post(REPORT, {**w.last_report, "reportSequence": 2, "freeSlots": 0})
    new_sessions, delays = {}, []
    with (
        patch.dict(environ, GATEWAY_REDIS_CHANNEL="test:silent:" + uuid4().hex),
        live_gateway(tls=dispatch.tls, middleware=sample.m.middleware) as other,
    ):
        sample.attach(other.internal)
        sample.begin()
        status = (
            other.internal.post("/internal/releases", json={"revision": "b" * 40, "version": __version__})
            .raise_for_status()
            .json()
        )
        (first,) = status["batches"]
        target = by_machine[first["machineId"]]
        initial = await pulse(target, 1, version=2)
        assert not initial["upgradePending"]
        await asyncio.sleep(10.1)
        hints = await asyncio.gather(*(pulse(w, 2, version=2) for w in workers))
        assert [r["batchId"] for r in hints if r["upgradePending"]] == [first["batchId"]]
        missed = 1000 * (now() - sample.start)
    ready = "/session/release/progress"
    path = "/internal/releases/" + status["releaseId"]
    for _ in workers:
        (current,) = [b for b in status["batches"] if b["phase"] == "assigned"]
        # Initial public deadline, prior to renewals, minus the default 300 s.
        assigned = datetime.fromisoformat(current["validationDeadline"]).timestamp() - 300
        w = by_machine[current["machineId"]]
        pin = (await w.post("/session/release/discover", {**w.installation, "sessionId": w.session_id}))["assignment"]
        assert current["batchId"] == pin["batchId"]
        batch = {"machineId": current["machineId"], "batchId": pin["batchId"], "releaseId": pin["releaseId"]}
        for phase in ("draining", "staging", "switched"):
            assert (await w.post(ready, dict(batch, phase=phase)))["active"]
        sid = str(uuid4())
        await w.post(
            REPORT,
            {
                **w.last_report,
                "sessionId": sid,
                "reportSequence": 1,
                "installation": dict(w.installation, revision=pin["revision"], batchId=pin["batchId"]),
                "releaseCheckConfigured": False,
            },
        )
        assert (await w.post(ready, dict(batch, phase="ready", sessionId=sid)))["confirmed"]
        delays.append((time.time() - assigned) * 1000)
        new_sessions[w] = sid
        status = dispatch.api.internal.get(path).raise_for_status().json()
    upgrade = dict(
        sample.finish(),
        confirmed=len(delays),
        duplicates=len(delays) - len(new_sessions),
        online_ready=status["onlineReady"],
        missed_notice_ms=round(missed, 3),
        assignment_to_ready_ms=percentiles(delays),
        subsequent_ms=percentiles(delays[1:]),
    )
    sample.begin()
    times = {}
    for i in range(len(workers)):
        key = f"queued-{i}"
        times[key] = now()
        dispatch.api.internal.post(
            "/internal/occurrences", json=dict(video(key), profileId=f"node-{i}")
        ).raise_for_status()

    async def claim_worker(i, w):
        reply = await w.post(CLAIM, {"sessionId": new_sessions[w], "waitSeconds": 0, "acceptPreparation": True})
        if reply["task"]:
            key = reply["task"]["workflowId"]
            assert key == f"queued-{i}"
            return (now() - times[key]) * 1000
        status = dispatch.api.internal.get(f"/internal/occurrences/queued-{i}").raise_for_status().json()
        assert status["state"] == "timed_out"

    delays = await asyncio.gather(*(claim_worker(i, w) for i, w in enumerate(workers)))
    active = [d for d in delays if d is not None]
    backlog = dict(
        sample.finish(), claimed=len(active), expired=len(delays) - len(active), enqueue_to_claim_ms=percentiles(active)
    )
    return {"upgrade": upgrade, "backlog": backlog}


async def fault(sample, workers, dispatch, status):
    """Interrupt only this fixture's TLS sockets. No shared cache or pubsub mutation."""
    import sys
    from contextlib import redirect_stdout

    result = {}
    m = sample.m
    entry = dispatch.entry
    async with AsyncExitStack() as cleanup:
        for phase in ("timeout", "disconnect", "drain"):
            sample.begin()
            wait = 2 if phase == "timeout" else 30
            polls = [asyncio.create_task(w.claim(wait)) for w in workers]
            await m.wait_checks(len(workers))
            if phase == "disconnect":
                with redirect_stdout(sys.stderr):
                    await entry.disconnect()
            if phase == "drain":
                entry.loop.call_soon_threadsafe(dispatch.api.stopping.set)
            results = await asyncio.gather(*polls, return_exceptions=True)
            if phase == "disconnect":
                assert all(isinstance(r, httpx.TransportError) for r in results)
                entry.available = True
            else:
                assert all(r is None for r in results)
            await released(m)
            result[phase] = dict(sample.finish(), lost=sum(r is not None for r in results))
            # Separate retained keep-alive connections from active waiters.
            await asyncio.sleep(6)
            result[phase]["cooldown"] = process_info()
            # Idle TLS connections can outlive HTTP/1.1 activity. Model a
            # desktop process exiting, then reconnect with the same identity.
            await workers[0].client.aclose()
            await asyncio.sleep(0.5)
            result[phase]["closed"] = process_info()
            client = await cleanup.enter_async_context(
                httpx.AsyncClient(
                    verify=ssl.create_default_context(cafile=dispatch.tls[0]),
                    trust_env=False,
                    limits=httpx.Limits(
                        max_connections=len(workers) + 48,
                        max_keepalive_connections=len(workers) + 48,
                        keepalive_expiry=2,
                    ),
                )
            )
            sample.attach_worker(client)
            for worker in workers:
                worker.client = client
        result["recovery"] = await rebuild(sample, workers, dispatch, status)
    return result


async def rebuild(sample, workers, dispatch, status):
    from os import environ
    from threading import Event
    from unittest.mock import patch
    from uuid import uuid4

    from redis.asyncio import Redis

    # A cold namespace simulates cache loss in our private lab. Gate only
    # this process's new subscriber while it has real outstanding requests.
    tag = "test:cold:" + uuid4().hex
    restored = Event()
    original = Redis.pubsub

    @asynccontextmanager
    async def paused(client):
        while not restored.is_set():
            await asyncio.sleep(0.01)
        async with original(client) as stream:
            yield stream

    async def report(w):
        for _ in range(8):
            try:
                return await w.report()
            except httpx.HTTPStatusError as exc:
                assert exc.response.status_code == 503
                await asyncio.sleep(int(exc.response.headers["Retry-After"]))
        raise AssertionError("recovery stalled")

    with (
        patch.dict(
            environ,
            GATEWAY_PRESENCE_NAMESPACE=tag,
            GATEWAY_RELEASE_ONLINE_SECONDS="12",
            GATEWAY_SESSION_CACHE_PREFIX=tag + ":auth:",
        ),
        patch.object(Redis, "pubsub", paused),
        live_gateway(tls=dispatch.tls, middleware=sample.m.middleware) as restarted,
    ):
        sample.attach(restarted.internal)
        for w in workers:
            w.settings.gateway = str(restarted.public.base_url)
        sample.begin()
        polls = [asyncio.create_task(w.claim(30)) for w in workers]
        try:
            await sample.m.wait_checks(len(polls))
            reports = await asyncio.gather(*(report(w) for w in workers))
            until = now() - sample.start
            assert all(r["heartbeatEnabled"] for r in reports)
            early = status(restarted)
            assert not early["onlineReady"]
            await asyncio.sleep(max(0, sample.start + 6 - now()))
            restored.set()
            await asyncio.gather(*(pulse(w, 1, w.report_sequence) for w in workers))
            await asyncio.sleep(max(0, sample.start + 12.5 - now()))
            late = status(restarted)
            assert late["onlineReady"] and all(n["workerOnline"] for n in late["nodes"])
            assert all(not p.done() for p in polls)
        finally:
            restored.set()
            await cancel_polls(polls, sample.m)
        return dict(
            sample.finish(),
            reports=len(reports),
            status=early["presenceStatus"],
            ready=late["onlineReady"],
            restored_reports_s=round(until, 3),
        )
