"""Upgrade hints at the signed desktop boundary, including cross-Gateway delivery."""
import asyncio
from contextlib import nullcontext
import json
import threading
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import Engine, event

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_presence import pulse, report
from test_publish_api import postiz, video
from test_release_schedule import register
from test_releases import manifest
from test_targeted_dispatch import observe, offer, waiting


async def claim(worker, seconds=0):
    return await worker.post("/publish-task/claim", {
        "sessionId": worker.session_id, "waitSeconds": seconds, "acceptPreparation": True,
    })


def hint(batch):
    return {"task": None, "upgradePending": True, "batchId": batch["batchId"]}


@pytest.mark.asyncio
async def test_assignment_before_poll_blocks_both_queues_and_returns_batch(dispatch):
    worker = dispatch.worker("operator-approved")
    await worker.post("/session/report", report(worker))
    batch, = register(dispatch.api, manifest())["batches"]
    api = dispatch.api.internal
    api.post("/internal/preparations", json=offer("cache")).raise_for_status()
    api.post("/internal/occurrences", json=video("publish")).raise_for_status()
    assert await claim(worker) == hint(batch)
    other = dispatch.worker("operator-approved")
    await other.post("/session/report", report(other, capacity=2, freeSlots=2))
    assert (await claim(other))["task"]["workflowId"] == "publish"
    assert (await claim(other))["task"]["workflowId"] == "cache"


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_assignment_ends_only_the_bound_poll(dispatch, remote):
    idle, busy = dispatch.worker("idle"), dispatch.worker("busy")
    await idle.post("/session/report", report(idle))
    await busy.post("/session/report", report(busy, freeSlots=0))
    with live_gateway(tls=dispatch.tls) if remote else nullcontext(dispatch.api) as publisher:
        async with waiting(dispatch, claim(idle, 10), claim(busy, 10)) as (target, unrelated):
            with observe() as (_, _, messages):
                batch, = register(publisher, manifest())["batches"]
                assert await asyncio.wait_for(target, 2) == hint(batch)
                event = json.loads(messages.get_message(timeout=2)["data"])
                assert UUID(event["id"]) and event["sequence"] > 0
                assert event["machineId"] == idle.installation["machineId"]
                assert event["sessionId"] == idle.session_id
                assert event["batchId"] == batch["batchId"]
            assert not unrelated.done()
            assert busy.session_id not in dispatch.metrics.woken


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [False, True])
async def test_assignment_during_preparation_lookup_wins_even_on_zero_wait(
        dispatch, gateway_env, monkeypatch, silent):
    worker = dispatch.worker("operator-approved")
    await worker.post("/session/report", report(worker))
    if silent:
        # Leave work in the queue so the final admission check needs the hint
        # even when the notification transport drops the event.
        dispatch.api.internal.post("/internal/preparations", json=offer("cache")).raise_for_status()
        monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", "postiz:silent:" + uuid4().hex)
    with live_gateway(tls=dispatch.tls) as publisher:
        with psycopg.connect(gateway_env) as lock:
            lock.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
            poll = asyncio.create_task(claim(worker))
            until = asyncio.get_running_loop().time() + 3
            while not lock.execute("""
                SELECT 1 FROM pg_locks
                WHERE relation = 'media_preparation'::regclass AND NOT granted
            """).fetchone():
                assert asyncio.get_running_loop().time() < until
                await asyncio.sleep(.01)
            batch, = register(publisher, manifest())["batches"]
            if not silent:
                await asyncio.sleep(.1)  # Deliver the notice before the blocked SELECT can finish.
        assert await asyncio.wait_for(poll, 2) == hint(batch)


@pytest.mark.asyncio
async def test_busy_worker_finds_missed_assignment_by_shared_expired_summary(dispatch, monkeypatch):
    nodes = [dispatch.worker("busy") for _ in range(5)]
    for node in nodes:
        await node.post("/session/report", report(node, freeSlots=0))
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", "postiz:silent:" + uuid4().hex)
    with live_gateway(tls=dispatch.tls) as silent:
        batch, = register(silent, manifest())["batches"]
    target, = [w for w in nodes if w.installation["machineId"] == batch["machineId"]]
    assert not (await target.post("/session/heartbeat", pulse(target)))["upgradePending"]
    dispatch.metrics.reset()
    await asyncio.sleep(10.05)
    assert dispatch.metrics.peak == 0  # No polling, even after the summary expires.
    replies = await asyncio.gather(*(w.post("/session/heartbeat", pulse(w, 2)) for w in nodes))
    assert [(w, r["batchId"]) for w, r in zip(nodes, replies) if r["upgradePending"]] == [(target, batch["batchId"])]
    assert dispatch.metrics.cost("/session/heartbeat")["sql"] == 1
    full = await target.post("/session/report", report(target, 2, freeSlots=0))
    assert full["upgradePending"] and full["batchId"] == batch["batchId"]


@pytest.fixture
def summary_clock(monkeypatch):
    from time import monotonic
    now = monotonic()

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr("sau_gateway.release_hints.monotonic", lambda: now)
    return advance


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["heartbeat", "claim"])
async def test_request_recovers_registration_interrupted_after_commit(dispatch, summary_clock, monkeypatch, path):
    worker = dispatch.worker("bound")
    await worker.post("/session/report", report(worker))
    commit = psycopg.Connection.commit

    def interrupted(db):
        commit(db)
        if dispatch.metrics.route.get() == "/internal/releases":
            raise psycopg.OperationalError("lost connection after commit")

    with live_gateway(tls=dispatch.tls, middleware=dispatch.metrics.middleware) as publisher:
        with monkeypatch.context() as fault:
            fault.setattr(psycopg.Connection, "commit", interrupted)
            response = publisher.internal.post("/internal/releases", json=manifest())
            assert response.status_code == 503 and response.headers["Retry-After"] == "1"
    summary_clock(10)
    reply = (await worker.post("/session/heartbeat", pulse(worker)) if path == "heartbeat" else await claim(worker))
    assert reply.get("upgradePending")
    discovered = await worker.post("/session/release/discover", {
        **worker.installation, "sessionId": worker.session_id,
    })
    assert reply["batchId"] == discovered["assignment"]["batchId"]


@pytest.mark.asyncio
async def test_resubscribing_gateway_republishes_a_silent_assignment(dispatch, monkeypatch):
    from test_redis_dispatch import subscriber

    worker = dispatch.worker("installed")
    await worker.post("/session/report", report(worker))
    async with subscriber(dispatch, monkeypatch) as (_, disconnect, reconnect):
        async with waiting(dispatch, claim(worker, 10)) as (poll,):
            disconnect()
            with monkeypatch.context() as isolated:
                isolated.setenv("GATEWAY_REDIS_CHANNEL", "postiz:silent:" + uuid4().hex)
                with live_gateway(tls=dispatch.tls) as offline:
                    batch, = register(offline, manifest())["batches"]
            assert not poll.done()
            reconnect.set()
            assert await asyncio.wait_for(poll, 3) == hint(batch)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_commit_during_refresh_supersedes_an_old_result_or_failure(dispatch, summary_clock, failed):
    worker = dispatch.worker("busy")
    await worker.post("/session/report", report(worker, freeSlots=0))
    summary_clock(10)
    queried = threading.Event()
    resume = threading.Event()

    def stall_result(*args):
        if dispatch.metrics.route.get() == "/session/heartbeat" and not queried.is_set():
            queried.set()
            assert resume.wait(4)
            if failed:
                raise psycopg.OperationalError("lost old snapshot")

    event.listen(Engine, "after_cursor_execute", stall_result)
    try:
        pulse_request = asyncio.create_task(worker.post("/session/heartbeat", pulse(worker)))
        try:
            assert await asyncio.to_thread(queried.wait, 3)
            batch, = register(dispatch.api, manifest())["batches"]
        finally:
            resume.set()
        reply = await asyncio.wait_for(pulse_request, 2)
        assert reply["upgradePending"] and reply["batchId"] == batch["batchId"]
    finally:
        event.remove(Engine, "after_cursor_execute", stall_result)


@pytest.mark.asyncio
async def test_failed_refresh_backs_off_but_does_not_cache_an_empty_schedule(dispatch, summary_clock, monkeypatch):
    worker = dispatch.worker("busy")
    await worker.post("/session/report", report(worker, freeSlots=0))
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", "postiz:silent:" + uuid4().hex)
    with live_gateway(tls=dispatch.tls) as silent:
        batch, = register(silent, manifest())["batches"]
    summary_clock(10)

    def offline(*args):
        if dispatch.metrics.route.get() == "/session/heartbeat":
            raise psycopg.OperationalError("summary unavailable")

    event.listen(Engine, "after_cursor_execute", offline)
    try:
        reply = await worker.post("/session/heartbeat", pulse(worker))
        assert reply["heartbeatSeq"] == 1 and "batchId" not in reply
    finally:
        event.remove(Engine, "after_cursor_execute", offline)
    dispatch.metrics.reset()
    await worker.post("/session/heartbeat", pulse(worker, 2))
    assert dispatch.metrics.cost("/session/heartbeat")["transactions"] == 0
    summary_clock(1)
    reply = await worker.post("/session/heartbeat", pulse(worker, 3))
    assert reply["upgradePending"] and reply["batchId"] == batch["batchId"]


@pytest.mark.asyncio
async def test_shared_recovery_on_a_peer_reaches_a_silently_missed_poll(dispatch, summary_clock, monkeypatch):
    target, bystander = dispatch.worker("idle"), dispatch.worker("busy")
    with live_gateway(tls=dispatch.tls) as peer:
        auth = bystander.settings.auth
        await target.post("/session/report", report(target))
        peer.public.post("/session/report", auth=auth, json=report(bystander, freeSlots=0)).raise_for_status()
        async with waiting(dispatch, claim(target, 10)) as (poll,):
            monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", "postiz:silent:" + uuid4().hex)
            with live_gateway(tls=dispatch.tls) as silent:
                batch, = register(silent, manifest())["batches"]
            assert not poll.done()
            summary_clock(10)
            reply = peer.public.post("/session/heartbeat", auth=auth, json=pulse(bystander)).raise_for_status().json()
            assert not reply["upgradePending"] and "batchId" not in reply
            assert await asyncio.wait_for(poll, 2) == hint(batch)


@pytest.mark.asyncio
async def test_replayed_and_reordered_events_cannot_restore_a_retired_batch(dispatch):
    worker = dispatch.worker("idle")
    await worker.post("/session/report", report(worker))
    with observe() as (client, channel, messages):
        release = register(dispatch.api, manifest())
        first, = release["batches"]
        original = json.loads(messages.get_message(timeout=2)["data"])
        assert original["batchId"] == first["batchId"]
        assert (await worker.post("/session/heartbeat", pulse(worker)))["batchId"] == first["batchId"]
        await worker.post("/session/release/progress", {
            "machineId": worker.installation["machineId"], "phase": "defect", "reason": "failed staging",
            "batchId": first["batchId"], "releaseId": release["releaseId"],
        })
        retired = json.loads(messages.get_message(timeout=2)["data"])
        assert retired["sequence"] > original["sequence"]
        reply = await worker.post("/session/heartbeat", pulse(worker, 2))
        assert not reply["upgradePending"] and "batchId" not in reply
        async with waiting(dispatch, claim(worker, 10)) as (poll,):
            for notice in [original, retired, dict(original, id=str(uuid4()))] * 3:
                client.publish(channel, json.dumps(notice))
            await asyncio.sleep(.1)
            assert not poll.done() and not dispatch.metrics.woken
            next_batch, = register(dispatch.api, manifest("2" * 40))["batches"]
            assert await asyncio.wait_for(poll, 2) == hint(next_batch)


@pytest.mark.asyncio
async def test_claim_committed_before_assignment_keeps_lease_start_and_receipt(dispatch, postiz, monkeypatch):
    worker = dispatch.worker("operator-approved")
    await worker.post("/session/report", report(worker))
    task = video("claimed-first")
    postiz[1]["task"] = task
    committed = threading.Event()
    deliver = threading.Event()
    commit = psycopg.Connection.commit

    def delayed(db):
        commit(db)
        if dispatch.metrics.route.get() == "/publish-task/claim":
            committed.set()
            assert deliver.wait(4)

    async with waiting(dispatch, claim(worker, 10)) as (poll,):
        with monkeypatch.context() as fault:
            fault.setattr(psycopg.Connection, "commit", delayed)
            try:
                dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
                assert await asyncio.to_thread(committed.wait, 3)
                batch, = register(dispatch.api, manifest())["batches"]
            finally:
                deliver.set()
        grant = (await asyncio.wait_for(poll, 2))["task"]
        assert grant["task"] == task
    assert await claim(worker) == hint(batch)
    ref = {"sessionId": worker.session_id, "workflowId": task["workflowId"]}
    lease = {**ref, "leaseGrantId": grant["leaseGrantId"]}
    await worker.post("/publish-task/profile-lease/renew", lease)
    assert await worker.post("/publish-task/start", {**ref, "preparedMedia": task["media"]}) == {"task": task}
    receipt = {"outcome": "published", "cliInvoked": True, "exitCode": 0}
    result = await worker.post("/publish-task/result", {**ref, "receipt": receipt})
    assert result["state"] == "succeeded"
    await worker.post("/publish-task/profile-lease/complete", lease)


@pytest.mark.asyncio
async def test_peer_owns_expiry_after_sender_exits_even_without_worker_traffic(dispatch, monkeypatch):
    from datetime import datetime
    import time

    from gateway_fixture import MACHINES
    from test_release_presence import status
    from test_releases import poll

    monkeypatch.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "2")
    with live_gateway(tls=dispatch.tls) as publisher:
        for machine in MACHINES[:2]:
            assert poll(publisher, machine)["assignment"] is None
        with observe() as (_, _, messages):
            release = register(publisher, manifest())
            batch, = release["batches"]
            event = json.loads(messages.get_message(timeout=2)["data"])
            assert event["batchId"] == batch["batchId"] and "sessionId" not in event
    deadline = datetime.fromisoformat(batch["validationDeadline"]).timestamp()
    await asyncio.sleep(max(0, deadline - time.time() + .5))
    expired, assigned = status(dispatch.api, release)["batches"]
    assert expired["phase"] == "expired" and assigned["phase"] == "assigned"
    assert assigned["machineId"] != expired["machineId"]
    assert assigned["replacementFor"] == expired["batchId"]
