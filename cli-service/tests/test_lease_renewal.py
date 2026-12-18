"""Profile grant lifetimes at the signed HTTP and CLI boundaries."""
import asyncio
from datetime import datetime, timezone
import json
import random
import subprocess
import time

import httpx
import pytest

from sau_worker import __version__
from test_polling import Desktop, simulate_cli


def expiry(seconds):
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()


class LeaseDesktop(Desktop):
    def __init__(self, *responses, interval=10, validity=90, duration=35, **env):
        super().__init__(**env)
        self.task = {"workflowId": "item", "platform": "tiktok", "action": "check",
                     "requiredCapability": "tiktok.check", "provider": "bitbrowser", "profileId": "one"}
        self.interval = interval
        self.validity = validity
        self.duration = duration
        self.responses = iter(responses)
        self.assigned = False
        self.calls, self.renewals, self.completions, self.receipts = [], [], [], []

    async def respond(self, request):
        path = request.url.path
        if path == "/publish-task/claim" and not self.assigned:
            self.assigned = True
            return httpx.Response(200, json={"task": {
                "workflowId": "item", "task": self.task, "leaseGrantId": "10000000-0000-4000-8000-000000000001",
                "claimedAt": expiry(0), "leaseExpiresAt": expiry(self.validity), "renewAfterSeconds": self.interval,
            }})
        if path == "/publish-task/profile-lease/renew":
            self.renewals.append(self.now)
            response = next(self.responses, None)
            if isinstance(response, Exception):
                raise response
            if callable(response):
                return await response()
            if response is not None:
                return response
            return httpx.Response(200, json={"expiresAt": expiry(self.validity)})
        if path == "/publish-task/profile-lease/complete":
            self.completions.append(self.now)
            return httpx.Response(200, json={"idle": False})
        if path == "/publish-task/result":
            self.receipts.append((self.now, json.loads(request.content)["receipt"]))
            return httpx.Response(200, json={})
        return await super().respond(request)

    async def command(self, args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        self.calls.append(args[:2])
        await asyncio.sleep(self.duration)
        return subprocess.CompletedProcess(args, 0, "valid", "")

    async def run(self, monkeypatch):
        monkeypatch.setattr(random, "uniform", lambda low, high: high)
        simulate_cli(monkeypatch, self.command)
        await self.run_for(monkeypatch, self.duration + 2)


@pytest.mark.asyncio
async def test_only_confirmed_renewal_resets_its_own_backoff(monkeypatch):
    desk = LeaseDesktop(httpx.Response(503), httpx.ReadTimeout("no reply"), None, httpx.Response(503),
                        WORKER_HEARTBEAT_INTERVAL_SECONDS="3", WORKER_MAX_CONCURRENCY="2")
    desk.failed_claims = {0, 2, 6, 14}
    await desk.run(monkeypatch)
    assert desk.renewals == [10, 12, 16, 26, 28]
    assert desk.calls == [["tiktok", "check"]]
    assert desk.receipts[0][0] == 35


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds,expected", [
    (69, [10, 80, 90]),  # 69s Retry-After, 1s stagger and the 40s HTTP budget all fit.
    (70, [10]),          # The retry could last until the exact expiry.
    (180, [10]),
])
async def test_renewal_retry_must_fit_delay_and_request_before_expiry(monkeypatch, seconds, expected):
    desk = LeaseDesktop(httpx.Response(429, headers={"Retry-After": str(seconds)}), validity=121, duration=95)
    await desk.run(monkeypatch)
    assert desk.renewals == expected
    assert desk.completions == [95]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [httpx.Response(409), httpx.Response(503),
                                    httpx.Response(200, json={}), httpx.ReadTimeout("no reply")])
async def test_unconfirmed_grant_stops_window_cleanup_but_allows_late_receipt(monkeypatch, answer):
    desk = LeaseDesktop(answer, validity=15, duration=25)
    await desk.run(monkeypatch)
    assert desk.renewals == [10]
    assert desk.completions == []
    assert desk.receipts[0][0] == 25
    assert desk.calls == [["tiktok", "check"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("latency,expected", [(2, [10, 22]), (5, [10]), (7, [10])])
async def test_only_a_timely_acknowledgement_can_replace_the_last_deadline(monkeypatch, latency, expected):
    async def renewal():
        await asyncio.sleep(latency)
        return httpx.Response(200, json={"expiresAt": expiry(100)})

    desk = LeaseDesktop(renewal, validity=15, duration=30)
    await desk.run(monkeypatch)
    assert desk.renewals == expected
    assert desk.completions == ([30] if latency < 5 else [])
    assert desk.receipts[0][0] == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,latency", [(409, 11), (503, 16)])
async def test_late_start_authorization_cannot_launch_upload_after_lease_loss(monkeypatch, answer, latency):
    desk = LeaseDesktop(httpx.Response(answer), interval=10, validity=15)
    desk.task.update(action="upload-video", requiredCapability="tiktok.upload-video", settings={}, caption="sample",
                     media=[{"url": "https://example.test/video.mp4", "role": "video"}],
                     earliestPublishAt=None, noPublish=False)
    normal = desk.respond
    starts = []

    async def gateway(request):
        if request.url.path == "/publish-task/start":
            starts.append(desk.now)
            await asyncio.sleep(latency)
            return httpx.Response(200, json={"task": desk.task})
        return await normal(request)

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        desk.calls.append(args[:2])
        return subprocess.CompletedProcess(args, 0, "TikTok video upload submitted: sample.mp4", "")

    desk.respond = gateway
    desk.command = command
    await desk.run(monkeypatch)
    assert starts == [0] and desk.renewals == [10]
    assert desk.calls == [["media", "predownload"]]
    assert desk.completions == []
    assert desk.receipts == [(latency, {"outcome": "failed", "cliInvoked": False, "exitCode": None})]


@pytest.mark.asyncio
@pytest.mark.parametrize("validity,expected", [(0, []), (15, [["media", "predownload"]])])
async def test_expired_claim_cannot_continue_preparation_or_request_start(monkeypatch, validity, expected):
    desk = LeaseDesktop(httpx.Response(503), validity=validity)
    desk.task.update(action="upload-video", requiredCapability="tiktok.upload-video",
                     media=[{"url": "https://example.test/video.mp4", "role": "video"}])
    normal = desk.respond
    starts = []

    async def gateway(request):
        if request.url.path == "/publish-task/start":
            starts.append(desk.now)
            return httpx.Response(409)
        return await normal(request)

    desk.respond = gateway
    await desk.run(monkeypatch)
    assert desk.calls == expected
    assert starts == desk.completions == desk.receipts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 400, 422])
async def test_rejected_renewal_pauses_until_credentials_change(monkeypatch, capsys, status):
    rejected = httpx.Response(status, text="never log gateway body")
    desk = LeaseDesktop(*([rejected, httpx.Response(status)] if status == 401 else [rejected]),
                        WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/session/report" and desk.now == 20:
            desk.settings.auth.client_id = "corrected"
        return await normal(request)

    desk.respond = gateway
    await desk.run(monkeypatch)
    assert len(desk.devices) == (2 if status == 401 else 1)
    assert desk.renewals[:1] == [10]
    assert [t for t in desk.renewals if t < 20] == ([10, 10] if status == 401 else [10])
    assert 20 <= desk.renewals[-2] <= 21
    assert desk.renewals[-1] == desk.renewals[-2] + 10
    message = capsys.readouterr().err
    assert "renew" in message and "paused" in message and str(status) in message
    assert "never log gateway body" not in message


@pytest.mark.asyncio
async def test_no_auth_exchange_when_a_retry_cannot_finish_in_time(monkeypatch):
    desk = LeaseDesktop(httpx.Response(401), validity=50)
    await desk.run(monkeypatch)
    assert desk.renewals == [10]
    assert len(desk.devices) == 1
    assert desk.completions == [35]


@pytest.mark.asyncio
@pytest.mark.parametrize("validity,cancelled,attempts", [(15, 15, [10]), (120, 50, [10, 52, 62])])
async def test_slow_renewal_ends_at_the_earlier_of_expiry_and_http_budget(monkeypatch, validity, cancelled, attempts):
    stopped = []

    async def stalled():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(desk.now)

    desk = LeaseDesktop(stalled, validity=validity, duration=70)
    await desk.run(monkeypatch)
    assert stopped == [cancelled]
    assert desk.renewals == attempts
    assert desk.receipts[0][0] == 70


@pytest.mark.asyncio
async def test_expiry_stops_a_pending_window_observation_without_delaying_receipt(monkeypatch):
    desk = LeaseDesktop(interval=10, validity=12, duration=9)
    normal = desk.respond
    observations = []

    async def gateway(request):
        if request.url.path == "/publish-task/profile-lease/complete":
            return httpx.Response(200, json={"idle": True})
        if request.url.path == "/browser/pids/alive":
            observations.append(desk.now)
            await asyncio.sleep(5)
            return httpx.Response(200, json={"success": True, "data": []})
        return await normal(request)

    desk.respond = gateway
    simulate_cli(monkeypatch, desk.command)
    await desk.run_for(monkeypatch, 16)
    assert observations == [9]
    assert [t for t, _ in desk.receipts] == [12]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [0, -1, True, "bad"])
async def test_invalid_renewal_interval_does_not_launch_a_cli_or_spin(monkeypatch, interval):
    desk = LeaseDesktop(interval=interval, duration=1)
    await desk.run(monkeypatch)
    assert desk.calls == desk.renewals == []


@pytest.mark.asyncio
async def test_renewal_reply_racing_cli_exit_cannot_hold_up_receipt(monkeypatch):
    async def renewal():
        await asyncio.sleep(10)
        return httpx.Response(200, json={"expiresAt": expiry(100)})

    desk = LeaseDesktop(renewal, duration=20)
    await desk.run(monkeypatch)
    assert desk.renewals == [10]
    assert desk.completions == [20]
    assert [t for t, _ in desk.receipts] == [20]


@pytest.mark.asyncio
@pytest.mark.parametrize("skew", [-180, 180], ids=["desktop-slow", "desktop-fast"])
@pytest.mark.parametrize("delivery", ["late-claim", "late-renewal", "confirmed-renewal"])
async def test_only_database_time_and_elapsed_requests_define_grant_lifetime(monkeypatch, skew, delivery):
    desk = LeaseDesktop(interval=5, validity=12, duration=22)
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/publish-task/claim" and not desk.assigned:
            record = (await normal(request)).json()["task"]
            record.update(claimedAt=expiry(-skew), leaseExpiresAt=expiry(12 - skew))
            await asyncio.sleep(13 if delivery == "late-claim" else 2)
            return httpx.Response(200, json={"task": record})
        if request.url.path.endswith("/renew"):
            desk.renewals.append(desk.now)
            if len(desk.renewals) > 1:
                return httpx.Response(503)
            expires = expiry(12 - skew)
            await asyncio.sleep(6 if delivery == "late-renewal" else 1)
            # Legacy renewals return only the new absolute database expiry.
            return httpx.Response(200, json={"expiresAt": expires})
        return await normal(request)

    desk.respond = gateway
    simulate_cli(monkeypatch, desk.command)
    await desk.run_for(monkeypatch, 40)
    assert desk.calls == ([] if delivery == "late-claim" else [["tiktok", "check"]])
    assert desk.renewals == {"late-claim": [], "late-renewal": [7], "confirmed-renewal": [7, 13]}[delivery]
    assert desk.completions == []
    if delivery != "late-claim":
        assert [t for t, _ in desk.receipts] == [24]


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_ms", ["4000", "99999", "-4000", "invalid"])
async def test_poll_wait_hint_cannot_hide_a_reply_delayed_past_expiry(monkeypatch, wait_ms):
    desk = LeaseDesktop(interval=1, validity=3)
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/publish-task/claim" and not desk.assigned:
            await asyncio.sleep(4)
            reply = await normal(request)
            reply.headers["X-SAU-Claim-Wait-Ms"] = wait_ms
            await asyncio.sleep(4)
            return reply
        return await normal(request)

    desk.respond = gateway
    await desk.run(monkeypatch)
    assert desk.calls == desk.renewals == []


@pytest.mark.asyncio
@pytest.mark.parametrize("script", [
    "exit 7",
    '(sleep 1.4; echo late > "$1") </dev/null >/dev/null 2>&1 & exit 7',
])
async def test_external_wrapper_cannot_leave_a_command_behind(tmp_path, script):
    import os
    import sys
    from uuid import uuid4

    from sau_worker.children import Children, Deadline
    from sau_worker.leases import Grant

    if os.name != "posix":
        pytest.skip("POSIX shell wrapper")
    children = Children(tmp_path)
    output = tmp_path / "after-expiry"
    grant = Grant(Deadline.now().after(1), tmp_path)

    def launch():
        args = ["/bin/sh", "-c", script, "wrapper", str(output)]
        with children.launch(str(uuid4()), (sys.executable,), args, dict(os.environ),
                             grant=grant, external=True) as proc:
            proc.communicate(timeout=5)
            return proc.returncode

    assert await asyncio.to_thread(launch) == 7
    await asyncio.sleep(1.6)
    assert grant.remaining <= 0
    assert not output.exists()
    assert children.count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after,exchanges,renewals", [
    ("5", [0, 10, 16], [10, 16, 26]),
    ("45", [0, 10], [10]),
])
async def test_renewal_reauthentication_respects_remaining_grant(monkeypatch, retry_after, exchanges, renewals):
    desk = LeaseDesktop(httpx.Response(401))
    normal = desk.respond
    times = []

    async def gateway(request):
        if request.url.path == "/session":
            times.append(desk.now)
            if len(times) == 2:
                return httpx.Response(503, headers={"Retry-After": retry_after})
        return await normal(request)

    desk.respond = gateway
    await desk.run(monkeypatch)
    assert times == exchanges
    assert desk.renewals == renewals
    assert [t for t, _ in desk.receipts] == [35]
