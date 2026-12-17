"""Opt-in local comparison with real poll lengths. Run with pytest -s."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import multiprocessing
import os
import ssl
import time

import httpx
import pytest
from redis.asyncio import Redis

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import session_report, video
from test_recovery import db_now, lookup


def publishing_process(tls, pipe):
    """Drop selected messages at the Redis boundary. Exit on the last publish."""
    send = Redis.publish

    async def publish(client, channel, message):
        data = json.loads(message)
        if data.get("profileId") == "crash":
            os._exit(17)
        if data["kind"] == "session" or data.get("profileId", "").startswith("silent"):
            return 0
        return await send(client, channel, message)

    Redis.publish = publish
    with live_gateway(tls=tls) as gateway:
        pipe.send((str(gateway.public.base_url), str(gateway.internal.base_url)))
        pipe.recv()


@contextmanager
def publisher(tls):
    spawn = multiprocessing.get_context("spawn")
    parent, child = spawn.Pipe()
    process = spawn.Process(target=publishing_process, args=(tls, child))
    process.start()
    child.close()
    try:
        assert parent.poll(10)
        public, internal = parent.recv()
        with httpx.Client(verify=ssl.create_default_context(cafile=tls[0]), trust_env=False) as client:
            yield client, public, internal
        process.join(5)
        assert process.exitcode == 17
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
            process.join(5)


@pytest.fixture(params=["periodic", "next", "guarded"])
def mode(request, monkeypatch):
    monkeypatch.setenv("GATEWAY_TARGETED_WAKEUPS", "1")
    monkeypatch.setenv("GATEWAY_HEALTHY_RECHECKS", "1" if request.param == "periodic" else "0")
    monkeypatch.setenv("GATEWAY_SHARED_RECHECKS", "1" if request.param == "guarded" else "0")
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "5")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "4")
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "2")
    return request.param


@pytest.mark.asyncio
async def test_deadlines(mode, dispatch, gateway_env):
    # All six supported long poll values, with a wide and short silent-loss deadline.
    scenarios = {"silent": 25, "silent-prep": 26, "stale": 27, "lease": 28, "crash": 29, "silent-wide": 30}
    workers = {key: dispatch.worker(key) for key in scenarios}
    stale = workers["stale"]
    report = session_report(stale.session_id)
    report["providers"][0]["profiles"][0]["profileId"] = "stale"
    for key, worker in workers.items():
        if key == "stale":
            await worker.post("/session/report", dict(report, providers=[], freeSlots=0))
        else:
            await worker.report()

    result = {}
    enqueued = {}
    metrics = dispatch.metrics

    async def poll(key, seconds):
        worker = workers[key]
        record = await worker.claim(seconds)
        continued = record is None
        if continued:
            record = await worker.claim(0)
        result[key] = dict(ms=round((time.monotonic() - enqueued[key]) * 1000, 2),
                           continued=continued, miss=record is None)
        if record:
            assert record["workflowId"] == key
            if key == "silent-prep":
                assert record["operation"] == "prepare"
            else:
                assert datetime.fromisoformat(record["claimedAt"].replace("Z", "+00:00")) < (
                    datetime.fromisoformat(record["claimDeadlineAt"].replace("Z", "+00:00")))

    with publisher(dispatch.tls) as (client, public, internal):
        lease = dispatch.worker("lease")
        await lease.report()
        client.post(internal + "/internal/occurrences", json=dict(video("old"), profileId="lease")).raise_for_status()
        old = await lease.claim(0)
        metrics.reset()
        polls = [asyncio.create_task(poll(key, seconds)) for key, seconds in scenarios.items()]
        try:
            await metrics.wait_checks(len(polls))
            client.post(public + "/session/report", auth=stale.settings.auth, json=report).raise_for_status()
            for key in ("lease", "stale", "silent", "silent-prep", "silent-wide", "crash"):
                deadline = db_now(gateway_env) + timedelta(seconds=60 if key == "silent-wide" else 12)
                task = dict(video(key), profileId=key, claimDeadlineAt=deadline.isoformat())
                enqueued[key] = time.monotonic()
                if key == "silent-prep":
                    client.post(internal + "/internal/preparations",
                                json=dict(task=task, expiresAt=deadline.isoformat())).raise_for_status()
                elif key == "crash":
                    with pytest.raises(httpx.TransportError):
                        client.post(internal + "/internal/occurrences", json=task)
                else:
                    client.post(internal + "/internal/occurrences", json=task).raise_for_status()
            await asyncio.gather(*polls)
        finally:
            for request in polls:
                request.cancel()
            await asyncio.gather(*polls, return_exceptions=True)
    print("DEADLINES", json.dumps(dict(mode=mode, scenarios=result, checks=len(metrics.checks),
          claims=metrics.cost("/publish-task/claim"), shared=metrics.cost(None))))
    for key in scenarios:
        if key != "silent-prep":
            expected = "timed_out" if result[key]["miss"] else "claimed"
            assert lookup(dispatch.api, key)["state"] == expected
    assert lookup(dispatch.api, "old")["sessionId"] == old["sessionId"] == lease.session_id
    assert not result["silent-wide"]["miss"]
    if mode != "next":
        assert not any(item["miss"] for item in result.values())


@pytest.mark.asyncio
async def test_idle_cost(mode, dispatch):
    # Same installed, paired, cache-hot desktops as the 01 capacity lab.
    workers = [dispatch.worker(f"idle-{i}") for i in range(10)]
    metrics = dispatch.metrics
    await asyncio.gather(*(worker.report() for worker in workers))
    metrics.reset()
    await asyncio.gather(*(worker.report_session() for worker in workers))
    heartbeat = metrics.cost("/session/report")
    metrics.reset()
    polls = [asyncio.create_task(worker.claim(27)) for worker in workers]
    await metrics.wait_checks(len(workers))
    entrance = metrics.cost("/publish-task/claim")
    assert metrics.checked_out == 0
    assert await asyncio.gather(*polls) == [None] * len(workers)
    sample = metrics.sample()
    print("IDLE", json.dumps(dict(mode=mode, heartbeat=heartbeat, entrance=entrance,
                                  shared=metrics.cost(None), **sample)))
    if mode != "periodic":
        assert len(metrics.checks) == len(workers)
        assert metrics.cost("/publish-task/claim") == entrance
    assert metrics.checked_out == 0
