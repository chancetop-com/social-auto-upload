"""Decision-time fences on signed HTTPS claims against a real, isolated DB."""
import asyncio
from datetime import datetime, timedelta

import psycopg
import pytest

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import session_report, video
from test_recovery import db_now, lookup
from test_targeted_dispatch import waiting


async def block_until_contended(db):
    until = asyncio.get_running_loop().time() + 3
    while not db.execute("""
        SELECT 1 FROM pg_stat_activity
        WHERE datname = current_database() AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
    """).fetchone():
        assert asyncio.get_running_loop().time() < until
        db.execute("SELECT pg_stat_clear_snapshot()")
        await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_preparation_expires_while_waiting_for_the_session_lock(dispatch, gateway_env):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    deadline = db_now(gateway_env) + timedelta(seconds=2)
    dispatch.api.internal.post("/internal/preparations", json=dict(
        task=video("preparation"), expiresAt=deadline.isoformat())).raise_for_status()
    with psycopg.connect(gateway_env) as queue, psycopg.connect(gateway_env) as session:
        # Let the normal claim commit first. Pause the offer, then make it
        # wait on a concurrent session transaction until after the cutoff.
        queue.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
        request = asyncio.create_task(worker.claim(0))
        await block_until_contended(queue)
        session.execute("SELECT 1 FROM desktop_session WHERE session_id = %s FOR UPDATE", (worker.session_id,))
        queue.commit()
        await block_until_contended(session)
        session.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM %s - clock_timestamp())))", (deadline,))
    assert await request is None


@pytest.mark.asyncio
async def test_concurrent_claim_uses_the_last_slot_before_preparation(dispatch, gateway_env):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    deadline = db_now(gateway_env) + timedelta(minutes=1)
    dispatch.api.internal.post("/internal/preparations", json=dict(
        task=video("cache"), expiresAt=deadline.isoformat())).raise_for_status()
    with psycopg.connect(gateway_env) as queue:
        queue.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
        request = asyncio.create_task(worker.claim(0))
        await block_until_contended(queue)
        dispatch.api.internal.post("/internal/occurrences", json=video("takes-slot")).raise_for_status()
        winner = await worker.claim(0)
        assert winner["workflowId"] == "takes-slot"
        # Older inventory can still advertise a free slot after this claim.
        await worker.report_session()
    assert await request is None
    await worker.post("/publish-task/profile-lease/complete",
                      {key: winner[key] for key in ("sessionId", "workflowId", "leaseGrantId")})
    assert (await worker.claim(0))["workflowId"] == "cache"


@pytest.fixture
def periodic(monkeypatch):
    monkeypatch.setenv("GATEWAY_HEALTHY_RECHECKS", "1")
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", ".25")


@pytest.mark.asyncio
async def test_idle_rechecks_do_not_keep_a_session_online(periodic, dispatch):
    worker = dispatch.worker("worker")
    await worker.report()
    api = dispatch.api.internal

    def last_contact():
        return api.get(f"/internal/sessions/{worker.session_id}").raise_for_status().json()["lastContactAt"]

    before = last_contact()
    metrics = dispatch.metrics
    metrics.reset()
    request = asyncio.create_task(worker.claim(1))
    await metrics.wait_checks(1)
    first = last_contact()
    assert first > before
    assert await request is None
    assert len(metrics.checks) >= 3
    assert last_contact() == first
    assert metrics.cost("/publish-task/claim")["writes"] == 0
    assert metrics.checked_out == 0
    assert await worker.claim(0) is None
    assert last_contact() > first


@pytest.fixture
def lease_watch(monkeypatch, dispatch_defaults):
    # No shared scan can run within this poll. Only a lease timer can help.
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "30")
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "3")


@pytest.mark.asyncio
async def test_scheduled_wake_respects_renewal_then_finds_next_occurrence(lease_watch, dispatch, gateway_env):
    holder = dispatch.worker("operator-approved")
    next_worker = dispatch.worker("operator-approved")
    other = dispatch.worker("other")
    await asyncio.gather(holder.report(), next_worker.report(), other.report())
    with live_gateway(tls=dispatch.tls) as publisher:
        publisher.internal.post("/internal/occurrences", json=video("first")).raise_for_status()
        first = await holder.claim(0)
        async with waiting(dispatch, next_worker.claim(25), other.claim(25)) as (poll, unrelated):
            deadline = db_now(gateway_env) + timedelta(seconds=10)
            task = dict(video("next"), claimDeadlineAt=deadline.isoformat())
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
            await dispatch.metrics.wait_checks(1)
            await asyncio.sleep(1.5)
            renewed = await holder.post("/publish-task/profile-lease/renew",
                                        {k: first[k] for k in ("sessionId", "workflowId", "leaseGrantId")})
            second = await asyncio.wait_for(poll, timeout=6)
            assert second["workflowId"] == "next"
            assert datetime.fromisoformat(second["claimedAt"].replace("Z", "+00:00")) >= (
                datetime.fromisoformat(renewed["expiresAt"].replace("Z", "+00:00")))
            assert second["leaseGrantId"] != first["leaseGrantId"]
            assert lookup(publisher, "first")["sessionId"] == holder.session_id
            assert dispatch.metrics.woken == {next_worker.session_id}
            assert not unrelated.done()


@pytest.fixture
def shared(monkeypatch, lease_watch):
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", ".4")


@pytest.mark.asyncio
async def test_shared_recheck_finds_short_silent_work_without_waking_idle_nodes(
        shared, dispatch, gateway_env, monkeypatch):
    workers = [dispatch.worker(key) for key in ("operator-approved", "cache", *[f"idle-{i}" for i in range(12)])]
    await asyncio.gather(*(worker.report() for worker in workers))
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, *(w.claim(25) for w in workers)) as polls:
            await asyncio.sleep(.95)
            assert not dispatch.metrics.checks
            assert dispatch.metrics.checked_out == 0
            deadline = (db_now(gateway_env) + timedelta(seconds=4)).isoformat()
            publisher.internal.post("/internal/occurrences", json=dict(
                video("publish"), claimDeadlineAt=deadline)).raise_for_status()
            publisher.internal.post("/internal/preparations", json=dict(
                task=dict(video("cache"), profileId="cache"), expiresAt=deadline)).raise_for_status()
            formal, preparation = await asyncio.wait_for(asyncio.gather(*polls[:2]), timeout=3)
            assert formal["workflowId"] == "publish"
            assert preparation["operation"] == "prepare" and preparation["workflowId"] == "cache"
            assert dispatch.metrics.woken == {w.session_id for w in workers[:2]}
            assert len(dispatch.metrics.checks) == 2


@pytest.mark.asyncio
async def test_silent_session_restoration_can_recover_an_urgent_offer(shared, dispatch, gateway_env, monkeypatch):
    worker = dispatch.worker("operator-approved")
    report = session_report(worker.session_id)
    await worker.post("/session/report", dict(report, providers=[], freeSlots=0))
    other = dispatch.worker("elsewhere")
    await other.report()
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, worker.claim(25), other.claim(25)) as (poll, unrelated):
            deadline = (db_now(gateway_env) + timedelta(seconds=5)).isoformat()
            dispatch.api.internal.post("/internal/preparations", json=dict(
                task=video("cache"), expiresAt=deadline)).raise_for_status()
            publisher.public.post("/session/report", json=report, auth=worker.settings.auth).raise_for_status()
            assert (await asyncio.wait_for(poll, timeout=3))["workflowId"] == "cache"
            assert dispatch.metrics.woken == {worker.session_id}
            assert not unrelated.done()


@pytest.mark.asyncio
async def test_shared_recovery_chooses_a_single_candidate_for_a_lost_route(shared, dispatch, monkeypatch, gateway_env):
    workers = [dispatch.worker("operator-approved") for _ in range(6)]
    for worker in workers:
        report = session_report(worker.session_id)
        await worker.post("/session/report", dict(report, providers=[]))
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, *(w.claim(25) for w in workers)) as polls:
            for worker in workers:
                publisher.public.post("/session/report", json=session_report(worker.session_id),
                                      auth=worker.settings.auth).raise_for_status()
            deadline = (db_now(gateway_env) + timedelta(seconds=5)).isoformat()
            publisher.internal.post("/internal/occurrences", json=dict(
                video("one"), claimDeadlineAt=deadline)).raise_for_status()
            done, _ = await asyncio.wait(polls, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == 1 and done.pop().result()["workflowId"] == "one"
            await asyncio.sleep(.15)
            assert len(dispatch.metrics.woken) == 1


@pytest.fixture
def one_scan(monkeypatch, shared):
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "2")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "30")


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True], ids=["unreachable", "stale-slots"])
async def test_one_shared_scan_can_reach_both_queues_behind_blocked_work(
        one_scan, dispatch, gateway_env, monkeypatch, blocked):
    workers = [dispatch.worker(key) for key in ("publish", "prepare", "idle")]
    if blocked:
        workers.append(dispatch.worker("busy"))
    await asyncio.gather(*(worker.report() for worker in workers))
    if blocked:
        occupied = dict(video("active"), profileId="busy")
        dispatch.api.internal.post("/internal/occurrences", json=occupied).raise_for_status()
        assert (await workers[-1].claim(0))["workflowId"] == "active"
        await workers[-1].report_session()  # Positive inventory despite the occupied database slot.
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        # Require delivery before a second scan, even with identical deadlines.
        deadline = (db_now(gateway_env) + timedelta(seconds=8)).isoformat()

        def enqueue(workflow, profile):
            task = dict(video(workflow), claimDeadlineAt=deadline, profileId=profile)
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
            prep = dict(task, workflowId="prep-" + workflow, profileId="prepare" if profile == "publish" else profile)
            publisher.internal.post("/internal/preparations", json=dict(task=prep, expiresAt=deadline)).raise_for_status()

        for i in range(128):
            enqueue(f"absent-{i}", "busy" if blocked else f"absent-{i}")
        async with waiting(dispatch, *(worker.claim(15) for worker in workers)) as polls:
            enqueue("z-work", "publish")
            publish, prepare = await asyncio.wait_for(asyncio.gather(*polls[:2]), timeout=3.5)
            assert publish["workflowId"] == "z-work"
            assert prepare["workflowId"] == "prep-z-work"
            assert dispatch.metrics.woken == {w.session_id for w in workers[:2]}


@pytest.mark.asyncio
async def test_full_indexed_waiter_cannot_mask_a_silently_restored_window(one_scan, dispatch, gateway_env, monkeypatch):
    busy = dispatch.worker("operator-approved,active")
    restored = dispatch.worker("operator-approved")
    await busy.report()
    dispatch.api.internal.post("/internal/occurrences", json=dict(video("active"), profileId="active")).raise_for_status()
    assert (await busy.claim(0))["workflowId"] == "active"
    await busy.report_session()
    report = session_report(restored.session_id)
    await restored.post("/session/report", dict(report, providers=[], freeSlots=0))
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, busy.claim(15), restored.claim(15)) as (_, poll):
            publisher.public.post("/session/report", json=report, auth=restored.settings.auth).raise_for_status()
            cutoff = (db_now(gateway_env) + timedelta(seconds=4)).isoformat()
            publisher.internal.post("/internal/occurrences", json=dict(video("urgent"), claimDeadlineAt=cutoff)
                                    ).raise_for_status()
            assert (await asyncio.wait_for(poll, timeout=3.5))["workflowId"] == "urgent"


@pytest.mark.asyncio
async def test_first_scan_prioritizes_unleased_work_over_128_distinct_held_profiles(
        one_scan, dispatch, gateway_env, monkeypatch):
    profiles = [f"held-{i}" for i in range(128)]
    owner = dispatch.worker(",".join(profiles), capacity=len(profiles))
    waiting_for_held = dispatch.worker(",".join(profiles))
    free = dispatch.worker("operator-approved")
    await asyncio.gather(owner.report(), waiting_for_held.report(), free.report())
    for key in profiles:
        dispatch.api.internal.post("/internal/occurrences", json=dict(video(key), profileId=key)).raise_for_status()
        assert (await owner.claim(0))["workflowId"] == key
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as publisher:
        cutoff = (db_now(gateway_env) + timedelta(seconds=8)).isoformat()
        for key in profiles:
            task = dict(video("again-" + key), profileId=key, claimDeadlineAt=cutoff)
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
        async with waiting(dispatch, waiting_for_held.claim(15), free.claim(15)) as (_, poll):
            publisher.internal.post("/internal/occurrences", json=dict(video("z-free"), claimDeadlineAt=cutoff)
                                    ).raise_for_status()
            assert (await asyncio.wait_for(poll, timeout=3.5))["workflowId"] == "z-free"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["publish", "prepare"])
async def test_retired_waiters_cannot_mask_a_live_route(one_scan, dispatch, gateway_env, monkeypatch, kind):
    workers = [dispatch.worker("operator-approved") for _ in range(3)]
    for worker in workers:
        await worker.report()
    # Suppress both retirement and enqueue notifications on the second Gateway.
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    with live_gateway(tls=dispatch.tls) as peer:
        async with waiting(dispatch, *(w.claim(25) for w in workers)) as polls:
            for worker in workers[:-1]:
                peer.internal.post(f"/internal/sessions/{worker.session_id}/revoke").raise_for_status()
            deadline = (db_now(gateway_env) + timedelta(seconds=4)).isoformat()
            if kind == "publish":
                peer.internal.post("/internal/occurrences", json=dict(
                    video("urgent"), claimDeadlineAt=deadline)).raise_for_status()
            else:
                peer.internal.post("/internal/preparations", json=dict(
                    task=video("urgent"), expiresAt=deadline)).raise_for_status()
            assert (await asyncio.wait_for(polls[-1], 3.5))["workflowId"] == "urgent"
            assert dispatch.metrics.woken == {workers[-1].session_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["publish", "prepare"])
async def test_only_slot_reopens_at_lease_expiry_inside_a_poll(lease_watch, dispatch, gateway_env, kind):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    api = dispatch.api.internal
    api.post("/internal/occurrences", json=video("held")).raise_for_status()
    held = await worker.claim(0)
    # A full inventory after a lost claim advertises capacity. The database
    # still holds the original command until its authoritative lease expires.
    await worker.report_session()
    async with waiting(dispatch, worker.claim(25)) as (poll,):
        deadline = (db_now(gateway_env) + timedelta(seconds=6)).isoformat()
        if kind == "publish":
            api.post("/internal/occurrences", json=dict(video("next"), claimDeadlineAt=deadline)).raise_for_status()
        else:
            api.post("/internal/preparations", json=dict(task=video("next"), expiresAt=deadline)).raise_for_status()
        record = await asyncio.wait_for(poll, 5)
        assert record["workflowId"] == "next"
        assert db_now(gateway_env) >= datetime.fromisoformat(held["leaseExpiresAt"].replace("Z", "+00:00"))
        assert lookup(dispatch.api, "held")["state"] == "claimed"
