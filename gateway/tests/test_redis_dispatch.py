"""Exercise Redis loss and recovery over signed, local HTTPS long polls."""
import asyncio
from contextlib import asynccontextmanager
import logging
import os
import random
import threading
import time
from uuid import uuid4

import pytest
import redis
from redis.asyncio import Redis

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import session_report, video
from test_targeted_dispatch import observe, waiting


@pytest.fixture
def fast_interval(monkeypatch, dispatch_defaults):
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", ".2")


@pytest.fixture
def periodic_fallback(monkeypatch, fast_interval):
    monkeypatch.setenv("GATEWAY_HEALTHY_RECHECKS", "1")


@pytest.mark.asyncio
async def test_nonurgent_silent_work_waits_for_next_poll_by_default(fast_interval, dispatch, monkeypatch):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    # A local-only publisher commits with no Redis message. Subscription stays healthy.
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, worker.claim(1)) as (poll,):
            publisher.internal.post("/internal/occurrences", json=video("silent")).raise_for_status()
            assert await poll is None
            assert dispatch.metrics.checks == []
        assert (await worker.claim(0))["workflowId"] == "silent"


@pytest.mark.asyncio
async def test_explicit_per_request_fallback_finds_nonurgent_silent_work(periodic_fallback, dispatch, monkeypatch):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, worker.claim(5)) as (poll,):
            publisher.internal.post("/internal/occurrences", json=video("guarded")).raise_for_status()
            assert (await asyncio.wait_for(poll, timeout=2))["workflowId"] == "guarded"
            assert not dispatch.metrics.woken


@pytest.mark.asyncio
async def test_local_mode_wakes_locally_and_checks_backlog_without_connecting(fast_interval, dispatch, monkeypatch):
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    monkeypatch.delenv("GATEWAY_REDIS_CHANNEL")
    attempts = []
    monkeypatch.setattr(Redis, "pubsub", lambda client: attempts.append(client))
    with live_gateway(tls=dispatch.tls) as local:
        worker = dispatch.worker("local")
        other = dispatch.worker("operator-approved")
        for node in (worker, other):
            node.settings.gateway = str(local.public.base_url)
            await node.report()
        async with waiting(dispatch, worker.claim(1), other.claim(1)) as (poll, idle):
            dispatch.api.internal.post("/internal/occurrences", json=video("backlog")).raise_for_status()
            task = dict(video("here"), profileId="local")
            local.internal.post("/internal/occurrences", json=task).raise_for_status()
            assert (await poll)["workflowId"] == "here"
            assert await idle is None
            assert len(dispatch.metrics.checks) == 1
        assert (await other.claim(0))["workflowId"] == "backlog"
        assert not attempts
        await dispatch.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("fraction", [0, .5, 1])
async def test_listener_backoff_resets_only_on_ack(monkeypatch, gateway_env, fraction):
    from sau_gateway.app import create_apps

    # Control only Redis I/O, time and random draws. A successful subscribe
    # command with a broken stream is still a failure until Redis confirms it.
    attempts = []
    now = 0
    start = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: start + now)
    monkeypatch.setattr(random, "uniform", lambda lo, hi: lo + (hi - lo) * fraction)
    monkeypatch.setenv("GATEWAY_REDIS_URL", "redis://127.0.0.1:1")
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", "postiz:test:retry")

    class Subscription:
        async def subscribe(self, channel):
            attempts.append(now)
            if len(attempts) > 9:
                await asyncio.Future()

        async def listen(self):
            if len(attempts) == 9:
                yield {"type": "subscribe"}
            if len(attempts) % 2:
                raise OSError("Redis disconnected")
            # Even attempts end cleanly without an acknowledgement.

    @asynccontextmanager
    async def offline(client):
        yield Subscription()

    monkeypatch.setattr(Redis, "pubsub", offline)
    public, _ = create_apps(asyncio.Event())
    async with public.router.lifespan_context(public):
        for tick in range(308):
            now = tick / 2
            # Let all zero-delay retries settle before advancing virtual time.
            for _ in range(24):
                await asyncio.sleep(0)
    assert attempts == [n * fraction for n in (0, 1, 3, 7, 15, 31, 61, 91, 121, 122)]


@asynccontextmanager
async def subscriber(dispatch, monkeypatch):
    """Kill just the tagged subscriber. Pause its retries at the Redis boundary."""
    tag = uuid4().hex
    url = os.environ["GATEWAY_TEST_REDIS_URL"]
    monkeypatch.setenv("GATEWAY_REDIS_URL", url + ("&" if "?" in url else "?") + "client_name=" + tag)
    channel = os.environ["GATEWAY_REDIS_CHANNEL"]
    with redis.Redis.from_url(url) as control, live_gateway(tls=dispatch.tls) as subscriber_api:
        until = time.monotonic() + 3
        while control.pubsub_numsub(channel)[0][1] != 2:
            assert time.monotonic() < until
            await asyncio.sleep(.01)
        connection, = [c["id"] for c in control.client_list("pubsub") if c["name"] == tag]
        reconnect = threading.Event()
        pubsub = Redis.pubsub

        @asynccontextmanager
        async def paused(client):
            while not reconnect.is_set():
                await asyncio.sleep(.01)
            async with pubsub(client) as stream:
                yield stream

        def disconnect():
            monkeypatch.setattr(Redis, "pubsub", paused)
            assert control.client_kill_filter(_id=connection) == 1

        def claim(worker, seconds=15):
            worker.settings.gateway = str(subscriber_api.public.base_url)
            return worker.claim(seconds)

        try:
            yield claim, disconnect, reconnect
        finally:
            reconnect.set()
            await dispatch.client.aclose()


@pytest.mark.asyncio
async def test_open_and_new_polls_find_work_during_outage_despite_stale_routes(fast_interval, dispatch, monkeypatch):
    stale = dispatch.worker("operator-approved")
    report = session_report(stale.session_id)
    await stale.post("/session/report", dict(report, providers=[], freeSlots=0))
    late = dispatch.worker("late")
    await late.report()
    publisher = dispatch.api
    async with subscriber(dispatch, monkeypatch) as (claim, disconnect, _):
        async with waiting(dispatch, claim(stale)) as (existing,):
            publisher.internal.post("/internal/occurrences", json=video("before")).raise_for_status()
            disconnect()
            # Both the capacity update and subsequent enqueue miss the subscriber.
            publisher.public.post("/session/report", json=report, auth=stale.settings.auth).raise_for_status()
            assert (await asyncio.wait_for(existing, timeout=3))["workflowId"] == "before"
        # During an outage the next check can already be in flight. Count this
        # worker's initial check and two retries without resetting the pool metrics.
        poll = asyncio.create_task(claim(late))
        try:
            await dispatch.metrics.wait_checks(3, timeout=3, session=late.session_id)
            task = dict(video("during"), profileId="late")
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
            assert (await asyncio.wait_for(poll, timeout=3))["workflowId"] == "during"
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)


@pytest.fixture
def check_times():
    times = []

    class Observation(logging.Handler):
        def emit(self, record):
            times.append((record.created, str(record.claim_session)))

    logger = logging.getLogger("sau_gateway.claim")
    handler = Observation()
    logger.addHandler(handler)
    try:
        yield times
    finally:
        logger.removeHandler(handler)


@pytest.mark.asyncio
async def test_resubscribe_batches_catch_up_then_stops_degraded_checks(
        fast_interval, dispatch, monkeypatch, check_times, caplog):
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "2.5")
    # Make sure recovery precedes the first degraded check.
    monkeypatch.setattr(random, "uniform", lambda lo, hi: hi)
    workers = [dispatch.worker(f"idle-{i}") for i in range(12)]
    await asyncio.gather(*(w.report() for w in workers))
    stale = dispatch.worker("operator-approved")
    report = session_report(stale.session_id)
    await stale.post("/session/report", dict(report, providers=[], freeSlots=0))
    publisher = dispatch.api
    async with subscriber(dispatch, monkeypatch) as (claim, disconnect, reconnect):
        started = time.monotonic()
        async with waiting(dispatch, claim(stale, 4), *(claim(w, 4) for w in workers)) as polls:
            check_times.clear()
            caplog.clear()
            caplog.set_level(logging.INFO, logger="sau_gateway.wakeups")
            disconnect()
            publisher.public.post("/session/report", json=report, auth=stale.settings.auth).raise_for_status()
            with observe() as (_, _, messages):
                publisher.internal.post("/internal/occurrences", json=video("missed")).raise_for_status()
                missed = messages.get_message(timeout=2)["data"]
            reconnect.set()
            assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == "missed"
            assert await asyncio.wait_for(asyncio.gather(*polls[1:]), timeout=3.5) == [None] * len(workers)
            assert time.monotonic() - started < 5.5
            assert sorted(s for _, s in check_times) == sorted(w.session_id for w in [stale, *workers])
            assert check_times[-1][0] - check_times[0][0] > .2
            recovery, = [r for r in caplog.records if hasattr(r, "degraded_seconds")]
            assert recovery.degraded_seconds >= 1
            assert recovery.catch_up_waiters == len(polls)
            print(f"Degraded {recovery.degraded_seconds:.3f}s, catch-up ms from acknowledgement",
                  [round((at - recovery.created) * 1000) for at, _ in check_times])
        with observe() as (client, channel, _):
            async with waiting(dispatch, claim(workers[0])) as (poll,):
                for _ in range(5):
                    client.publish(channel, missed)
                task = dict(video("after"), profileId="idle-0")
                publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
                assert (await asyncio.wait_for(poll, timeout=2))["workflowId"] == "after"
            assert await claim(stale, 0) is None
            record = publisher.internal.get("/internal/occurrences/missed").raise_for_status().json()
            assert record["state"] == "claimed" and record["sessionId"] == stale.session_id


@pytest.mark.asyncio
async def test_degraded_polls_stagger_then_repeat_every_five_seconds_without_a_notice(
        dispatch_defaults, dispatch, monkeypatch, check_times):
    workers = [dispatch.worker(f"idle-{i}") for i in range(12)]
    await asyncio.gather(*(w.report() for w in workers))
    async with subscriber(dispatch, monkeypatch) as (claim, disconnect, _):
        async with waiting(dispatch, *(claim(w) for w in workers)):
            check_times.clear()
            start = time.time()
            disconnect()
            await dispatch.metrics.wait_checks(2 * len(workers), timeout=12)
            per_session = [[at - start for at, session in check_times if session == w.session_id]
                           for w in workers]
            first = sorted(times[0] for times in per_session)
            periods = [times[1] - times[0] for times in per_session]
            print(f"First wave {first[0]:.3f}..{first[-1]:.3f}s, periods {min(periods):.3f}..{max(periods):.3f}s")
            assert first[-1] - first[0] > 1
            assert all(4 < period < 6 for period in periods)
            assert not dispatch.metrics.woken
