"""Observe release admission and recovery over signed loopback requests."""
import asyncio

import pytest

from dispatch_fixture import dispatch
from test_presence import details, fast_expiry, pulse, report
from test_release_schedule import register
from test_releases import manifest, poll, progress, session


def status(api, release):
    return api.internal.get("/internal/releases/" + release["releaseId"]).raise_for_status().json()


@pytest.mark.asyncio
async def test_heartbeat_and_supervisor_have_independent_contact_clocks(fast_expiry, dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    machine = worker.installation["machineId"]
    auth = worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker, freeSlots=0)).raise_for_status()
    release = register(api, manifest())
    before, = release["nodes"]
    api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).raise_for_status()
    renewed, = status(api, release)["nodes"]
    assert renewed["lastContactAt"] > before["lastContactAt"]
    assert renewed["workerOnline"] is True
    assert renewed["workerConfirmed"] is True
    assert renewed["workerLastContactAt"] == renewed["lastContactAt"]
    await asyncio.sleep(1.05)
    assert poll(api, machine, revision=worker.installation["revision"])["assignment"]
    node, = status(api, release)["nodes"]
    assert node["online"] is True and node["workerOnline"] is False
    assert node["lastContactAt"] > renewed["lastContactAt"]
    batch, = release["batches"]
    assert progress(api, machine, {**batch, **release}, "draining")["active"]
    updated, = status(api, release)["nodes"]
    assert updated["lastContactAt"] > node["lastContactAt"]
    assert updated["workerOnline"] is False

@pytest.mark.asyncio
async def test_fresh_heartbeat_keeps_trial_eligible_beyond_snapshot_window(fast_expiry, dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    machine = worker.installation["machineId"]
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    await asyncio.sleep(.6)
    api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).raise_for_status()
    await asyncio.sleep(.45)
    release = register(api, manifest())
    batch, = release["batches"]
    trial = {**release, **batch}
    for phase in ("draining", "staging", "switched"):
        assert progress(api, machine, trial, phase)["active"]
    sid = session(api, machine, trial, "worker", releaseCheckConfigured=False, reportSequence=1)
    await asyncio.sleep(.6)
    api.public.post("/session/heartbeat", auth=auth,
                    json=dict(pulse(worker), sessionId=sid)).raise_for_status()
    await asyncio.sleep(.45)
    assert progress(api, machine, trial, "ready", sessionId=sid)["confirmed"]
    assert status(api, release)["onlineReady"] is True
    await asyncio.sleep(1.05)
    assert status(api, release)["onlineReady"] is False
    # An upgrade monitor can reconnect while its claiming process stays offline.
    poll(api, machine, revision=trial["revision"])
    current = status(api, release)
    node, = current["nodes"]
    assert node["online"] and not node["workerOnline"]
    assert not current["onlineReady"]

@pytest.mark.asyncio
async def test_poll_cannot_confirm_a_trial_after_its_report_expires(fast_expiry, dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    machine = worker.installation["machineId"]
    await worker.post("/session/report", report(worker))
    release = register(api, manifest())
    trial = {**release, **release["batches"][0]}
    for phase in ("draining", "staging", "switched"):
        assert progress(api, machine, trial, phase)["active"]
    sid = session(api, machine, trial, "worker", releaseCheckConfigured=False, reportSequence=1)
    await asyncio.sleep(1.1)
    poll(api, machine, revision=trial["revision"])
    await worker.post("/publish-task/claim", {"sessionId": sid, "waitSeconds": 0})
    assert not progress(api, machine, trial, "ready", sessionId=sid)["confirmed"]
    fresh = session(api, machine, trial, "worker", releaseCheckConfigured=False, reportSequence=1)
    assert progress(api, machine, trial, "ready", sessionId=fresh)["confirmed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("crosses_expiry", [False, True])
async def test_concurrent_registration_before_contact_publication_keeps_pending_work(
        fast_expiry, dispatch, monkeypatch, crosses_expiry):
    import threading

    import redis

    from gateway_fixture import live_gateway

    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    written, resume = threading.Event(), threading.Event()
    execute = redis.Redis.evalsha

    def delayed(client, script, count, *args, **kwargs):
        if worker.session_id in args[count:] and not written.is_set():
            written.set()
            assert resume.wait(5)
        return execute(client, script, count, *args, **kwargs)

    with live_gateway(tls=dispatch.tls) as peer:
        if crosses_expiry:
            await worker.post("/session/report", report(worker))
        monkeypatch.setattr(redis.Redis, "evalsha", delayed)
        reporting = asyncio.create_task(asyncio.to_thread(
            api.public.post, "/session/report", auth=worker.settings.auth, json=report(worker, 2)))
        try:
            assert await asyncio.to_thread(written.wait, 5)
            if crosses_expiry:
                await asyncio.sleep(1.1)
            release = register(peer, manifest())
            assert not release["batches"] and not release["onlineReady"]
        finally:
            resume.set()
            (await reporting).raise_for_status()
        batch, = status(peer, release)["batches"]
        assert batch["machineId"] == worker.installation["machineId"]

@pytest.mark.asyncio
async def test_repeated_partial_index_loss_restarts_observation_on_both_gateways(fast_expiry, dispatch):
    import os

    import redis

    from gateway_fixture import live_gateway

    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth

    def refresh(version):
        api.public.post("/session/report", auth=auth, json=report(worker, version)).raise_for_status()

    with live_gateway(tls=dispatch.tls) as peer, redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
        refresh(1)
        installation_index = next(key for key in cache.scan_iter(match="*:installations")
                                  if cache.zscore(key, worker.installation["machineId"]) is not None)
        cache.delete(installation_index)
        release = register(peer, manifest())
        assert not release["batches"] and release["presenceStatus"] == "rebuilding"
        assert release["nodes"][0]["workerOnline"] is None
        assert details(peer, worker)["online"] is None
        assert details(api, worker)["online"] is None
        assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
        refresh(2)
        await asyncio.sleep(.65)
        assert cache.delete(installation_index)
        assert status(api, release)["presenceStatus"] == "rebuilding"
        refresh(3)
        await asyncio.sleep(.5)
        assert not status(peer, release)["batches"]
        assert status(api, release)["presenceStatus"] == "rebuilding"
        refresh(4)
        await asyncio.sleep(.6)
        refresh(5)
        assert status(api, release)["presenceStatus"] == "ready"
        assert poll(peer, worker.installation["machineId"], revision=worker.installation["revision"])["assignment"]

@pytest.mark.asyncio
async def test_failed_handoff_blocks_old_heartbeat_and_release_across_instances(dispatch, monkeypatch):
    import redis

    from gateway_fixture import live_gateway
    from uuid import uuid4

    def offline(*args, **kwargs):
        raise redis.ConnectionError("synthetic command outage")

    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    prior = report(worker)
    with live_gateway(tls=dispatch.tls) as peer:
        api.public.post("/session/report", auth=auth, json=prior).raise_for_status()
        replacement = dict(prior, sessionId=str(uuid4()))
        with monkeypatch.context() as fault:
            fault.setattr(redis.Redis, "execute_command", offline)
            result = api.public.post("/session/report", auth=auth, json=replacement).raise_for_status().json()
            assert not result["heartbeatEnabled"]
            release = register(peer, manifest())
            assert not release["batches"] and release["presenceStatus"] == "unknown"
        assert peer.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
        await asyncio.sleep(.3)  # Let the initial command circuit reopen.
        current = status(peer, release)
        assert current["presenceStatus"] == "rebuilding" and not current["onlineReady"]
        assert not current["batches"]
        new = peer.public.post("/session/report", auth=auth, json=dict(replacement, reportSequence=2))
        assert new.raise_for_status().json()["heartbeatEnabled"] is True
        assert status(api, release)["batches"] == []

@pytest.mark.asyncio
async def test_partitioned_handoff_immediately_fences_claims_and_next_shared_refresh(dispatch, monkeypatch):
    from uuid import uuid4

    import redis
    from gateway_fixture import live_gateway

    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    with live_gateway(tls=dispatch.tls) as peer:
        peer.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).raise_for_status()

        def disconnected(*args, **kwargs):
            raise redis.ConnectionError("only the reporting gateway was disconnected")

        with monkeypatch.context() as fault:
            fault.setattr(redis.Redis, "execute_command", disconnected)
            result = api.public.post("/session/report", auth=auth, json=dict(
                report(worker), sessionId=str(uuid4()), providers=[])).raise_for_status().json()
            assert not result["heartbeatEnabled"]
        claim = {"sessionId": worker.session_id, "waitSeconds": 0}
        assert peer.public.post("/publish-task/claim", auth=auth, json=claim).status_code == 409
        assert peer.internal.get("/internal/browser-windows").json()["windows"] == []
        monkeypatch.setattr("sau_gateway.release_hints.monotonic", lambda: 1e12)
        assert peer.public.post("/session/heartbeat", auth=auth, json=pulse(worker, 2)).status_code == 409
        assert not register(peer, manifest())["batches"]

@pytest.mark.asyncio
async def test_missing_two_heartbeat_bindings_holds_release_admission(dispatch):
    import os

    import redis

    api = dispatch.api
    nodes = [dispatch.worker("operator-approved") for _ in range(2)]
    with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
        for node in nodes:
            api.public.post("/session/report", auth=node.settings.auth, json=report(node)).raise_for_status()
        for node in nodes:
            key, = cache.scan_iter(match="*:" + node.session_id)
            assert cache.delete(key)
        release = register(api, manifest())
        assert not release["batches"] and release["presenceStatus"] == "rebuilding"

@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["evicted_keys", "run_id"])
async def test_redis_eviction_or_restored_backup_invalidates_fresh_members(dispatch, monkeypatch, field):
    import redis

    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    info = redis.Redis.info

    def changed(server, *args, **kwargs):
        result = info(server, *args, **kwargs)
        if field in result:
            result[field] = "restarted" if field == "run_id" else result[field] + 1
        return result

    monkeypatch.setattr(redis.Redis, "info", changed)
    release = register(api, manifest())
    assert not release["batches"] and release["presenceStatus"] == "rebuilding"
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409

@pytest.mark.asyncio
async def test_stale_installation_scores_cannot_hide_an_unready_device(dispatch):
    import os

    import redis

    api = dispatch.api
    node = dispatch.worker("operator-approved")
    machine = node.installation["machineId"]
    api.public.post("/session/report", auth=node.settings.auth, json=report(node)).raise_for_status()
    release = register(api, manifest())
    trial = {**release, **release["batches"][0]}
    for phase in ("draining", "staging", "switched"):
        assert progress(api, machine, trial, phase)["active"]
    sid = session(api, machine, trial, "worker", releaseCheckConfigured=False)
    assert progress(api, machine, trial, "ready", sessionId=sid)["confirmed"]
    assert status(api, release)["onlineReady"]
    other = dispatch.worker("operator-approved")
    api.public.post("/session/report", auth=other.settings.auth, json=report(other)).raise_for_status()
    with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
        index = next(key for key in cache.scan_iter(match="*:installations")
                     if cache.zscore(key, machine) is not None)
        cache.zadd(index, {other.installation["machineId"]: 1})
        partial = status(api, release)
        assert partial["presenceStatus"] == "rebuilding" and not partial["onlineReady"]
        assert api.public.post("/session/heartbeat", auth=other.settings.auth, json=pulse(other)).status_code == 409

@pytest.mark.asyncio
async def test_no_release_registration_does_not_depend_on_fleet_scan(dispatch, monkeypatch):
    import redis

    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth

    def scan_unavailable(*args, **kwargs):
        raise redis.TimeoutError("fleet scans are temporarily unavailable")

    monkeypatch.setattr(redis.Redis, "zscan", scan_unavailable)
    result = api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status().json()
    assert result["heartbeatEnabled"]
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 200


@pytest.mark.asyncio
async def test_revoked_installation_requires_new_supervisor_contact(dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    api.internal.post(f"/internal/sessions/{worker.session_id}/revoke").raise_for_status()
    release = register(api, manifest())
    assert not release["batches"]
    assert not release["nodes"][0]["online"]
    discovery = "/session/release/discover"
    stale = dict(worker.installation, sessionId=worker.session_id)
    assert not api.public.post(discovery, auth=auth, json=stale).raise_for_status().json()["assignment"]
    assert not status(api, release)["batches"]
    fresh = api.public.post(discovery, auth=auth, json=worker.installation).raise_for_status().json()
    assert fresh["assignment"]["releaseId"] == release["releaseId"]
    assert status(api, release)["nodes"][0]["online"]


@pytest.mark.asyncio
async def test_discovery_and_poll_do_not_replace_expired_worker_confirmation(fast_expiry, dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    machine = worker.installation["machineId"]
    await worker.post("/session/report", report(worker))
    await asyncio.sleep(1.1)
    poll(api, machine, revision=worker.installation["revision"])
    assert await worker.claim(0) is None
    assert api.public.post("/session/heartbeat", auth=worker.settings.auth, json=pulse(worker)).status_code == 409
    release = register(api, manifest())
    node, = release["nodes"]
    assert node["online"] and node["workerOnline"]
    assert not release["batches"]

    await worker.post("/session/report", report(worker, 2))
    assigned, = status(api, release)["batches"]
    assert assigned["machineId"] == machine


@pytest.mark.asyncio
async def test_report_restores_installation_after_a_claim_only_restored_the_session(fast_expiry, dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    await worker.post("/session/report", report(worker))
    await asyncio.sleep(1.1)
    assert await worker.claim(0) is None
    release = register(api, manifest())
    assert not release["batches"]
    node, = release["nodes"]
    assert node["workerOnline"] and not node["online"]
    await worker.post("/session/report", report(worker, 2))
    reply = await worker.post("/session/heartbeat", pulse(worker, 1, 2))
    assigned, = status(api, release)["batches"]
    assert assigned["machineId"] == node["machineId"]
    assert reply["upgradePending"] and reply["batchId"] == assigned["batchId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "stale"])
async def test_first_session_lookup_after_index_damage_is_unknown(dispatch, fault):
    import os

    import redis

    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    await worker.post("/session/report", report(worker))
    assert details(api, worker)["online"] is True
    with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
        sessions = next(key for key in cache.scan_iter(match="*:sessions")
                        if cache.zscore(key, worker.session_id) is not None)
        if fault == "missing":
            cache.delete(sessions)
        else:
            cache.zadd(sessions, {worker.session_id: 1})
    # No intervening audit, release registration or heartbeat to detect the damage.
    assert details(api, worker)["online"] is None
    release = register(api, manifest())
    assert release["presenceStatus"] == "rebuilding"
    assert release["nodes"][0]["workerOnline"] is None
