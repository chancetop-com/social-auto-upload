"""Signed loopback Gateway requests with independent synthetic Worker processes."""
from uuid import uuid4

import psycopg
import pytest

from dispatch_fixture import dispatch
from gateway_fixture import desktop_auth, live_gateway
from test_publish_api import session_report


def report(worker, version=1, **changes):
    return {**session_report(worker.session_id), "installation": worker.installation,
            "reportSequence": version, **changes}


def pulse(worker, seq=1, version=1):
    return {"sessionId": worker.session_id, "snapshotVersion": version, "heartbeatSeq": seq}


def details(api, worker):
    return api.internal.get("/internal/sessions/" + worker.session_id).raise_for_status().json()


@pytest.mark.asyncio
async def test_signed_heartbeat_renews_contact_without_a_business_write(dispatch):
    worker = dispatch.worker("operator-approved")
    api = dispatch.api
    auth = worker.settings.auth
    receipt = api.public.post("/session/report", auth=auth, json=report(worker, freeSlots=0)).raise_for_status().json()
    assert receipt["heartbeatEnabled"] is True
    before = details(api, worker)
    body = pulse(worker)
    assert api.public.post("/session/heartbeat", json=body, auth=None).status_code == 401
    assert api.public.post("/session/heartbeat", json=body, auth=desktop_auth()).status_code == 403
    dispatch.metrics.reset()
    reply = api.public.post("/session/heartbeat", auth=auth, json=body).raise_for_status().json()
    assert reply == {**body, "upgradePending": False}
    cost = dispatch.metrics.cost("/session/heartbeat")
    assert cost["sql"] == cost["transactions"] == cost["writes"] == 0
    after = details(api, worker)
    assert after["lastContactAt"] > before["lastContactAt"]
    assert after["reportedAt"] == before["reportedAt"] == receipt["lastContactAt"]
    assert after["freeSlots"] == 0


@pytest.mark.asyncio
async def test_duplicates_and_older_messages_never_extend_contact(dispatch):
    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth

    def send(seq, version=1):
        return api.public.post("/session/heartbeat", auth=auth, json=pulse(worker, seq, version))

    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    high = 2**53 + 2
    first = send(high).raise_for_status().json()
    contact = details(api, worker)["lastContactAt"]
    assert send(high).raise_for_status().json() == first
    assert details(api, worker)["lastContactAt"] == contact
    assert send(high - 1).status_code == 409
    assert send(high + 1, 2).status_code == 409
    assert details(api, worker)["lastContactAt"] == contact
    api.public.post("/session/report", auth=auth, json=report(worker, 2)).raise_for_status()
    contact = details(api, worker)["lastContactAt"]
    assert send(high + 1).status_code == 409
    assert send(high, 2).status_code == 409
    assert details(api, worker)["lastContactAt"] == contact
    assert send(high + 1, 2).status_code == 200


@pytest.mark.asyncio
async def test_replaced_binding_cannot_reclaim_the_installation(dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    first = report(worker)
    previous = first["sessionId"]
    api.public.post("/session/report", auth=auth, json=first).raise_for_status()
    next_session = str(uuid4())
    newer = dict(first, sessionId=next_session, providers=[])
    api.public.post("/session/report", auth=auth, json=newer).raise_for_status()
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
    assert api.public.post("/session/report", auth=auth, json=dict(first, reportSequence=2)).status_code == 409
    assert api.public.post("/publish-task/claim", auth=auth,
                           json={"sessionId": previous, "waitSeconds": 0}).status_code == 409
    assert api.internal.get("/internal/browser-windows").json()["windows"] == []
    api.public.post("/session/heartbeat", auth=auth,
                    json=dict(pulse(worker), sessionId=next_session)).raise_for_status()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_revocation_is_idempotent_and_retains_existing_receipts(dispatch, monkeypatch, lost):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    body = report(worker, capabilities=[{"platform": "tiktok", "action": "check"}])
    api.public.post("/session/report", auth=auth, json=body).raise_for_status()
    task = {"workflowId": "before", "action": "check", "platform": "tiktok",
            "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "operator-approved"}
    api.internal.post("/internal/occurrences", json=task).raise_for_status()
    claim = {"sessionId": worker.session_id, "waitSeconds": 0}
    assert api.public.post("/publish-task/claim", auth=auth, json=claim).json()["task"]["workflowId"] == "before"
    path = f"/internal/sessions/{worker.session_id}/revoke"
    if lost:
        lose_commit_response(dispatch, monkeypatch, path, lambda: api.internal.post(path))
    with live_gateway(tls=dispatch.tls) as restarted:
        restarted.internal.post(path).raise_for_status()
        assert restarted.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
    assert api.public.post("/session/report", auth=auth, json=dict(body, reportSequence=2)).status_code == 409
    assert api.public.post("/publish-task/claim", auth=auth, json=claim).status_code == 409
    receipt = {"sessionId": worker.session_id, "workflowId": "before", "receipt": {
        "cloudConnected": True, "cliInvoked": True, "profileVisible": True, "platformLogin": "valid", "exitCode": 0}}
    assert api.public.post("/publish-task/result", auth=auth, json=receipt).json()["state"] == "succeeded"
    replacement = str(uuid4())
    api.public.post("/session/report", auth=auth, json=dict(body, sessionId=replacement)).raise_for_status()
    api.internal.post(path).raise_for_status()
    api.public.post("/session/heartbeat", auth=auth,
                    json=dict(pulse(worker), sessionId=replacement)).raise_for_status()


@pytest.mark.asyncio
async def test_empty_poll_and_returned_capacity_only_refresh_worker_contact(dispatch):
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    body = report(worker, capabilities=[{"platform": "tiktok", "action": "check"}])
    api.public.post("/session/report", auth=auth, json=body).raise_for_status()
    before = details(api, worker)
    claim = {"sessionId": worker.session_id, "waitSeconds": 0}
    assert api.public.post("/publish-task/claim", auth=desktop_auth(), json=claim).status_code == 404
    assert details(api, worker) == before
    dispatch.metrics.reset()
    assert api.public.post("/publish-task/claim", auth=auth, json=claim).json()["task"] is None
    assert dispatch.metrics.cost("/publish-task/claim")["writes"] == 0
    polled = details(api, worker)
    assert polled["lastContactAt"] > before["lastContactAt"]
    assert polled["reportedAt"] == before["reportedAt"]
    task = {"workflowId": "slot", "action": "check", "platform": "tiktok",
            "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "operator-approved"}
    api.internal.post("/internal/occurrences", json=task).raise_for_status()
    claimed = api.public.post("/publish-task/claim", auth=auth, json=claim).json()["task"]
    api.public.post("/session/report", auth=auth, json=dict(
        body, reportSequence=2, freeSlots=0, draining=True)).raise_for_status()
    drained = details(api, worker)
    command = {"workflowId": "slot", "sessionId": worker.session_id, "leaseGrantId": claimed["leaseGrantId"]}
    complete = "/publish-task/profile-lease/complete"
    api.public.post(complete, auth=auth, json=command).raise_for_status()
    after = details(api, worker)
    assert after["lastContactAt"] > drained["lastContactAt"]
    assert after["reportedAt"] == drained["reportedAt"]
    assert after["freeSlots"] == 0
    assert api.public.post(complete, auth=auth, json=command).status_code == 409
    assert details(api, worker) == after


@pytest.mark.asyncio
async def test_latest_confirmed_window_wins_over_a_more_recent_poll(dispatch):
    api = dispatch.api
    first = dispatch.worker("operator-approved")
    second = dispatch.worker("operator-approved")
    for worker, label in [(first, "Original"), (second, "Renamed")]:
        snapshot = report(worker)
        snapshot["providers"][0]["profiles"][0]["name"] = label
        api.public.post("/session/report", auth=worker.settings.auth, json=snapshot).raise_for_status()

    def visible():
        windows = api.internal.get("/internal/browser-windows").raise_for_status().json()
        assert windows["count"] == 1
        return windows["windows"][0]["name"]

    assert visible() == "Renamed"
    api.public.post("/publish-task/claim", auth=first.settings.auth,
                    json={"sessionId": first.session_id, "waitSeconds": 0}).raise_for_status()
    assert visible() == "Renamed"
    api.public.post("/session/heartbeat", auth=first.settings.auth, json=pulse(first)).raise_for_status()
    assert visible() == "Original"


@pytest.mark.asyncio
async def test_expired_confirmation_requires_report_but_a_new_poll_is_contact(dispatch, monkeypatch):
    import asyncio

    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
    api = dispatch.api
    worker = dispatch.worker("operator-approved")
    auth = worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    assert api.internal.get("/internal/browser-windows").json()["count"] == 1
    await asyncio.sleep(1.05)
    assert api.internal.get("/internal/browser-windows").json()["count"] == 0
    assert details(api, worker)["online"] is False
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
    api.public.post("/publish-task/claim", auth=auth,
                    json={"sessionId": worker.session_id, "waitSeconds": 0}).raise_for_status()
    assert details(api, worker)["online"] is True
    assert api.internal.get("/internal/browser-windows").json()["count"] == 1
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
    restored = api.public.post("/session/report", auth=auth, json=report(worker, 2)).raise_for_status().json()
    assert restored["heartbeatEnabled"] is True
    api.public.post("/session/heartbeat", auth=auth, json=pulse(worker, version=2)).raise_for_status()


@pytest.mark.asyncio
async def test_failed_index_publication_preserves_snapshot_and_requires_resync(dispatch, monkeypatch):
    import redis

    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()

    def offline(*args, **kwargs):
        raise redis.ConnectionError("synthetic outage")

    with monkeypatch.context() as fault:
        fault.setattr(redis.Redis, "execute_command", offline)
        receipt = api.public.post("/session/report", auth=auth,
                                  json=report(worker, 2, freeSlots=0)).raise_for_status().json()
        assert receipt["reportSequence"] == 2 and receipt["heartbeatEnabled"] is False
        assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker, version=2)).status_code == 409

    assert details(api, worker)["freeSlots"] == 0
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
    assert api.public.post("/session/report", auth=auth, json=report(worker, 2)).status_code == 409
    api.public.post("/session/report", auth=auth, json=report(worker, 3)).raise_for_status()
    api.public.post("/session/heartbeat", auth=auth, json=pulse(worker, version=3)).raise_for_status()


@pytest.fixture
def fast_expiry(monkeypatch):
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")


@pytest.mark.asyncio
async def test_idle_presence_data_reclaimed_without_requests(fast_expiry, dispatch):
    import asyncio
    import os

    import redis

    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as observer:
        baseline = observer.dbsize()
        api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
        # Only the independent authentication token may outlive the online data.
        assert observer.dbsize() > baseline + 1
        await asyncio.sleep(2.25)
        assert observer.dbsize() <= baseline + 1


@pytest.mark.asyncio
async def test_lost_or_restored_stale_binding_requires_current_report(dispatch):
    import os

    import redis

    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
        # Fault injection only. Check outcomes over the signed public route.
        binding, = cache.scan_iter(match="*" + worker.session_id)
        old = cache.dump(binding)
        cache.delete(binding)
        assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
        api.public.post("/session/report", auth=auth, json=report(worker, 2)).raise_for_status()
        before = details(api, worker)
        cache.restore(binding, 5000, old, replace=True)
        assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409
        assert details(api, worker)["lastContactAt"] == before["lastContactAt"]
        api.public.post("/session/report", auth=auth, json=report(worker, 3)).raise_for_status()
        api.public.post("/session/heartbeat", auth=auth, json=pulse(worker, version=3)).raise_for_status()


@pytest.mark.asyncio
async def test_successful_lease_completion_after_expiry_still_marks_contact(fast_expiry, dispatch):
    import asyncio

    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    body = report(worker, capabilities=[{"platform": "tiktok", "action": "check"}])
    api.public.post("/session/report", auth=auth, json=body).raise_for_status()
    task = {"workflowId": "elapsed", "action": "check", "platform": "tiktok",
            "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "operator-approved"}
    api.internal.post("/internal/occurrences", json=task).raise_for_status()
    claim = {"sessionId": worker.session_id, "waitSeconds": 0}
    grant = api.public.post("/publish-task/claim", auth=auth, json=claim).json()["task"]
    await asyncio.sleep(1.05)
    assert details(api, worker)["online"] is False
    command = {"workflowId": "elapsed", "sessionId": worker.session_id, "leaseGrantId": grant["leaseGrantId"]}
    api.public.post("/publish-task/profile-lease/complete", auth=auth, json=command).raise_for_status()
    assert details(api, worker)["online"] is True
    assert api.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).status_code == 409


def lose_commit_response(dispatch, monkeypatch, path, send):
    commit = psycopg.Connection.commit

    def disconnect(db):
        commit(db)
        if dispatch.metrics.route.get() == path:
            raise psycopg.OperationalError("response lost after commit")

    with monkeypatch.context() as fault:
        fault.setattr(psycopg.Connection, "commit", disconnect)
        assert send().status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [False, True])
async def test_peer_fences_unacknowledged_retirement_without_revoke_retry(dispatch, monkeypatch, handoff):
    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    with live_gateway(tls=dispatch.tls) as peer:
        peer.public.post("/session/heartbeat", auth=auth, json=pulse(worker)).raise_for_status()
        path = f"/internal/sessions/{worker.session_id}/revoke"
        if handoff:
            replacement = dict(report(worker), sessionId=str(uuid4()))
            lose_commit_response(dispatch, monkeypatch, "/session/report", lambda:
                api.public.post("/session/report", auth=auth, json=replacement))
        else:
            lose_commit_response(dispatch, monkeypatch, path, lambda: api.internal.post(path))
        monkeypatch.setattr("sau_gateway.release_hints.monotonic", lambda: 1e12)
        assert peer.public.post("/session/heartbeat", auth=auth, json=pulse(worker, 2)).status_code == 409
        assert peer.public.post("/session/report", auth=auth, json=report(worker, 2)).status_code == 409
        if handoff:
            # Resume the same newly committed session after the interrupted response.
            peer.public.post("/session/report", auth=auth, json=dict(replacement, reportSequence=2)).raise_for_status()
            api.internal.post(path).raise_for_status()
            current = dict(pulse(worker, 1, 2), sessionId=replacement["sessionId"])
            peer.public.post("/session/heartbeat", auth=auth, json=current).raise_for_status()


def test_database_only_completed_lease_refreshes_contact_once(gateway):
    from test_publish_api import claim, register

    sid = register(gateway, actions=("check",))
    task = {"workflowId": "local", "action": "check", "platform": "tiktok",
            "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "operator-approved"}
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    grant = claim(gateway, sid)
    path = f"/internal/sessions/{sid}"
    before = gateway.internal.get(path).raise_for_status().json()
    command = {"workflowId": "local", "sessionId": sid, "leaseGrantId": grant["leaseGrantId"]}
    complete = "/publish-task/profile-lease/complete"
    gateway.public.post(complete, auth=desktop_auth(), json=command).raise_for_status()
    after = gateway.internal.get(path).raise_for_status().json()
    assert after["lastContactAt"] > before["lastContactAt"]
    assert after["reportedAt"] == before["reportedAt"]
    assert gateway.public.post(complete, auth=desktop_auth(), json=command).status_code == 409
    assert gateway.internal.get(path).raise_for_status().json() == after


@pytest.mark.asyncio
async def test_restart_drains_lost_revocation_just_after_rebuild_window(fast_expiry, dispatch, monkeypatch):
    import asyncio
    from interrupted_gateway import crash_gateway

    worker = dispatch.worker("operator-approved")
    api, auth = dispatch.api, worker.settings.auth
    api.public.post("/session/report", auth=auth, json=report(worker)).raise_for_status()
    # Leave a cold namespace in recovery with no process available to audit it.
    monkeypatch.setenv("GATEWAY_PRESENCE_NAMESPACE", "test:rebuild:" + uuid4().hex)
    with live_gateway(tls=dispatch.tls):
        pass
    path = f"/internal/sessions/{worker.session_id}/revoke"
    lose_commit_response(dispatch, monkeypatch, path, lambda: api.internal.post(path))
    await asyncio.sleep(1.1)
    # A disposable process bounds the failure if startup stalls.
    with crash_gateway(dispatch.tls, "restart") as restarted:
        status = restarted.internal.get(f"/internal/sessions/{worker.session_id}").raise_for_status().json()
        assert not status["online"]
