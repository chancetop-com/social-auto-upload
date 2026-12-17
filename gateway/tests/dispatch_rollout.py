"""Opt-in local rolling upgrade and rollback. Run explicitly with pytest -s."""
import asyncio
from collections import Counter
from contextlib import ExitStack
from io import BytesIO
import json
import os
import ssl
import subprocess
import sys
import time
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
import redis
from redis.asyncio import Redis

from dispatch_fixture import Dispatch, Metrics, dispatch
from dispatch_load import percentiles, timed
from gateway_fixture import credentials, live_gateway, loopback_tls
from sau_gateway.__main__ import GatewayServer
from test_publish_api import postiz, video
from test_targeted_dispatch import observe, waiting


@pytest.fixture
def previous(tmp_path, monkeypatch, gateway_env):
    # Pre-routing app with the baseline instrumentation and 0004 migration.
    revision = "c7eb9a2de8b677e11af2068de4b9490917233c69"
    subprocess.run(["git", "diff", "--exit-code", "0a20a77", revision, "--",
                    "gateway/sau_gateway/models.py", "cli-service/sau_worker"], check=True)
    source = tmp_path / "previous"
    data = subprocess.check_output(["git", "archive", "--format=zip", revision,
                                    "gateway/sau_gateway", "cli-service/sau_worker"])
    with ZipFile(BytesIO(data)) as archive:
        archive.extractall(source)
    subprocess.run([sys.executable, "-m", "sau_gateway", "migrate"], check=True,
                   cwd=source / "gateway", env={**os.environ, "PYTHONPATH": str(source / "gateway")})
    (source / "gateway/sau_gateway").rename(source / "previous_gateway")
    (source / "cli-service/sau_worker").rename(source / "previous_worker")
    monkeypatch.syspath_prepend(str(source))
    from previous_gateway.__main__ import GatewayServer as PreviousServer
    from previous_worker import worker
    return PreviousServer, worker


@pytest.mark.asyncio
async def test_mixed_versions_and_rollback(previous, tmp_path, monkeypatch, postiz):
    old_server, old = previous
    url = os.getenv("GATEWAY_TEST_REDIS_URL")
    if not url:
        pytest.skip("set GATEWAY_TEST_REDIS_URL to a disposable local Redis")
    channel = "test:roll:" + uuid4().hex
    monkeypatch.setenv("GATEWAY_REDIS_URL", url)
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", channel)
    monkeypatch.setenv("GATEWAY_SESSION_CACHE_PREFIX", channel + ":")
    monkeypatch.setenv("GATEWAY_CLAIM_TIMEOUT_SECONDS", "12")
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "5")
    monkeypatch.delenv("SAU_INSTALL_ROOT", raising=False)
    monkeypatch.delenv("SAU_WORKER_GENERATION", raising=False)
    tls, metrics = loopback_tls(tmp_path), Metrics()
    stacks, sites = {}, {}
    with ExitStack() as servers, metrics.observe(), redis.Redis.from_url(url) as control:
        async def replace(slot, *, server=GatewayServer, targeted=False, shared=False):
            if slot in stacks:
                await asyncio.to_thread(stacks[slot].close)
            monkeypatch.setenv("GATEWAY_TARGETED_WAKEUPS", str(int(targeted)))
            monkeypatch.setenv("GATEWAY_SHARED_RECHECKS", "1")
            monkeypatch.setenv("GATEWAY_HEALTHY_RECHECKS", str(int(not shared)))
            stacks[slot] = servers.enter_context(ExitStack())
            sites[slot] = stacks[slot].enter_context(live_gateway(
                tls=tls, middleware=metrics.middleware, server_class=server))
            async with asyncio.timeout(5):
                while control.pubsub_numsub(channel)[0][1] != len(sites):
                    await asyncio.sleep(.01)

        await replace("A", server=old_server)
        await replace("B")
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=tls[0]), trust_env=False,
                                     limits=httpx.Limits(max_keepalive_connections=0)) as client:
            lab = Dispatch(sites["B"], client, tls, tmp_path, metrics)
            history = []

            async def publish(name, *, sender="A", legacy=False, targeted=False, silent=None):
                publisher, receiver = sites[sender], sites["B" if sender == "A" else "A"]
                lab.api = receiver
                if legacy:
                    worker = old.Worker(old.Settings.from_env({
                        **credentials(str(uuid4())), "SAU_GATEWAY_URL": str(receiver.public.base_url),
                        "SAU_CLI_PATH": str(lab.cli), "SAU_DEV_CHROME_ALIASES": "operator-approved",
                    }), client)
                else:
                    worker = lab.worker("operator-approved")
                assert (await worker.report())["reportSequence"] == 1
                assert await worker.claim(0) is None
                task = video(name)
                postiz[1]["task"] = task
                with observe() as (_, _, messages), monkeypatch.context() as failure:
                    if silent:
                        async def lost(*args):
                            return 0
                        failure.setattr(Redis, "publish", lost)
                    async with waiting(lab, worker.claim()) as (poll,):
                        publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
                        if silent:
                            assert messages.get_message(timeout=.1) is None
                        else:
                            payload = messages.get_message(timeout=2)["data"]
                            if targeted:
                                assert json.loads(payload)["kind"] == "task"
                            else:
                                assert payload == b"ready"
                        result = await asyncio.wait_for(poll, timeout=10 if silent else 3)
                        assert result["workflowId"] == name
                        if silent:
                            assert (metrics.cost(None)["sql"] > 0) == (silent == "shared")
                        else:
                            assert worker.session_id in metrics.woken
                        elapsed = round(1000 * (time.monotonic() - metrics.started))
                identity = {key: result[key] for key in ("sessionId", "workflowId", "leaseGrantId")}
                renew = "/publish-task/profile-lease/renew"
                if history:
                    owner, stale = history[-1]
                    owner.settings.gateway = str(receiver.public.base_url)
                    for action in ("renew", "complete", "release"):
                        body = dict(stale, windowClosed=True) if action == "release" else stale
                        with pytest.raises(httpx.HTTPStatusError) as exc:
                            await owner.post("/publish-task/profile-lease/" + action, body)
                        assert exc.value.response.status_code == 409
                renewed, renewal_ms = await timed(worker.post(renew, identity))
                assert renewed["expiresAt"]
                report, heartbeat_ms = await timed(worker.report_session())
                assert report["reportSequence"] == 2
                assert (await worker.finish(result))["state"] == "succeeded"
                record = publisher.internal.get("/internal/occurrences/" + name).raise_for_status().json()
                assert record["sessionId"] == worker.session_id and record["receipt"]["outcome"] == "published"
                history.append((worker, identity))
                assert len(postiz[0]) == len(history) == len(lab.uploads())
                print("ROLLOUT", name, elapsed, round(heartbeat_ms, 2), round(renewal_ms, 2),
                      metrics.cost("/publish-task/claim")["sql"], metrics.cost(None)["sql"])

            await publish("old-to-compatible", legacy=True)
            await publish("compatible-to-old", legacy=True, sender="B")
            await replace("A")
            await publish("compatible-pair", legacy=True)
            await replace("A", targeted=True)
            await publish("first-targeted", legacy=True, targeted=True)
            await replace("B", targeted=True)
            await publish("worker-upgrade", targeted=True, sender="B")
            await replace("A", targeted=True, shared=True)
            await publish("shared-guard", targeted=True, silent="shared", sender="B")
            await replace("B", targeted=True, shared=True)
            await publish("guarded-pair", targeted=True)
            await replace("A", shared=True)
            await publish("restore-broadcast")
            await replace("A", targeted=True, shared=True)
            await replace("B", targeted=True)
            await publish("restore-periodic", targeted=True)
            await publish("periodic-guard", targeted=True, silent="periodic")
            await replace("B")
            await replace("A")
            await publish("restore-both")
            await replace("A", server=old_server)
            await publish("rollback-app", sender="B")
            # Original Session model accepts a current withdrawal as zero slots.
            with monkeypatch.context() as stopping:
                stopping.setenv("SAU_WORKER_GENERATION", "retired")
                current = lab.worker("operator-approved")
                current.state.mkdir()
                assert (await current.report())["reportSequence"] == 1
            saved = sites["A"].internal.get("/internal/sessions/" + current.session_id).json()
            assert saved["freeSlots"] == 0 and "draining" not in saved
            await replace("B", server=old_server)
            await publish("rollback-pair", legacy=True)


@pytest.fixture
def guarded(monkeypatch):
    monkeypatch.setenv("GATEWAY_TARGETED_WAKEUPS", "1")
    monkeypatch.setenv("GATEWAY_HEALTHY_RECHECKS", "0")
    monkeypatch.setenv("GATEWAY_SHARED_RECHECKS", "1")
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "5")
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")


@pytest.mark.asyncio
async def test_retirement_profile(guarded, dispatch, postiz, tmp_path):
    """Roll one real listener off while desktops immediately reconnect to its peer."""
    metrics = dispatch.metrics
    peer = str(dispatch.api.public.base_url)
    started, renewed = asyncio.Event(), asyncio.Event()
    sent, idle, reconnects, latencies = {}, {}, {}, {}
    begin = None

    async def request(req):
        if begin is None:
            return
        now = time.monotonic()
        sent[req] = now
        if req.url.path == "/publish-task/claim":
            session = json.loads(req.content)["sessionId"]
            assert session not in reconnects and session in idle
            reconnects[session] = now

    async def response(reply):
        req = reply.request
        path = req.url.path
        now = time.monotonic()
        if path == "/publish-task/start":
            reply.raise_for_status()
            started.set()
            await renewed.wait()  # Keep a real authorized grant live into the roll.
        if begin is None:
            return
        reply.raise_for_status()
        if path == "/publish-task/claim":
            await reply.aread()
            assert reply.json() == {"task": None}
            idle[json.loads(req.content)["sessionId"]] = now
        if req in sent:
            latencies.setdefault(path, []).append(1000 * (now - sent.pop(req)))
            if path == "/publish-task/profile-lease/renew":
                renewed.set()

    with ExitStack() as retiring:
        api = retiring.enter_context(live_gateway(tls=dispatch.tls, middleware=metrics.middleware))
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=dispatch.tls[0]), trust_env=False,
                                     limits=httpx.Limits(max_connections=None, max_keepalive_connections=0),
                                     event_hooks={"request": [request], "response": [response]}) as client:
            lab = Dispatch(api, client, dispatch.tls, tmp_path, metrics)
            workers = [lab.worker(f"idle-{i}", WORKER_HEARTBEAT_INTERVAL_SECONDS="2") for i in range(100)]
            owner = lab.worker("operator-approved")
            await owner.report()
            task = video("rolling")
            postiz[1]["task"] = task
            api.internal.post("/internal/occurrences", json=task).raise_for_status()
            record = await owner.claim(0)
            metrics.reset()
            polling = []
            try:
                async with asyncio.timeout(22):
                    for start in range(0, len(workers), 20):
                        polling.extend(asyncio.create_task(w.poll()) for w in workers[start:start + 20])
                        await metrics.wait_checks(len(polling))
                    assert {session for session, _, _ in metrics.checks} == {w.session_id for w in workers}
                    job = asyncio.create_task(owner.finish(record))
                    polling.append(job)
                    await started.wait()
                    for worker in [*workers, owner]:
                        worker.settings.gateway = peer
                    # Exclude cold enrollment and the initial synchronized polls.
                    while True:
                        with metrics.lock:
                            if not metrics.checked_out:
                                metrics.reset()
                                break
                        await asyncio.sleep(.001)
                    begin = time.monotonic()
                    await asyncio.to_thread(retiring.close)
                    while len(reconnects) != len(workers):
                        await asyncio.sleep(.01)
                    assert (await job)["state"] == "succeeded"
                    assert len(lab.uploads()) == len(postiz[0]) == 1
                    await metrics.wait_checks(len(workers))
            finally:
                for poll in polling:
                    poll.cancel()
                await asyncio.gather(*polling, return_exceptions=True)
    first = min(reconnects.values())
    bins = Counter(int((t - first) * 10) for t in reconnects.values())
    assert len(bins) > 1
    sample = metrics.sample()
    paths = sample["paths"]
    shared = metrics.cost(None)
    print("RETIRE", json.dumps({
        "reconnects_per_100ms": [bins[i] for i in range(max(bins) + 1)],
        "first_last_ms": [round(1000 * (at - begin)) for at in (first, max(reconnects.values()))],
        "repoll_ms": percentiles([1000 * (at - idle[key]) for key, at in reconnects.items()]),
        "responses": {path: [len(v), percentiles(v)] for path, v in latencies.items()},
        "pool_peak": sample["pool_peak"],
        "pool_wait_ms": round(sum(c["queue_ms"] for c in paths.values()) + shared["queue_ms"], 3),
        "claim_sql": metrics.cost("/publish-task/claim")["sql"],
        "shared_sql": shared["sql"],
    }))


@pytest.mark.asyncio
async def test_rollback_gateway_long_wait_does_not_consume_short_new_lease(previous, tmp_path, monkeypatch):
    old_server, _ = previous
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "3")
    tls, metrics = loopback_tls(tmp_path), Metrics()
    with metrics.observe(), live_gateway(tls=tls, middleware=metrics.middleware, server_class=old_server) as api:
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=tls[0]), trust_env=False) as client:
            lab = Dispatch(api, client, tls, tmp_path, metrics)
            worker = lab.worker("window")
            await worker.report()
            async with waiting(lab, worker.claim(25)) as (poll,):
                await asyncio.sleep(4)
                task = {"workflowId": "legacy", "platform": "tiktok", "action": "check",
                        "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "window"}
                api.internal.post("/internal/occurrences", json=task).raise_for_status()
                claim = await asyncio.wait_for(poll, timeout=3)
                assert (await worker.finish(claim))["state"] == "succeeded"
