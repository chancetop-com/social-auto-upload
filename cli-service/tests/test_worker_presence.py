"""Signed Worker traffic and desktop state across presence and upgrade changes."""
import asyncio
import json
import subprocess
from uuid import uuid4

import httpx
import pytest

from gateway_credentials import assert_signed_post
from sau_worker import __version__
from sau_worker.state import lock
from test_polling import Desktop, simulate_cli


class PresenceDesktop(Desktop):
    def __init__(self, **env):
        super().__init__(**env)
        self.heartbeats = []

    def installed(self, monkeypatch, root):
        program, state = root / "program", root / "state"
        program.mkdir()
        state.mkdir()
        (program / "release.revision").write_text("a" * 40)
        (program / "release.json").write_text('{"target":"macos-arm64"}')
        (state / "machine-id").write_text(self.settings.auth.device_id)
        (state / "supervisor.json").write_text('{"generation":"test"}')
        monkeypatch.setenv("SAU_INSTALL_ROOT", str(root))
        monkeypatch.setenv("SAU_WORKER_GENERATION", "test")
        return state

    async def respond(self, request):
        if request.url.path == "/session/heartbeat":
            assert_signed_post(request)
            body = json.loads(request.content)
            self.heartbeats.append((self.now, body))
            return httpx.Response(200, json={**body, "upgradePending": False})
        response = await super().respond(request)
        if request.url.path == "/session/report" and response.is_success:
            assert_signed_post(request)
            body = json.loads(request.content)
            return httpx.Response(200, json={
                "sessionId": body["sessionId"], "reportSequence": body["reportSequence"],
                "heartbeatEnabled": True, "upgradePending": False,
            })
        return response


@pytest.mark.asyncio
async def test_idle_slots_confirm_only_the_latest_committed_inventory(monkeypatch):
    desk = PresenceDesktop()
    desk.bit_removed = {60}
    await desk.run_for(monkeypatch, 151)
    assert [(t, report["reportSequence"]) for t, report in desk.reports] == [(0, 1), (60, 2), (120, 3)]
    session = desk.reports[0][1]["sessionId"]
    assert desk.heartbeats == [
        (30, {"sessionId": session, "snapshotVersion": 1, "heartbeatSeq": 1}),
        (90, {"sessionId": session, "snapshotVersion": 2, "heartbeatSeq": 2}),
        (150, {"sessionId": session, "snapshotVersion": 3, "heartbeatSeq": 3}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [
    {"sessionId": "other"}, {"snapshotVersion": 2}, {"snapshotVersion": True},
    {"heartbeatSeq": 1}, {"heartbeatSeq": 2.0}, {"upgradePending": None},
    {"upgradePending": True}, {"upgradePending": True, "batchId": "not-a-batch"},
])
async def test_invalid_or_replayed_ack_requires_fresh_full_confirmation(monkeypatch, stale):
    monkeypatch.setattr("random.uniform", lambda low, high: high)
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5", WORKER_CLAIM_WAIT_SECONDS="1")
    normal = desk.respond

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/heartbeat" and desk.now == 10:
            return httpx.Response(200, json={**response.json(), **stale})
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 16)
    assert [t for t, _ in desk.reports] == [0, 12]
    assert [t for t, _ in desk.heartbeats] == [5, 10, 15]
    assert desk.heartbeats[-1][1] == {
        "sessionId": desk.reports[0][1]["sessionId"], "snapshotVersion": 2, "heartbeatSeq": 3,
    }
    assert (11, 1) not in desk.claims and (12, 1) in desk.claims


@pytest.mark.asyncio
async def test_missing_binding_sends_latest_report_then_waits_for_reenable(monkeypatch):
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="1")
    desk.bit_removed = range(6, 17)
    normal = desk.respond

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/heartbeat" and desk.now == 5:
            await asyncio.sleep(2)
            return httpx.Response(409)
        if request.url.path == "/session/report" and desk.now == 7:
            return httpx.Response(200, json={**response.json(), "heartbeatEnabled": False})
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 16)
    assert [(t, report["reportSequence"]) for t, report in desk.reports] == [(0, 1), (7, 2), (10, 3)]
    assert not desk.reports[1][1]["providers"][0]["profiles"]
    assert [(t, body["snapshotVersion"]) for t, body in desk.heartbeats] == [(5, 1), (15, 3)]


@pytest.mark.asyncio
async def test_after_sleep_expired_local_presence_requires_one_new_full_report(monkeypatch):
    desk = PresenceDesktop()
    normal = desk.respond

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/report" and desk.now == 90:
            await asyncio.sleep(2)
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 120, ticks=[0, 30, 90, 91, 92, 120])
    assert [t for t, _ in desk.reports] == [0, 90]
    assert [t for t, _ in desk.heartbeats] == [30, 120]
    assert min(t for t, _ in desk.claims if t >= 90) == 92


@pytest.mark.asyncio
async def test_empty_claim_hands_off_before_retry_and_resumes_after_confirmation(monkeypatch, tmp_path):
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    state = desk.installed(monkeypatch, tmp_path)
    hint = state / "upgrade-hint.json"
    batch = str(uuid4())
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/publish-task/claim" and desk.now < 5:
            assert_signed_post(request)
            desk.claims.append((desk.now, json.loads(request.content)["waitSeconds"]))
            return httpx.Response(200, json={"task": None, "upgradePending": True, "batchId": batch})
        if request.url.path == "/session/heartbeat" and desk.now == 5:
            assert json.loads(hint.read_text()) == {"sessionId": desk.reports[0][1]["sessionId"], "batchId": batch}
            assert not json.loads((state / "worker.json").read_text())["claimReady"]
            hint.unlink()  # Supervisor confirmed the batch is no longer assigned.
        return await normal(request)

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 7)
    assert desk.claims == [(0, 15), (5, 15)]
    assert not (state / "upgrade.json").exists()
    assert json.loads((state / "worker.json").read_text())["claimReady"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["claim", "report", "heartbeat"])
async def test_busy_worker_keeps_its_task_across_upgrade_notices(monkeypatch, tmp_path, source):
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    state = desk.installed(monkeypatch, tmp_path)
    batch = str(uuid4())
    receipts = []
    normal = desk.respond

    async def gateway(request):
        path = request.url.path
        if path == "/publish-task/claim" and desk.now == 0:
            desk.claims.append((0, 15))
            pending = {"upgradePending": True, "batchId": batch} if source == "claim" else {}
            return httpx.Response(200, json={**pending, "task": {"workflowId": "busy", "task": {
                "workflowId": "busy", "platform": "tiktok", "action": "check",
                "requiredCapability": "tiktok.check", "provider": "bitbrowser", "profileId": "one"}}})
        if path == "/publish-task/result":
            receipts.append(json.loads(request.content))
            return httpx.Response(200, json={"state": "succeeded"})
        response = await normal(request)
        if path == "/session/" + source and desk.reports[-1][1]["freeSlots"] == 0:
            return httpx.Response(200, json={**response.json(), "upgradePending": True, "batchId": batch})
        return response

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        await asyncio.sleep(7)
        return subprocess.CompletedProcess(args, 0, "valid", "")

    simulate_cli(monkeypatch, command)
    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 11)
    assert [(t, body["freeSlots"]) for t, body in desk.reports] == [(0, 1), (0, 0), (7, 1)]
    session = desk.reports[0][1]["sessionId"]
    assert [(r["sessionId"], r["workflowId"]) for r in receipts] == [(session, "busy")]
    assert json.loads((state / "upgrade-hint.json").read_text()) == {"sessionId": session, "batchId": batch}
    assert desk.claims == [(0, 15)]


@pytest.mark.asyncio
async def test_delayed_claim_cannot_replace_a_newer_notice_and_replays_coalesce(monkeypatch, tmp_path):
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    state = desk.installed(monkeypatch, tmp_path)
    hint = state / "upgrade-hint.json"
    old, current = str(uuid4()), str(uuid4())
    normal = desk.respond
    observations = []

    async def gateway(request):
        path = request.url.path
        if path == "/publish-task/claim":
            desk.claims.append((desk.now, 15))
            await asyncio.sleep(7)
            return httpx.Response(200, json={"task": None, "upgradePending": True, "batchId": old})
        response = await normal(request)
        if path == "/session/heartbeat":
            if hint.exists():
                observations.append((json.loads(hint.read_text())["batchId"], hint.stat().st_ino))
            return httpx.Response(200, json={**response.json(), "upgradePending": True, "batchId": current})
        return response

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 16)
    assert observations == [(current, hint.stat().st_ino)] * 2
    assert desk.claims == [(0, 15)]


@pytest.mark.asyncio
async def test_worker_waits_for_supervisors_switch_then_confirms_full_validation(monkeypatch, tmp_path):
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    state = desk.installed(monkeypatch, tmp_path)
    upgrade = state / "upgrade.json"
    receipt = state / "release-check-result.json"
    batch = {"batchId": str(uuid4()), "releaseId": str(uuid4()), "step": "validating",
             "revision": "a" * 40, "target": "macos-arm64"}
    upgrade.write_text(json.dumps(batch))
    normal = desk.respond
    progress, premature = [], []

    def confirm_switch():
        premature.append(receipt.exists())
        upgrade.write_text(json.dumps({**batch, "switched": True}))

    async def gateway(request):
        if request.url.path == "/session/release/progress":
            progress.append(desk.now)
            return httpx.Response(200, json={"active": True})
        if request.url.path == "/session/report" and not desk.reports:
            asyncio.get_running_loop().call_later(2, confirm_switch)
        return await normal(request)

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 4)
    assert progress == []
    assert premature == [False]
    assert not desk.claims
    assert any(t >= 2 and body["releaseCheckConfigured"] is False for t, body in desk.reports)
    assert json.loads(receipt.read_text()) == {
        "sessionId": desk.reports[0][1]["sessionId"], "batchId": batch["batchId"], "checkWorkflowId": None,
    }


@pytest.mark.asyncio
async def test_validation_exit_readvertises_capacity_before_claiming(monkeypatch, tmp_path):
    desk = PresenceDesktop()
    state = desk.installed(monkeypatch, tmp_path)
    upgrade = state / "upgrade.json"
    upgrade.write_text(json.dumps({"batchId": str(uuid4()), "releaseId": str(uuid4()), "step": "validating",
                                   "switched": True, "revision": "a" * 40, "target": "macos-arm64"}))
    normal = desk.respond
    slots = []

    async def gateway(request):
        if request.url.path == "/session/report" and not desk.reports:
            asyncio.get_running_loop().call_later(2, upgrade.unlink)
        if request.url.path == "/publish-task/claim":
            slots.append(desk.reports[-1][1]["freeSlots"])
        return await normal(request)

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 4)
    assert slots == [1]
    assert 2 <= desk.claims[0][0] <= 3


@pytest.mark.asyncio
async def test_inventory_change_during_heartbeat_does_not_extend_old_local_status(monkeypatch, tmp_path):
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="1")
    desk.bit_removed = range(6, 10)
    state = desk.installed(monkeypatch, tmp_path)
    normal = desk.respond
    observations = []

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/heartbeat":
            await asyncio.sleep(2)
        if request.url.path == "/session/report" and desk.now > 0:
            observations.append(json.loads((state / "worker.json").read_text()))
        return response

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 8)
    assert [t for t, _ in desk.reports] == [0, 7]
    assert [(o["claimReady"], o["updatedAt"]) for o in observations] == [(False, 1800000000)]
    assert json.loads((state / "worker.json").read_text())["updatedAt"] == 1800000007


@pytest.mark.asyncio
async def test_interrupted_hint_replace_retries_without_another_empty_claim(monkeypatch, tmp_path):
    desk = PresenceDesktop()
    state = desk.installed(monkeypatch, tmp_path)
    hint = state / "upgrade-hint.json"
    batch = str(uuid4())
    normal = desk.respond
    replace = type(hint).replace
    interrupted = False

    def interrupt_once(source, target):
        nonlocal interrupted
        if target == hint and not interrupted:
            interrupted = True
            raise OSError("interrupted")
        return replace(source, target)

    async def gateway(request):
        if request.url.path == "/publish-task/claim":
            desk.claims.append((desk.now, 15))
            return httpx.Response(200, json={"task": None, "upgradePending": True, "batchId": batch})
        return await normal(request)

    monkeypatch.setattr(type(hint), "replace", interrupt_once)
    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 3)
    assert interrupted and desk.claims == [(0, 15)]
    assert json.loads(hint.read_text())["batchId"] == batch


@pytest.mark.asyncio
@pytest.mark.parametrize("hint", [{}, {"batchId": 123}, {"batchId": "bad"}, {"batchId": str(uuid4()), "sessionId": "other"}])
async def test_bad_claim_notice_neither_installs_nor_spins(monkeypatch, tmp_path, hint):
    desk = PresenceDesktop()
    state = desk.installed(monkeypatch, tmp_path)
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/publish-task/claim" and desk.now < 2:
            desk.claims.append((desk.now, 15))
            return httpx.Response(200, json={"task": None, "upgradePending": True, **hint})
        return await normal(request)

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 4)
    assert 1 < len(desk.claims) <= 3 and desk.claims[-1][0] >= 2
    assert not (state / "upgrade-hint.json").exists()


@pytest.mark.asyncio
async def test_replay_after_supervisor_rejection_does_not_block_the_next_real_claim(monkeypatch, tmp_path):
    desk = PresenceDesktop()
    state = desk.installed(monkeypatch, tmp_path)
    hint = state / "upgrade-hint.json"
    batch = str(uuid4())
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/publish-task/claim" and desk.now < 3:
            if not desk.claims:
                asyncio.get_running_loop().call_later(.5, hint.unlink)
            desk.claims.append((desk.now, 15))
            return httpx.Response(200, json={"task": None, "upgradePending": True, "batchId": batch})
        return await normal(request)

    desk.respond = gateway
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 5)
    assert 2 < len(desk.claims) <= 4 and desk.claims[-1][0] >= 3
    assert not hint.exists()
    assert json.loads((state / "worker.json").read_text())["claimReady"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 429, 503])
async def test_light_failure_uses_report_recovery_and_preserves_claim_backoff(monkeypatch, status):
    monkeypatch.setattr("random.uniform", lambda low, high: high)
    desk = PresenceDesktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    desk.failed_claims = {0, 2, 12}
    normal = desk.respond

    async def gateway(request):
        response = await normal(request)
        if desk.now == 5 and request.url.path in {"/session/heartbeat", "/session/report"}:
            return httpx.Response(status, headers={"Retry-After": "6"})
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 21)
    if status == 401:
        assert len(desk.devices) == 2
        assert [t for t, _ in desk.reports] == [0, 5]
        assert [t for t, _ in desk.claims] == [0, 2]
    else:
        assert [t for t, _ in desk.reports] == [0, 12]
        assert [t for t, _ in desk.heartbeats] == [5, 15, 20]
        assert [t for t, _ in desk.claims] == [0, 2, 12, 20]
