"""Directed claim wake-ups over signed HTTPS and an isolated Redis channel."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from uuid import UUID, uuid4

import psycopg
import pytest
import redis

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import session_report, video


@pytest.fixture
def targeted(monkeypatch):
    monkeypatch.setenv("GATEWAY_TARGETED_WAKEUPS", "1")
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "30")


@contextmanager
def observe():
    channel = os.environ["GATEWAY_REDIS_CHANNEL"]
    with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as client, client.pubsub() as messages:
        messages.subscribe(channel)
        assert messages.get_message(timeout=2)["type"] == "subscribe"
        yield client, channel, messages


@pytest.mark.asyncio
async def test_publish_notice_contains_only_routing_fields(targeted, dispatch):
    task = video("never-send-this")
    with observe() as (_, _, messages):
        dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
        notice = json.loads(messages.get_message(timeout=2)["data"])
        assert UUID(notice.pop("id"))
        assert notice == {
            "kind": "task", "provider": "local-chrome", "profileId": "operator-approved",
            "platform": "tiktok", "action": "upload-video",
        }


@asynccontextmanager
async def waiting(dispatch, *claims):
    metrics = dispatch.metrics
    metrics.reset()
    polls = [asyncio.create_task(claim) for claim in claims]
    try:
        await metrics.wait_checks(len(polls))
        metrics.reset()
        yield polls
    finally:
        for poll in polls:
            poll.cancel()
        await asyncio.gather(*polls, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_only_the_eligible_worker_rechecks_on_publish(targeted, dispatch, remote):
    worker = dispatch.worker("operator-approved")
    other = dispatch.worker("unrelated")
    await asyncio.gather(worker.report(), other.report())
    workers = [worker, other]
    for changes in (
        {"freeSlots": 0},
        {"preparedStarts": False},
        {"capabilities": [{"platform": "tiktok", "action": "upload-note"}]},
        {"capabilities": [{"platform": "instagram", "action": "upload-video"}]},
        {"providers": [{"provider": "local-chrome", "available": False,
                        "profiles": [{"profileId": "operator-approved", "name": "offline"}]}]},
        {"providers": [{"provider": "adspower", "available": True,
                        "profiles": [{"profileId": "operator-approved", "name": "other"}]}]},
    ):
        candidate = dispatch.worker("operator-approved")
        await candidate.post("/session/report", {**session_report(candidate.session_id), **changes})
        workers.append(candidate)

    with live_gateway(tls=dispatch.tls) if remote else nullcontext(dispatch.api) as publisher:
        async with waiting(dispatch, *(w.claim(15) for w in workers)) as polls:
            publisher.internal.post("/internal/occurrences", json=video("single")).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == "single"
            await asyncio.sleep(.15)  # Allow Redis echo and any unrelated work to settle.
            assert dispatch.metrics.woken == {worker.session_id}
            assert len(dispatch.metrics.checks) == 1
            assert not any(poll.done() for poll in polls[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_regular_check_does_not_require_prepared_starts(targeted, dispatch, remote):
    checker = dispatch.worker("operator-approved")
    await checker.post("/session/report", session_report(checker.session_id, actions=("check",), prepared=False))
    unrelated = dispatch.worker("different")
    await unrelated.report()
    task = {"workflowId": "check", "provider": "local-chrome", "profileId": "operator-approved",
            "platform": "tiktok", "action": "check", "requiredCapability": "tiktok.check"}
    with live_gateway(tls=dispatch.tls) if remote else nullcontext(dispatch.api) as publisher:
        async with waiting(dispatch, checker.claim(15), unrelated.claim(15)) as polls:
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=3))["task"] == task
            assert dispatch.metrics.woken == {checker.session_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_self_check_routes_only_to_the_named_session_even_without_inventory(targeted, dispatch, remote):
    checker = dispatch.worker("other", self_check=True)
    bystander = dispatch.worker("same")
    await asyncio.gather(checker.report(), bystander.report())
    target = {"provider": "local-chrome", "profileId": "same", "platform": "tiktok"}
    with live_gateway(tls=dispatch.tls) if remote else nullcontext(dispatch.api) as publisher:
        async with waiting(dispatch, checker.claim(5), bystander.claim(15)) as polls:
            with observe() as (_, _, messages):
                queued = publisher.public.post(f"/session/{checker.session_id}/self-check", json=target,
                                               auth=checker.settings.auth).raise_for_status().json()
                notice = json.loads(messages.get_message(timeout=2)["data"])
                assert notice["sessionId"] == checker.session_id
            assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == queued["workflowId"]
            assert dispatch.metrics.woken == {checker.session_id}
            assert not polls[1].done()


def offer(workflow):
    return {"task": video(workflow), "expiresAt": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()}


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_preparation_requires_explicit_opt_in_on_the_request(targeted, dispatch, remote):
    accepting = dispatch.worker("operator-approved")
    legacy = dispatch.worker("operator-approved")
    await asyncio.gather(accepting.report(), legacy.report())
    legacy_claim = legacy.post("/publish-task/claim", {"sessionId": legacy.session_id, "waitSeconds": 15})
    with live_gateway(tls=dispatch.tls) if remote else nullcontext(dispatch.api) as publisher:
        async with waiting(dispatch, accepting.claim(15), legacy_claim) as polls:
            with observe() as (_, _, messages):
                data = offer("cache")
                publisher.internal.post("/internal/preparations", json=data).raise_for_status()
                assert json.loads(messages.get_message(timeout=2)["data"])["kind"] == "preparation"
            assert (await asyncio.wait_for(polls[0], timeout=3)) == {
                "operation": "prepare", "workflowId": "cache", "task": data["task"]}
            await asyncio.sleep(.15)
            assert dispatch.metrics.woken == {accepting.session_id}
            assert not polls[1].done()


@pytest.mark.asyncio
async def test_replayed_events_are_deduplicated_but_unseen_and_legacy_events_still_wake(targeted, dispatch):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    with observe() as (client, channel, messages):
        # An already delivered event can be replayed after the request is replaced.
        dispatch.api.internal.post("/internal/occurrences", json=video("retired")).raise_for_status()
        delivered = messages.get_message(timeout=2)["data"]
        dispatch.api.internal.post("/internal/occurrences/revoke", json={
            "workflowId": "retired", "organizationId": "org", "postId": "post"}).raise_for_status()
        earlier, later = [json.dumps({**json.loads(delivered), "id": str(uuid4())}) for _ in range(2)]
        async with waiting(dispatch, worker.claim(15)):
            for index, fresh in enumerate((later, earlier, "ready"), start=1):
                client.publish(channel, fresh)
                await dispatch.metrics.wait_checks(index, timeout=3)
                for old in [delivered, later] * 10:
                    client.publish(channel, old)
                await asyncio.sleep(.1)
                assert len(dispatch.metrics.checks) == index
            assert dispatch.metrics.woken == {worker.session_id}


@pytest.mark.asyncio
async def test_timeout_returns_empty_without_a_second_query(targeted, dispatch):
    worker = dispatch.worker("unrelated")
    await worker.report()
    assert await worker.claim(1) is None
    assert len(dispatch.metrics.checks) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", [False, True])
async def test_replay_with_a_changed_target_does_not_notify_uncommitted_work(targeted, dispatch, preparation):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    path = "/internal/preparations" if preparation else "/internal/occurrences"
    task = video("same-workflow")

    def enqueue(item):
        body = {**offer("same-workflow"), "task": item} if preparation else item
        dispatch.api.internal.post(path, json=body).raise_for_status()

    enqueue(dict(task, profileId="original"))
    async with waiting(dispatch, worker.claim(15)):
        with observe() as (_, _, messages):
            enqueue(task)
            assert messages.get_message(timeout=.15) is None
            assert not dispatch.metrics.checks


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False], ids=["entrance", "later-recheck"])
async def test_work_arriving_during_a_check_survives_the_empty_result(targeted, dispatch, gateway_env, first):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    metrics = dispatch.metrics
    with live_gateway(tls=dispatch.tls) as publisher, observe() as (client, channel, messages):
        poll = asyncio.create_task(worker.claim(15))
        try:
            if not first:
                await metrics.wait_checks(1)
            # Hold the empty preparation lookup after the formal query returned.
            with psycopg.connect(gateway_env) as lock:
                lock.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
                if not first:
                    client.publish(channel, "ready")
                    assert messages.get_message(timeout=2)["data"] == b"ready"
                until = asyncio.get_running_loop().time() + 3
                while not lock.execute("""
                    SELECT 1 FROM pg_locks
                    WHERE relation = 'media_preparation'::regclass AND NOT granted
                """).fetchone():
                    assert asyncio.get_running_loop().time() < until
                    await asyncio.sleep(.01)
                publisher.internal.post("/internal/occurrences", json=video("in-flight")).raise_for_status()
                notice = messages.get_message(timeout=2)["data"]
                for _ in range(10):
                    client.publish(channel, notice)
                await asyncio.sleep(.1)
            assert (await asyncio.wait_for(poll, timeout=3))["workflowId"] == "in-flight"
            assert [notified for _, _, notified in metrics.checks] == (
                [False, True] if first else [False, True, True])
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.asyncio
async def test_admission_checks_backlog_even_if_owner_snapshot_has_no_windows(targeted, dispatch, gateway_env,
                                                                            monkeypatch):
    worker = dispatch.worker("operator-approved")
    report = session_report(worker.session_id)
    await worker.post("/session/report", dict(report, providers=[], freeSlots=0))
    dispatch.api.internal.post("/internal/preparations", json=offer("offered")).raise_for_status()
    dispatch.api.internal.post("/internal/occurrences", json=video("formal")).raise_for_status()
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    # Queue the restoring report ahead of the claim on the session row. The
    # ownership read still sees the old report, and no invalidation can arrive.
    with live_gateway(tls=dispatch.tls) as silent, psycopg.connect(gateway_env) as lock:
        lock.execute("SELECT 1 FROM desktop_session WHERE session_id = %s FOR UPDATE", (worker.session_id,))

        async def wait_blocked(count):
            until = asyncio.get_running_loop().time() + 3
            while lock.execute("""
                SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
                  AND cardinality(pg_blocking_pids(pid)) > 0
            """).fetchone()[0] < count:
                assert asyncio.get_running_loop().time() < until
                lock.execute("SELECT pg_stat_clear_snapshot()")
                await asyncio.sleep(.01)

        update = asyncio.create_task(asyncio.to_thread(
            silent.public.post, "/session/report", json=report, auth=worker.settings.auth))
        await wait_blocked(1)
        claim = asyncio.create_task(worker.claim(0))
        await wait_blocked(2)
        lock.commit()
        (await update).raise_for_status()
        assert (await claim)["workflowId"] == "formal"
        assert len(dispatch.metrics.checks) == 1


@pytest.mark.asyncio
async def test_repeated_disconnects_do_not_retire_a_replacement_waiter(targeted, dispatch):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    metrics = dispatch.metrics
    poll = asyncio.create_task(worker.claim(15))
    try:
        await metrics.wait_checks(1)
        for i in range(12):
            previous = poll
            # A lost connection may still be open when its replacement arrives.
            poll = asyncio.create_task(worker.claim(15))
            await metrics.wait_checks(i + 2)
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
        await asyncio.sleep(.1)
        metrics.reset()
        dispatch.api.internal.post("/internal/occurrences", json=video("next")).raise_for_status()
        assert (await asyncio.wait_for(poll, timeout=3))["workflowId"] == "next"
        assert metrics.sample()["waiters"] == len(metrics.checks) == 1
        assert metrics.checked_out == 0
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.asyncio
async def test_drain_retires_live_claims_without_another_check(targeted, dispatch):
    worker = dispatch.worker("operator-approved")
    await worker.report()
    async with waiting(dispatch, worker.claim(15)) as polls:
        dispatch.api.stopping.set()
        assert await asyncio.wait_for(polls[0], timeout=3) is None
        assert not dispatch.metrics.checks
        assert dispatch.metrics.checked_out == 0


@pytest.mark.asyncio
async def test_local_claim_and_committed_task_survive_redis_publish_failure(targeted, dispatch, monkeypatch):
    monkeypatch.setenv("GATEWAY_REDIS_URL", "redis://127.0.0.1:1/15")
    monkeypatch.setenv("GATEWAY_SESSION_CACHE_SECONDS", "0")
    with live_gateway(tls=dispatch.tls, middleware=dispatch.metrics.middleware) as isolated:
        worker = dispatch.worker("operator-approved")
        worker.settings.gateway = str(isolated.public.base_url)
        await worker.report()
        async with waiting(dispatch, worker.claim(15)) as polls:
            isolated.internal.post("/internal/occurrences", json=video("durable")).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == "durable"
            assert dispatch.metrics.woken == {worker.session_id}
            state = dispatch.api.internal.get("/internal/occurrences/durable").raise_for_status().json()
            assert state["sessionId"] == worker.session_id and state["state"] == "claimed"
        # Let the TLS peer exchange close_notify before the synchronous server join.
        await dispatch.client.aclose()


@pytest.mark.asyncio
async def test_preparation_lookup_requires_current_capacity_and_upload_capability(targeted, dispatch, gateway_env):
    worker = dispatch.worker("operator-approved")
    report = session_report(worker.session_id)
    with psycopg.connect(gateway_env) as lock:
        # An unavailable preparation queue must not stall formal-only claims.
        lock.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
        for change in ({"freeSlots": 0}, {"preparedStarts": False}, {"providers": []},
                       {"capabilities": [{"platform": "tiktok", "action": "check"}]}):
            await worker.post("/session/report", {**report, **change})
            assert await asyncio.wait_for(worker.claim(0), timeout=2) is None
