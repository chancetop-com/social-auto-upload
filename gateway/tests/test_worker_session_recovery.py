"""Hold or lose signed responses after a real loopback Gateway commits."""
import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from dispatch_fixture import dispatch
from test_publish_api import postiz, video
from test_worker_profile_takeover import provider_api


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["during", "after", "lost"])
async def test_outstanding_claim_survives_session_recovery_once(postiz, dispatch, delivery):
    api = dispatch.api.internal
    task = video("outstanding")
    postiz[1]["task"] = task
    api.post("/internal/occurrences", json=task).raise_for_status()
    worker = dispatch.worker("operator-approved", WORKER_HEARTBEAT_INTERVAL_SECONDS="1",
                             WORKER_RETRY_INITIAL_SECONDS="1")
    failed, recovered, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = asyncio.Event()
    receipt, resumed = asyncio.Event(), asyncio.Event()
    claims, reports, committed = [], [], []

    async def observe(request):
        if request.url.path == "/publish-task/claim":
            claims.append((delivered.is_set(), recovered.is_set()))
            if len(claims) > 1:
                resumed.set()

    async def interrupt(response):
        path = response.request.url.path
        await response.aread()
        if path in ("/session/report", "/session/heartbeat"):
            response.raise_for_status()
            reports.append(json.loads(response.request.content)["sessionId"])
            if committed:
                if not failed.is_set():
                    assert path == "/session/heartbeat"
                    failed.set()
                    if delivery == "lost":
                        release.set()
                    raise httpx.ReadError("heartbeat reply lost", request=response.request)
                if not recovered.is_set():
                    assert path == "/session/report"
                    if delivery == "during":
                        release.set()
                        # The original command and receipt must not need this acknowledgement.
                        await receipt.wait()
                    recovered.set()
                elif delivery == "after" and not release.is_set():
                    # The next regular heartbeat proves the recovery report already returned.
                    assert path == "/session/heartbeat"
                    release.set()
        if path == "/publish-task/claim" and not committed:
            committed.append(response.json()["task"])
            await release.wait()
            delivered.set()
            if delivery == "lost":
                raise httpx.ReadError("claim reply lost", request=response.request)
        if path == "/publish-task/result":
            response.raise_for_status()
            receipt.set()

    dispatch.client.event_hooks["request"].append(observe)
    dispatch.client.event_hooks["response"].append(interrupt)
    polling = asyncio.create_task(worker.poll())
    try:
        async with asyncio.timeout(10):
            await resumed.wait()
            if delivery != "lost":
                await receipt.wait()
    finally:
        polling.cancel()
        with suppress(asyncio.CancelledError):
            await polling

    assert claims == [(False, False), (True, True)]
    assert set(reports) == {worker.session_id}
    original, = committed
    retained = api.post("/internal/occurrences", json=task).json()
    assert retained["sessionId"] == original["sessionId"] == worker.session_id
    assert retained["resultDeadlineAt"] == original["resultDeadlineAt"]
    assert retained["state"] == ("claimed" if delivery == "lost" else "succeeded")
    assert len(postiz[0]) == len(dispatch.uploads()) == (0 if delivery == "lost" else 1)


@pytest.fixture
def short_result_window(monkeypatch):
    monkeypatch.setenv("GATEWAY_RESULT_TIMEOUT_SECONDS", "2")


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["start", "result", "delayed-receipt"])
async def test_restart_never_replays_uncertain_work(postiz, short_result_window, dispatch, loss):
    api = dispatch.api.internal
    task = video("uncertain")
    postiz[1]["task"] = task
    api.post("/internal/occurrences", json=task).raise_for_status()
    owner = dispatch.worker("operator-approved")
    await owner.report()
    original = await owner.claim(0)
    delayed = []

    async def interrupt(response):
        if response.request.url.path == "/publish-task/" + loss:
            await response.aread()
            response.raise_for_status()
            raise httpx.ReadError("reply lost after commit", request=response.request)

    async def withhold(request):
        if loss == "delayed-receipt" and request.url.path == "/publish-task/result" and not delayed:
            delayed.append(json.loads(request.content))
            raise httpx.ConnectError("receipt offline", request=request)

    dispatch.client.event_hooks["response"].append(interrupt)
    dispatch.client.event_hooks["request"].append(withhold)
    with pytest.raises(httpx.NetworkError):
        await owner.finish(original)
    restarted = dispatch.worker("operator-approved", SAU_DEVICE_ID=owner.settings.auth.device_id)
    assert restarted.session_id != owner.session_id
    await restarted.report()
    assert await restarted.claim(0) is None

    if loss != "result":
        deadline = datetime.fromisoformat(original["resultDeadlineAt"].replace("Z", "+00:00"))
        await asyncio.sleep(max(0, (deadline - datetime.now(timezone.utc)).total_seconds()) + .02)
    retained = api.post("/internal/occurrences", json=task).json()
    assert retained["sessionId"] == owner.session_id
    assert retained["resultDeadlineAt"] == original["resultDeadlineAt"]
    assert retained["state"] == ("succeeded" if loss == "result" else "unknown")
    assert await restarted.claim(0) is None
    if loss == "delayed-receipt":
        assert retained["overdueAt"]
        settled = await owner.post("/publish-task/result", delayed[0])
        assert settled["state"] == "succeeded"
        assert settled["overdueAt"] == retained["overdueAt"]
        assert settled["resultDeadlineAt"] == original["resultDeadlineAt"]
    assert len(postiz[0]) == 1
    assert len(dispatch.uploads()) == (0 if loss == "start" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["replacement", "revoked", "removed-window"])
async def test_reconnect_after_predownload_still_requires_a_fresh_start(postiz, dispatch, edit):
    api = dispatch.api.internal
    task = {**video("prepared"), "provider": "bitbrowser", "profileId": "shared"}
    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    offer = {"task": task, "expiresAt": future}
    api.post("/internal/preparations", json=offer).raise_for_status()
    latest = {**task, "caption": "Edited", "earliestPublishAt": future,
              "media": [{"id": "new", "role": "video", "url": "https://media.example/new.mp4"}]}
    postiz[1].update(task=latest, status=403 if edit == "revoked" else 200)
    disconnect = False
    remove = False

    async def fault(request):
        if disconnect and request.url.path == "/session/report":
            raise httpx.ConnectError("offline", request=request)
        if remove and request.url.path == "/browser/list":
            raise httpx.ConnectError("window provider offline", request=request)

    dispatch.client.event_hooks["request"].append(fault)
    with provider_api(False) as (provider, _):
        worker = dispatch.worker("", BITBROWSER_API_BASE=provider, BITBROWSER_API_KEY="fixture")
        await worker.report()
        preparation = await worker.claim(0)
        assert preparation["operation"] == "prepare"
        await worker.finish(preparation)
        assert not postiz[0] and not dispatch.uploads()
        assert api.get("/internal/occurrences/prepared").status_code == 404

        disconnect = True
        with pytest.raises(httpx.ConnectError):
            await worker.report()
        api.post("/internal/occurrences", json=task).raise_for_status()
        disconnect = False
        await worker.report()
        original = await worker.claim(0)
        remove = edit == "removed-window"
        if edit == "replacement":
            assert (await worker.finish(original))["state"] == "succeeded"
        else:
            with pytest.raises(httpx.HTTPStatusError) as error:
                await worker.finish(original)
            assert error.value.response.status_code == (409 if remove else 403)
        assert await worker.claim(0) is None

    prepared = [body["preparedMedia"] for _, _, body in postiz[0]]
    if edit == "replacement":
        assert prepared == [task["media"], latest["media"]]
        upload, = dispatch.uploads()
        assert "--title=Edited" in upload and "--file=https://media.example/new.mp4" in upload
        assert "--prepared-media-only" in upload and "--not-before=" + future in upload
    else:
        assert prepared == ([] if remove else [task["media"]])
        assert not dispatch.uploads()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["expired-binding", "redis-timeout"])
async def test_worker_rebuilds_after_rejected_heartbeat(dispatch, monkeypatch, fault):
    """The duration driver stops on a 409. Check the actual poller's next two requests."""
    import os

    import redis

    worker = dispatch.worker("operator-approved", WORKER_HEARTBEAT_INTERVAL_SECONDS="1")
    completed, trace = asyncio.Event(), []
    execute = redis.Redis.execute_command

    def interrupt(client, command, *args, **kwargs):
        if fault == "redis-timeout" and dispatch.metrics.route.get() == "/session/heartbeat" and command == "EVALSHA":
            monkeypatch.setattr(redis.Redis, "execute_command", execute)
            raise redis.TimeoutError("one failed confirmation")
        return execute(client, command, *args, **kwargs)

    async def observe(response):
        path = response.request.url.path
        if path not in ("/session/heartbeat", "/session/report"):
            return
        await response.aread()
        body = json.loads(response.request.content)
        assert body["sessionId"] == worker.session_id
        version = body.get("reportSequence", body.get("snapshotVersion"))
        trace.append((path, response.status_code, version))
        if len(trace) == 1 and fault == "expired-binding":
            with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
                binding, = cache.scan_iter(match="*" + worker.session_id)
                cache.delete(binding)
        if len(trace) >= 4 and response.is_success and path == "/session/heartbeat":
            completed.set()

    monkeypatch.setattr(redis.Redis, "execute_command", interrupt)
    dispatch.client.event_hooks["response"].append(observe)
    polling = asyncio.create_task(worker.poll())
    try:
        async with asyncio.timeout(8):
            await completed.wait()
    finally:
        polling.cancel()
        with suppress(asyncio.CancelledError):
            await polling
    assert trace[:4] == [
        ("/session/report", 200, 1),
        ("/session/heartbeat", 409, 1),
        ("/session/report", 200, 2),
        ("/session/heartbeat", 200, 2),
    ]


@pytest.fixture
def short_claim_lease(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "2")
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "30")


@pytest.mark.asyncio
async def test_lost_claim_restores_slot_without_replaying_original(short_claim_lease, dispatch):
    api = dispatch.api.internal
    worker = dispatch.worker("operator-approved", WORKER_HEARTBEAT_INTERVAL_SECONDS="1",
                             WORKER_CLAIM_WAIT_SECONDS="25", WORKER_RETRY_INITIAL_SECONDS="1")
    lost, finished = asyncio.Event(), asyncio.Event()
    claims = []

    async def interrupt(response):
        if response.request.url.path == "/publish-task/result":
            response.raise_for_status()
            finished.set()
        if response.request.url.path != "/publish-task/claim":
            return
        await response.aread()
        record = response.raise_for_status().json()["task"]
        if not record:
            return
        claims.append(record["workflowId"])
        if not lost.is_set():
            lost.set()
            raise httpx.ReadError("claim committed, reply lost", request=response.request)

    def enqueue(workflow):
        body = dict(workflowId=workflow, provider="local-chrome", profileId="operator-approved",
                    action="check", platform="tiktok", requiredCapability="tiktok.check")
        return api.post("/internal/occurrences", json=body).raise_for_status().json()

    dispatch.client.event_hooks["response"].append(interrupt)
    enqueue("original")
    polling = asyncio.create_task(worker.poll())
    try:
        await asyncio.wait_for(lost.wait(), 5)
        enqueue("next")
        await asyncio.wait_for(finished.wait(), 7)
        assert claims == ["original", "next"]
        assert enqueue("original")["state"] == "claimed"
    finally:
        polling.cancel()
        with suppress(asyncio.CancelledError):
            await polling
