"""Observe desktop polling at the Gateway and Local API HTTP boundaries."""
import asyncio
from contextlib import suppress
from dataclasses import replace
import json
import random
import subprocess
import sys
import time
from uuid import uuid4

import httpx
import pytest

from gateway_credentials import CLIENT_ENV, assert_signed_post
from sau_worker import __version__
from sau_worker.state import lock
from sau_worker.worker import Settings, Worker


@pytest.fixture
def upper_jitter(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)


def simulate_cli(monkeypatch, command):
    """Use virtual time for CLI calls while forwarding unrelated thread work."""
    to_thread = asyncio.to_thread

    async def dispatch(call, *args, **kwargs):
        if getattr(call, "__func__", None) is Worker.command:
            return await command(*args, **kwargs)
        return await to_thread(call, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", dispatch)


def provider(report, name):
    return {entry["provider"]: entry for entry in report["providers"]}[name]


class Desktop:
    def __init__(self, **env):
        # This device's slot is aligned to the start of a 30s UTC period.
        env.setdefault("SAU_DEVICE_ID", "00000000-0000-4000-8000-0000000027cb")
        env.setdefault("SAU_GATEWAY_URL", "https://gateway.test")
        # Existing virtual timelines use the fixed wait of older installations.
        env.setdefault("WORKER_CLAIM_WAIT_SECONDS", "15")
        if env["WORKER_CLAIM_WAIT_SECONDS"] is None:
            del env["WORKER_CLAIM_WAIT_SECONDS"]
        settings = Settings.from_env({**CLIENT_ENV, "BITBROWSER_API_KEY": "bit", **env})
        self.settings = replace(settings, cli=(sys.executable, "-c", f"print('sau {__version__}')"))
        self.now = 0
        self.devices = []
        self.reports = []
        self.claims = []
        self.bit = []
        self.ads = []
        self.bit_offline = set()
        self.bit_removed = set()
        self.bit_latency = 0
        self.failed_reports = set()
        self.failed_claims = set()
        self.started = asyncio.Event()

    async def respond(self, request):
        path = request.url.path
        if path == "/session":
            self.devices.append(json.loads(request.content)["device_id"])
            return httpx.Response(201, json={"token": CLIENT_ENV["SAU_SESSION_TOKEN"]})
        if path == "/browser/list":
            self.bit.append(self.now)
            self.started.set()
            if self.bit_latency:
                await asyncio.sleep(self.bit_latency)
            if self.now in self.bit_offline:
                return httpx.Response(429)
            profiles = [] if self.now in self.bit_removed else [{"id": "one"}]
            return httpx.Response(200, json={"success": True, "data": {"list": profiles}})
        if path == "/api/v2/browser-profile/list":
            self.ads.append(self.now)
            return httpx.Response(200, json={"code": 0, "data": {"list": [{"profile_id": "two"}]}})
        body = json.loads(request.content)
        if path == "/session/report":
            self.started.set()
            self.reports.append((self.now, body))
            if self.now in self.failed_reports:
                return httpx.Response(503)
            return httpx.Response(200, json={"reportSequence": body.get("reportSequence")})
        assert path == "/publish-task/claim"
        self.claims.append((self.now, body["waitSeconds"]))
        if self.now in self.failed_claims:
            raise httpx.ConnectError("fixture offline", request=request)
        await asyncio.sleep(body["waitSeconds"])
        return httpx.Response(200, json={"task": None})

    async def run_for(self, monkeypatch, seconds, *, wall_start=1800000000, ticks=None):
        # Drive the event loop and the worker from the same virtual monotonic clock.
        start = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: start + self.now)
        monkeypatch.setattr(time, "time", lambda: wall_start + self.now)
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.respond)) as client:
            task = asyncio.create_task(Worker(self.settings, client).poll())
            try:
                ready = asyncio.create_task(self.started.wait())
                await asyncio.wait([ready, task], return_when=asyncio.FIRST_COMPLETED)
                ready.cancel()
                for tick in ticks if ticks is not None else range(seconds + 1):
                    self.now = tick
                    # Settle timers, Local API responses and the next long poll.
                    for _ in range(24):
                        await asyncio.sleep(0)
                    if task.done():
                        await task
                        break
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


@pytest.mark.asyncio
async def test_restarted_desktop_reports_immediately_then_at_its_original_millisecond_slot(monkeypatch):
    for elapsed in (0, 3):
        desk = Desktop(SAU_DEVICE_ID="00000000-0000-4000-8000-0000000096d1")
        await desk.run_for(monkeypatch, 38, wall_start=1800000000 + elapsed,
                           ticks=[t - elapsed for t in (elapsed, 7.749, 7.750, 37.749, 37.750)])
        assert [t + elapsed for t, _ in desk.reports] == [elapsed, 7.750, 37.750]


@pytest.mark.asyncio
async def test_installed_machine_resumes_with_one_latest_snapshot_then_its_original_slot(monkeypatch, tmp_path):
    machine = "00000000-0000-4000-8000-0000000096d1"
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "machine-id").write_text(machine)
    (tmp_path / "program").mkdir()
    (tmp_path / "program" / "release.revision").write_text("fixture")
    (tmp_path / "program" / "release.json").write_text('{"target": "test"}')
    monkeypatch.setenv("SAU_INSTALL_ROOT", str(tmp_path))
    desk = Desktop(SAU_DEVICE_ID="00000000-0000-4000-8000-0000000022df")
    desk.bit_removed = {100}
    await desk.run_for(monkeypatch, 128, ticks=[0, 7.750, 100, 127.749, 127.750])
    assert desk.devices == [machine]
    assert [(t, bool(provider(body, "bitbrowser")["profiles"])) for t, body in desk.reports] == [
        (0, True), (7.750, True), (100, False), (127.750, False)]


@pytest.mark.asyncio
async def test_uninstalled_desktop_keeps_its_temporary_device_and_slot_within_the_process(monkeypatch):
    first = Desktop(SAU_DEVICE_ID="", SAU_BOOTSTRAP_MACHINE_ID="")
    await first.run_for(monkeypatch, 61)
    device, = first.devices
    assert device
    for configured in ("", device):
        desk = Desktop(SAU_DEVICE_ID=configured, SAU_BOOTSTRAP_MACHINE_ID="")
        await desk.run_for(monkeypatch, 61)
        assert desk.devices == [device]
        assert [t for t, _ in desk.reports] == [t for t, _ in first.reports]


@pytest.mark.asyncio
@pytest.mark.parametrize("env, reports, scans, wait", [
    ({}, [0, 30, 60], [0, 60], 15),
    ({"WORKER_CLAIM_WAIT_SECONDS": "20", "WORKER_HEARTBEAT_INTERVAL_SECONDS": "10",
      "WORKER_PROFILE_SYNC_INTERVAL_SECONDS": "25"}, [0, 10, 20, 30, 40, 50, 60], [0, 25, 50], 20),
])
async def test_idle_heartbeats_reuse_inventory_without_interrupting_claims(monkeypatch, env, reports, scans, wait):
    desk = Desktop(**env)
    await desk.run_for(monkeypatch, 61)
    assert desk.claims == [(t, wait) for t in range(0, 61, wait)]
    assert [t for t, _ in desk.reports] == reports
    sequences = [body["reportSequence"] for _, body in desk.reports]
    assert sequences[0] > 0 and all(a < b for a, b in zip(sequences, sequences[1:]))
    assert desk.bit == scans
    assert all(provider(body, "bitbrowser")["profiles"] == [{"profileId": "one", "name": ""}]
               for _, body in desk.reports)


@pytest.mark.asyncio
async def test_near_slot_window_changes_cover_only_one_consecutive_heartbeat(monkeypatch):
    desk = Desktop(WORKER_PROFILE_SYNC_INTERVAL_SECONDS="1")
    desk.bit_removed = range(29, 59)
    await desk.run_for(monkeypatch, 91)
    assert [(t, bool(provider(body, "bitbrowser")["profiles"])) for t, body in desk.reports] == [
        (0, True), (29, False), (59, True), (60, True), (90, True)]


@pytest.mark.asyncio
async def test_changes_during_a_slow_heartbeat_publish_only_the_latest_snapshot_without_drift(monkeypatch):
    desk = Desktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="10", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="1")
    desk.bit_removed = {11, *range(13, 22)}
    normal = desk.respond

    async def delayed(request):
        response = await normal(request)
        if request.url.path == "/session/report" and desk.now == 10:
            await asyncio.sleep(5)
        return response

    desk.respond = delayed
    await desk.run_for(monkeypatch, 21)
    assert [(t, bool(provider(body, "bitbrowser")["profiles"])) for t, body in desk.reports] == [
        (0, True), (10, True), (15, False), (20, False)]


@pytest.mark.asyncio
async def test_near_slot_change_cannot_cover_a_heartbeat_if_local_status_would_expire(monkeypatch):
    desk = Desktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="59", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="58")
    desk.bit_removed = range(58, 120)
    await desk.run_for(monkeypatch, 119)
    assert [t for t, _ in desk.reports] == [0, 58, 59, 118]


@pytest.mark.asyncio
async def test_slow_browser_does_not_delay_another_providers_first_claim_or_sync(monkeypatch):
    desk = Desktop(ADSPOWER_API_KEY="ads", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="10")
    desk.bit_latency = 5
    desk.bit_offline = range(30)
    await desk.run_for(monkeypatch, 22)
    assert desk.claims == [(0, 15), (15, 15)]
    assert desk.ads == [0, 10, 20]
    assert provider(desk.reports[0][1], "adspower")["profiles"][0]["profileId"] == "two"


@pytest.mark.asyncio
async def test_offline_provider_retries_independently_and_reports_recovery(monkeypatch, upper_jitter):
    desk = Desktop(ADSPOWER_API_KEY="ads", WORKER_PROVIDER_RETRY_MAX_SECONDS="5",
                   WORKER_PROFILE_SYNC_INTERVAL_SECONDS="20")
    desk.bit_offline = {0, 2, 6, 31}
    await desk.run_for(monkeypatch, 35)
    assert desk.bit == [0, 2, 6, 11, 31, 33]
    assert desk.ads == [0, 20]
    assert desk.claims == [(0, 15), (15, 15), (30, 15)]
    assert [(t, provider(body, "bitbrowser")["available"]) for t, body in desk.reports] == [
        (0, False), (11, True), (30, True), (31, False), (33, True)]
    assert provider(desk.reports[3][1], "bitbrowser")["profiles"] == []


@pytest.mark.asyncio
async def test_all_providers_offline_keep_heartbeats_and_resume_claims_on_recovery(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: low)
    desk = Desktop(WORKER_RETRY_INITIAL_SECONDS="5", WORKER_PROVIDER_RETRY_MAX_SECONDS="10",
                   WORKER_HEARTBEAT_INTERVAL_SECONDS="10")
    desk.bit_offline = {0, 4, 12}
    await desk.run_for(monkeypatch, 21)
    assert desk.bit == [0, 4, 12, 20]
    assert [(t, provider(body, "bitbrowser")["available"]) for t, body in desk.reports] == [
        (0, False), (10, False), (20, True)]
    assert desk.claims == [(20, 15)]


@pytest.mark.asyncio
async def test_cli_pairing_retries_do_not_reprobe_healthy_browsers(monkeypatch, upper_jitter):
    desk = Desktop()
    versions = []

    async def version(args, **kwargs):
        assert args == ["--version"]
        versions.append(desk.now)
        output = f"sau {__version__}" if len(versions) == 3 else "sau 0.0.1"
        return subprocess.CompletedProcess(args, 0, output, "")

    simulate_cli(monkeypatch, version)
    await desk.run_for(monkeypatch, 10)
    assert versions == [0, 2, 6]
    assert desk.claims == [(6, 15)]
    assert desk.bit == [0]


@pytest.mark.asyncio
async def test_claim_backoff_does_not_delay_heartbeats_or_provider_deadlines(monkeypatch, upper_jitter):
    desk = Desktop(ADSPOWER_API_KEY="ads")
    desk.bit_offline = desk.failed_claims = range(124)
    await desk.run_for(monkeypatch, 123)
    assert [t for t, _ in desk.claims] == [0, 2, 6, 14, 30, 62, 122]
    assert [t for t, _ in desk.reports] == [0, 30, 60, 90, 120]
    assert desk.bit == [0, 2, 6, 14, 30, 60, 90, 120]
    assert desk.ads == [0, 60, 120]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", ["reports", "claims"])
async def test_only_session_loss_requires_rechecking_visible_windows(monkeypatch, upper_jitter, failed):
    desk = Desktop()
    desk.bit_offline = range(1, 8)
    if failed == "reports":
        desk.failed_reports = {0}
    else:
        desk.failed_claims = {0}
    await desk.run_for(monkeypatch, 7)
    if failed == "claims":
        assert desk.bit == [0]
        assert [t for t, _ in desk.claims] == [0, 2]
        return
    assert desk.bit == [0, 2, 4]
    assert not any(t > 0 and any(p["profiles"] for p in body["providers"]) for t, body in desk.reports)
    assert not any(t > 0 for t, _ in desk.claims)


@pytest.mark.asyncio
@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("reconnect, expected_check, expected_renewals", [
    (False, 6, [8, 10]), (True, 10, [10, 12, 14]),
])
async def test_inflight_check_keeps_lease_during_slow_heartbeat_or_reconnect(
        monkeypatch, upper_jitter, light, reconnect, expected_check, expected_renewals):
    desk = Desktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    normal = desk.respond
    grant = str(uuid4())
    checks, renewals, receipts = [], [], []

    async def gateway(request):
        path = request.url.path
        if light and path == "/session/heartbeat":
            assert_signed_post(request)
            if desk.now == 5:
                if reconnect:
                    desk.bit_latency = 3
                    return httpx.Response(503)
                await asyncio.sleep(15)
            return httpx.Response(200, json={**json.loads(request.content), "upgradePending": False})
        if light and path == "/session/report":
            assert desk.now != 5
            response = await normal(request)
            return httpx.Response(200, json={**response.json(), "heartbeatEnabled": True})
        if path == "/session/report" and desk.now == 5:
            if reconnect:
                desk.failed_reports.add(5)
                desk.bit_latency = 3
                return await normal(request)
            response = await normal(request)
            await asyncio.sleep(15)
            return response
        if path == "/publish-task/claim" and desk.now == 0:
            await asyncio.sleep(8 if reconnect else 6)
            return httpx.Response(200, json={"task": {
                "workflowId": "one", "leaseGrantId": grant, "renewAfterSeconds": 2,
                "claimedAt": "2029-12-31T23:45:00Z", "leaseExpiresAt": "2030-01-01T00:00:00Z",
                "task": {"workflowId": "one", "platform": "tiktok", "action": "check",
                         "requiredCapability": "tiktok.check", "provider": "bitbrowser", "profileId": "one"}}})
        if path == "/publish-task/profile-lease/renew":
            assert json.loads(request.content)["leaseGrantId"] == grant
            renewals.append(desk.now)
            return httpx.Response(200, json={"expiresAt": "2030-01-01T00:00:00Z"})
        if path == "/publish-task/profile-lease/complete":
            return httpx.Response(200, json={"idle": True}) if reconnect else httpx.Response(503)
        if path == "/browser/pids/alive":
            return httpx.Response(200, json={"success": True, "data": {"one": 123}})
        if path == "/publish-task/result":
            assert json.loads(request.content)["receipt"]["platformLogin"] == "valid"
            receipts.append(desk.now)
            return httpx.Response(200, json={"workflowId": "one", "state": "succeeded"})
        return await normal(request)

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        assert args[:2] == ["tiktok", "check"]
        checks.append(desk.now)
        await asyncio.sleep(5)
        return subprocess.CompletedProcess(args, 0, "valid", "")

    desk.respond = gateway
    simulate_cli(monkeypatch, command)
    await desk.run_for(monkeypatch, 28)
    assert checks == [expected_check]
    assert renewals == expected_renewals
    assert receipts == [expected_check + 5]
    if not reconnect:
        # Re-advertise capacity after the slow response, before the next regular heartbeat.
        assert any(20 <= t < 25 and body["freeSlots"] == 1 for t, body in desk.reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("latency", [0, 3])
async def test_sync_during_gateway_outage_does_not_replace_reconnect_check(monkeypatch, upper_jitter, latency):
    desk = Desktop(WORKER_PROFILE_SYNC_INTERVAL_SECONDS="3", WORKER_RETRY_INITIAL_SECONDS="5")
    desk.failed_reports = {0}
    desk.bit_offline = range(4, 10)
    normal = desk.respond

    async def delayed_snapshot(request):
        result = await normal(request)
        if request.url.path == "/browser/list" and desk.now == 3:
            await asyncio.sleep(latency)
        return result

    desk.respond = delayed_snapshot
    await desk.run_for(monkeypatch, 6)
    assert desk.bit == [0, 3, 6 if latency else 5]
    assert not desk.claims


@pytest.mark.asyncio
async def test_capacity_resumes_one_claim_and_empty_response_renews_it_immediately(monkeypatch):
    desk = Desktop(WORKER_MAX_CONCURRENCY="2", WORKER_CLAIM_WAIT_SECONDS=None,
                   WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    normal = desk.respond
    waits = iter([25, 30, 28, 26])
    monkeypatch.setattr(random, "randint", lambda low, high: next(waits))
    durations = {"tiktok": 3, "instagram": 8}
    receipts = []

    async def gateway(request):
        if request.url.path == "/publish-task/claim":
            wait = json.loads(request.content)["waitSeconds"]
            desk.claims.append((desk.now, wait))
            if len(desk.claims) <= 2:
                platform = ("tiktok", "instagram")[len(desk.claims) - 1]
                return httpx.Response(200, json={"task": {"workflowId": platform, "task": {
                    "workflowId": platform, "platform": platform, "action": "check",
                    "requiredCapability": platform + ".check", "provider": "bitbrowser", "profileId": "one"}}})
            # The second slot frees during this request. Its response also
            # arrives after the requested wait, within the HTTP timeout.
            await asyncio.sleep(wait + 4)
            return httpx.Response(200, json={"task": None})
        if request.url.path == "/publish-task/result":
            receipts.append((desk.now, json.loads(request.content)["workflowId"]))
            return httpx.Response(200, json={"state": "succeeded"})
        return await normal(request)

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        await asyncio.sleep(durations[args[0]])
        return subprocess.CompletedProcess(args, 0, "valid", "")

    desk.respond = gateway
    simulate_cli(monkeypatch, command)
    await desk.run_for(monkeypatch, 36)
    assert receipts == [(3, "tiktok"), (8, "instagram")]
    assert any(t == 8 and body["freeSlots"] == 2 for t, body in desk.reports)
    assert any(10 < t < 35 for t, _ in desk.reports)
    assert desk.claims == [(0, 25), (0, 30), (3, 28), (35, 26)]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stop", "upgrade"])
async def test_drain_withdraws_while_claim_is_open_and_finishes_its_late_task(monkeypatch, tmp_path, reason):
    desk = Desktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5", WORKER_CLAIM_WAIT_SECONDS="30")
    normal = desk.respond
    state, program = tmp_path / "state", tmp_path / "program"
    state.mkdir()
    program.mkdir()
    (program / "release.revision").write_text("a" * 40)
    (program / "release.json").write_text('{"target":"macos-arm64"}')
    (state / "machine-id").write_text(desk.settings.auth.device_id)
    (state / "supervisor.json").write_text('{"generation":"current"}')
    monkeypatch.setenv("SAU_INSTALL_ROOT", str(tmp_path))
    monkeypatch.setenv("SAU_WORKER_GENERATION", "current")
    checks, receipts = [], []

    async def gateway(request):
        if request.url.path == "/session/report" and len(desk.reports) == 1:
            # An ordered heartbeat may be superseded by the withdrawal.
            reply = await normal(request)
            if reason == "stop":
                (state / "request.json").write_text('{"generation":"current","action":"stop"}')
            else:
                (state / "upgrade.json").write_text('{"step":"draining"}')
            await asyncio.sleep(20)
            return reply
        if request.url.path == "/publish-task/claim":
            desk.claims.append((desk.now, json.loads(request.content)["waitSeconds"]))
            await asyncio.sleep(12)
            return httpx.Response(200, json={"task": {"workflowId": "late", "task": {
                "workflowId": "late", "platform": "tiktok", "action": "check",
                "requiredCapability": "tiktok.check", "provider": "bitbrowser", "profileId": "one"}}})
        if request.url.path == "/publish-task/result":
            receipts.append(json.loads(request.content))
            return httpx.Response(200, json={"state": "succeeded"})
        return await normal(request)

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        checks.append(desk.now)
        return subprocess.CompletedProcess(args, 0, "valid", "")

    desk.respond = gateway
    simulate_cli(monkeypatch, command)
    with lock(state / "supervisor.lock"):
        await desk.run_for(monkeypatch, 30)
    assert desk.claims == [(0, 30)]
    assert desk.reports[2][1]["freeSlots"] == 0
    assert desk.reports[2][0] <= desk.reports[1][0] + 1 < 12
    assert checks == [12]
    assert [(r["sessionId"], r["workflowId"], r["receipt"]["platformLogin"]) for r in receipts] == [
        (desk.reports[0][1]["sessionId"], "late", "valid")]


@pytest.mark.asyncio
async def test_drain_finishes_legacy_heartbeat_before_withdrawing_capacity(monkeypatch):
    desk = Desktop(WORKER_HEARTBEAT_INTERVAL_SECONDS="5", WORKER_CLAIM_WAIT_SECONDS="6")
    normal = desk.respond
    delivered = []

    async def gateway(request):
        if request.url.path != "/session/report":
            return await normal(request)
        assert_signed_post(request)
        if desk.now == 5:
            await asyncio.sleep(4)
        delivered.append((desk.now, json.loads(request.content)["freeSlots"]))
        return httpx.Response(200, json={"sessionId": json.loads(request.content)["sessionId"]})

    desk.respond = gateway
    monkeypatch.setattr(Worker, "draining", property(lambda self: desk.now >= 6))
    await desk.run_for(monkeypatch, 12)
    assert delivered == [(0, 1), (9, 1), (9, 0)]


class PublishingDesktop(Desktop):
    """A single upload with controllable download and authorization latency."""

    def __init__(self, *, on_ads=True, **env):
        super().__init__(WORKER_MAX_CONCURRENCY="2", WORKER_CLAIM_WAIT_SECONDS="2",
                         WORKER_HEARTBEAT_INTERVAL_SECONDS="5", ADSPOWER_API_KEY="ads", **env)
        self.download_seconds = 6 if on_ads else 1
        self.starts, self.executions, self.receipts = [], [], []
        self.issued = False
        self.task = {"workflowId": "publish", "provider": "adspower" if on_ads else "bitbrowser",
                     "profileId": "two" if on_ads else "one",
                     "organizationId": "org", "postId": "post", "bindingId": "binding", "channelId": "channel",
                     "platform": "tiktok", "action": "upload-video", "requiredCapability": "tiktok.upload-video",
                     "settings": {}, "caption": "fixture", "noPublish": False, "earliestPublishAt": None,
                     "media": [{"id": "v", "url": "https://fixture.invalid/v.mp4", "role": "video"}]}

    async def command(self, args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        if args[:2] == ["media", "predownload"]:
            await asyncio.sleep(self.download_seconds)
            return subprocess.CompletedProcess(args, 0, "", "")
        assert args[:2] == ["tiktok", "upload-video"]
        assert "--prepared-media-only" in args
        self.executions.append(self.now)
        return subprocess.CompletedProcess(args, 0, "TikTok video upload submitted: v.mp4", "")

    async def authorize(self):
        return

    async def respond(self, request):
        path = request.url.path
        if path == "/publish-task/claim" and not self.issued:
            self.issued = True
            return httpx.Response(200, json={"task": {"workflowId": "publish", "task": self.task}})
        if path == "/publish-task/start":
            self.starts.append(self.now)
            target = provider(self.reports[-1][1], self.task["provider"])
            assert target["available"] and self.task["profileId"] in [row["profileId"] for row in target["profiles"]]
            await self.authorize()
            return httpx.Response(200, json={"task": self.task})
        if path == "/publish-task/result":
            receipt = json.loads(request.content)["receipt"]
            self.receipts.append(receipt)
            state = "succeeded" if receipt["outcome"] == "published" else "failed"
            return httpx.Response(200, json={"workflowId": "publish", "state": state, "receipt": receipt})
        return await super().respond(request)

    async def publish(self, monkeypatch):
        simulate_cli(monkeypatch, self.command)
        await self.run_for(monkeypatch, 26)


@pytest.mark.asyncio
async def test_mandatory_preflight_and_nearby_heartbeat_each_send_the_same_inventory(monkeypatch):
    desk = PublishingDesktop()
    desk.download_seconds = 4

    async def authorize():
        await asyncio.sleep(2)

    desk.authorize = authorize
    await desk.publish(monkeypatch)
    assert desk.starts == [4]
    assert desk.executions == [6]
    assert desk.ads == [0, 4]
    assert [(t, body["freeSlots"]) for t, body in desk.reports if t <= 10] == [
        (0, 2), (0, 1), (4, 1), (5, 1), (6, 2), (10, 2)]


@pytest.mark.asyncio
async def test_preflight_success_does_not_reopen_claims_during_heartbeat_backoff(monkeypatch, upper_jitter):
    desk = PublishingDesktop(WORKER_RETRY_INITIAL_SECONDS="10")
    desk.failed_reports = {5}
    desk.bit_offline = range(4, 27)
    await desk.publish(monkeypatch)
    assert desk.starts == desk.executions == [6]
    assert not any(5 <= t < 15 for t, _ in desk.claims)
    after_failure = [p for t, report in desk.reports if t > 5
                     for p in report["providers"] if p["provider"] == "bitbrowser"]
    assert after_failure and all(not p["available"] for p in after_failure)
    assert (15, 2) in desk.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("ordered, start", [(True, 6), (False, 25)])
async def test_preflight_supersedes_slow_heartbeat_only_when_gateway_orders_reports(monkeypatch, ordered, start):
    desk = PublishingDesktop()
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/session/report" and (desk.now == 5 or not ordered):
            assert_signed_post(request)
            desk.reports.append((desk.now, json.loads(request.content)))
            if desk.now == 5:
                await asyncio.sleep(20)
            return httpx.Response(200, json={"sessionId": json.loads(request.content)["sessionId"]})
        return await normal(request)

    desk.respond = gateway
    await desk.publish(monkeypatch)
    assert desk.starts == desk.executions == [start]
    sequences = [body["reportSequence"] for _, body in desk.reports]
    assert sequences == sorted(set(sequences))


@pytest.mark.asyncio
async def test_failed_preflight_report_reconfirms_both_providers_without_replaying(monkeypatch, upper_jitter):
    desk = PublishingDesktop()
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/session/report" and desk.now == 6 and desk.reports[-1][0] != 6:
            desk.reports.append((desk.now, json.loads(request.content)))
            return httpx.Response(503)
        return await normal(request)

    desk.respond = gateway
    await desk.publish(monkeypatch)
    assert not desk.starts and not desk.executions
    assert desk.bit == [0, 8]
    assert desk.ads == [0, 6, 8]
    assert any(t == 8 and len(report["providers"]) == 2 for t, report in desk.reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True])
async def test_session_recovery_during_start_waits_for_the_target_without_replaying(monkeypatch, upper_jitter, removed):
    desk = PublishingDesktop(on_ads=False)
    desk.settings.polling = replace(desk.settings.polling, heartbeat_interval=1)
    desk.failed_reports = {2}
    if removed:
        desk.bit_removed = range(4, 27)

    async def authorize():
        desk.bit_latency = 4
        await asyncio.sleep(4)

    desk.authorize = authorize
    await desk.publish(monkeypatch)
    assert desk.starts == [1]
    assert desk.executions == ([] if removed else [8])
    assert [r["outcome"] for r in desk.receipts] == (["failed"] if removed else ["published"])
    assert any(t == 4 and report.get("recheckingStarts") == ["publish"]
               and {p["provider"] for p in report["providers"]} == {"adspower"}
               for t, report in desk.reports)
    assert (4, 2) in desk.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reports", "claims"])
async def test_gateway_backoff_caps_then_resets_after_a_successful_cycle(monkeypatch, upper_jitter, operation):
    desk = Desktop(WORKER_RETRY_INITIAL_SECONDS="3", WORKER_RETRY_MAX_SECONDS="8",
                   WORKER_HEARTBEAT_INTERVAL_SECONDS="15")
    # Recovery at 17 restarts claims immediately but retains the heartbeat slot at 30.
    next_failure = 30 if operation == "reports" else 32
    failures = {0, 3, 9, next_failure}
    if operation == "reports":
        desk.failed_reports = failures
    else:
        desk.failed_claims = failures
    await desk.run_for(monkeypatch, 36)
    events = desk.reports if operation == "reports" else desk.claims
    assert [t for t, _ in events] == [0, 3, 9, 17, next_failure, next_failure + 3]
    # Only a lost session invalidates the inventory.
    assert desk.bit == ([0, 3, 9, 17, next_failure + 3] if operation == "reports" else [0])
    initial = desk.reports[0][1]
    recovered = desk.reports[-1][1]
    assert recovered["sessionId"] == initial["sessionId"]
    assert recovered["capacity"] == recovered["freeSlots"] == 1
    assert recovered["cliRelease"] == __version__
    assert provider(recovered, "bitbrowser")["profiles"] == [{"profileId": "one", "name": ""}]
