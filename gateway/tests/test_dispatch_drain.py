"""Local rolling shutdown over signed desktop HTTPS requests."""
import asyncio
from contextlib import aclosing
import json
import threading

import httpx
import psycopg
from psycopg.types.json import Jsonb
import pytest

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from sau_worker.state import lock, write
from test_publish_api import postiz, session_report, video
from test_targeted_dispatch import waiting
from test_worker_profile_takeover import provider_api


@pytest.mark.asyncio
async def test_draining_gateway_rejects_new_claims_instead_of_signalling_immediate_repoll(dispatch):
    worker = dispatch.worker("idle")
    await worker.report()
    dispatch.api.stopping.set()
    assert dispatch.api.public.get("/health-check").status_code == 503
    with pytest.raises(httpx.HTTPStatusError) as error:
        await worker.claim(15)
    assert error.value.response.status_code == 503
    assert not dispatch.metrics.checks


@pytest.mark.asyncio
async def test_one_instance_retires_waiters_in_waves_even_if_a_broadcast_arrives(
        dispatch_defaults, dispatch, monkeypatch):
    workers = [dispatch.worker(f"idle-{i}") for i in range(12)]
    await asyncio.gather(*(w.report() for w in workers))
    # Only the peer sends legacy notifications. The draining instance uses the defaults.
    monkeypatch.setenv("GATEWAY_TARGETED_WAKEUPS", "0")
    with live_gateway(tls=dispatch.tls, middleware=dispatch.metrics.middleware) as replacement:
        async with aclosing(dispatch.client), waiting(dispatch, *(w.claim(15) for w in workers)) as polls:
            dispatch.api.stopping.set()
            done, _ = await asyncio.wait(polls, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert done
            # Immediately reconnect a retired desktop and report to the healthy instance.
            first = workers[polls.index(next(iter(done)))]
            first.settings.gateway = str(replacement.public.base_url)
            assert await first.claim(0) is None
            await first.report_session()
            replacement.internal.post("/internal/occurrences", json={
                "workflowId": "pending", "provider": "local-chrome", "profileId": "idle-0",
                "platform": "tiktok", "action": "check", "requiredCapability": "tiktok.check",
            }).raise_for_status()
            assert any(not poll.done() for poll in polls)
            assert await asyncio.wait_for(asyncio.gather(*polls), timeout=8) == [None] * len(polls)
            assert len(dispatch.metrics.checks) == 1
            assert dispatch.metrics.checked_out == 0
            workers[0].settings.gateway = str(replacement.public.base_url)
            assert (await workers[0].claim(0))["workflowId"] == "pending"


@pytest.mark.asyncio
async def test_worker_stop_ends_open_claim_via_another_instance(monkeypatch, dispatch):
    monkeypatch.setenv("SAU_WORKER_GENERATION", "current")
    worker = dispatch.worker("idle")
    worker.state.mkdir()
    write(worker.state / "supervisor.json", {"generation": "current"})
    with lock(worker.state / "supervisor.lock"), live_gateway(tls=dispatch.tls) as peer:
        async with aclosing(dispatch.client):
            polling = asyncio.create_task(worker.poll())
            try:
                await dispatch.metrics.wait_checks(1)
                worker.settings.gateway = str(peer.public.base_url)
                write(worker.state / "request.json", {"generation": "current", "action": "stop"})
                await asyncio.wait_for(polling, timeout=3)
                current = peer.internal.get("/internal/sessions/" + worker.session_id).raise_for_status().json()
                assert current["freeSlots"] == 0
            finally:
                polling.cancel()
                await asyncio.gather(polling, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_completion_cannot_reopen_an_explicitly_withdrawn_worker(dispatch, gateway_env, legacy):
    owner = dispatch.worker("operator-approved")
    api = dispatch.api.internal
    report = session_report(owner.session_id)
    await owner.post("/session/report", report)
    identity = {"workflowId": "original", "sessionId": owner.session_id}
    if legacy:
        # The pre-grant format returns a slot at receipt settlement.
        with psycopg.connect(gateway_env) as db:
            db.execute("""
                INSERT INTO occurrence (workflow_id, task, session_id, state, claimed_at, publish_started_at,
                                        lease_expires_at, result_deadline)
                VALUES ('original', %s, %s, 'started', now(), now(), now() + interval '5 min', now() + interval '10 min')
            """, (Jsonb(video("original")), owner.session_id))
    else:
        api.post("/internal/occurrences", json=video("original")).raise_for_status()
        original = await owner.claim(0)
    await owner.post("/session/report", {**report, "draining": True, "freeSlots": 0})
    if legacy:
        result = await owner.post("/publish-task/result", {
            **identity, "receipt": {"outcome": "published", "cliInvoked": True, "exitCode": 0}})
        assert result["state"] == "succeeded"
    else:
        await owner.post("/publish-task/profile-lease/complete", {**identity, "leaseGrantId": original["leaseGrantId"]})
    api.post("/internal/occurrences", json=video("following")).raise_for_status()
    assert await owner.claim(0) is None
    assert api.get("/internal/sessions/" + owner.session_id).json()["freeSlots"] == 0


@pytest.fixture
def fast_renewal(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")


@pytest.mark.asyncio
async def test_committed_claim_crosses_gateway_and_worker_drain_once(fast_renewal, postiz, dispatch, monkeypatch):
    # Freeze the signed response at the retiring server, after the transaction.
    committed, deliver = threading.Event(), threading.Event()

    def hold_response(app):
        async def intercept(scope, receive, send):
            async def delay(message):
                if scope.get("path") == "/publish-task/claim" and message["type"] == "http.response.start":
                    committed.set()
                    assert await asyncio.to_thread(deliver.wait, 10)
                await send(message)
            await app(scope, receive, delay)
        return intercept

    withdrawn, renewed = asyncio.Event(), asyncio.Event()
    claims = []

    async def observe(response):
        path = response.request.url.path
        if path == "/publish-task/claim":
            claims.append(response.status_code)
        if path == "/session/report" and json.loads(response.request.content)["freeSlots"] == 0:
            response.raise_for_status()
            withdrawn.set()
        if path == "/publish-task/start":
            await renewed.wait()
        if path == "/publish-task/profile-lease/renew":
            response.raise_for_status()
            renewed.set()

    dispatch.client.event_hooks["response"].append(observe)
    api = dispatch.api.internal
    task = dict(video("handover"), provider="bitbrowser", profileId="shared")
    api.post("/internal/occurrences", json=task).raise_for_status()
    postiz[1]["task"] = task
    monkeypatch.setenv("SAU_WORKER_GENERATION", "current")
    with live_gateway(tls=dispatch.tls, middleware=hold_response) as retiring, provider_api(False) as (provider, _):
        worker = dispatch.worker("", BITBROWSER_API_BASE=provider, BITBROWSER_API_KEY="fixture")
        worker.state.mkdir()
        write(worker.state / "supervisor.json", {"generation": "current"})
        worker.settings.gateway = str(retiring.public.base_url)
        with lock(worker.state / "supervisor.lock"):
            async with aclosing(dispatch.client), asyncio.timeout(10):
                polling = asyncio.create_task(worker.poll())
                try:
                    assert await asyncio.to_thread(committed.wait, 5)
                    before = api.get("/internal/occurrences/handover").raise_for_status().json()
                    assert before["state"] == "claimed"
                    worker.settings.gateway = str(dispatch.api.public.base_url)
                    retiring.stopping.set()
                    write(worker.state / "upgrade.json", {"step": "draining"})
                    await withdrawn.wait()
                    deliver.set()
                    await polling
                finally:
                    deliver.set()
                    polling.cancel()
                    await asyncio.gather(polling, return_exceptions=True)
    after = api.post("/internal/occurrences", json=task).raise_for_status().json()
    assert claims == [200] and renewed.is_set()
    assert after["sessionId"] == before["sessionId"] == worker.session_id
    assert after["resultDeadlineAt"] == before["resultDeadlineAt"]
    assert after["state"] == "succeeded" and len(postiz[0]) == len(dispatch.uploads()) == 1
    assert api.get("/internal/sessions/" + worker.session_id).json()["freeSlots"] == 0
