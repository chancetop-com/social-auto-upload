"""Claim retry timelines at the signed desktop HTTP boundary."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import formatdate
import json
import random
import subprocess
import time

import httpx
import pytest

from sau_worker import __version__
from sau_worker.worker import Worker
from test_polling import Desktop, simulate_cli


class ClaimDesktop(Desktop):
    def __init__(self, *responses, **env):
        super().__init__(WORKER_CLAIM_WAIT_SECONDS="15", **env)
        self.responses = iter(responses)
        self.attempts = []

    async def respond(self, request):
        if request.url.path == "/publish-task/claim":
            self.attempts.append(self.now)
            response = next(self.responses, None)
            if isinstance(response, Exception):
                raise response
            if callable(response):
                return response()
            if response is not None:
                return response
        return await super().respond(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("fraction,expected", [
    (0, [0] * 10),
    (.5, [0, 1, 3, 7, 15, 31, 61, 91, 91, 92]),
    (1, [0, 2, 6, 14, 30, 62, 122, 182, 182, 184]),
])
async def test_claim_retries_beyond_the_cap_until_an_empty_claim_resets_it(monkeypatch, fraction, expected):
    monkeypatch.setattr(random, "uniform", lambda low, high: low + fraction * (high - low))
    desk = ClaimDesktop(
        httpx.NetworkError("offline"), httpx.ConnectError("DNS lookup failed"), httpx.ConnectTimeout("connection timed out"),
        httpx.Response(502), httpx.Response(503), httpx.Response(504), httpx.ReadTimeout("read timed out"),
        httpx.Response(200, json={"task": None}), httpx.Response(502),
    )
    await desk.run_for(monkeypatch, expected[-1] + 1)
    assert desk.attempts == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("hint,expected", [
    ("90", 91), ("date", 91), ("1", 3), ("0", 3),
    (None, 2), ("garbage", 2), ("-1", 2), ("2.5", 2),
    ("Wed, 21 Oct 2037 07:28:00 NOT-A-TIMEZONE", 2),
])
async def test_claim_waits_for_the_later_deadline_then_staggers(monkeypatch, status, hint, expected):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)

    def throttled():
        value = formatdate(time.time() + 90, usegmt=True) if hint == "date" else hint
        return httpx.Response(status, headers={} if value is None else {"Retry-After": value})

    desk = ClaimDesktop(throttled)
    await desk.run_for(monkeypatch, expected + 1)
    assert desk.attempts == [0, expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 422])
async def test_invalid_claim_pauses_until_configuration_changes(monkeypatch, capsys, status):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = ClaimDesktop(httpx.Response(status, text="untrusted response"), WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    normal = desk.respond

    async def gateway(request):
        if request.url.path == "/session/report" and desk.now == 10:
            if status == 403:
                desk.settings.auth.client_id = "corrected"
            else:
                desk.settings.polling = replace(desk.settings.polling, claim_wait=12)
        return await normal(request)

    desk.respond = gateway
    await desk.run_for(monkeypatch, 16)
    assert desk.attempts[0] == 0 and 10 <= desk.attempts[1] <= 11
    assert len(desk.attempts) == 2
    assert [t for t, _ in desk.reports] == [0, 5, 10, 15]
    message = capsys.readouterr().err
    assert "claim" in message and "paused" in message and str(status) in message
    assert "untrusted response" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["claim", "exchange", None])
async def test_unauthorized_claim_reauthenticates_once_before_pausing(monkeypatch, capsys, failure):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = ClaimDesktop(httpx.Response(401), httpx.Response(401 if failure == "claim" else 200, json={"task": None}),
                        WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    normal = desk.respond
    exchanges, claimed_with = [], []
    issued = "10000000-0000-4000-8000-000000000001"

    async def gateway(request):
        if request.url.path == "/session":
            assert request.headers["x-hmac"]
            exchanges.append(desk.now)
            if len(exchanges) > 1:
                return httpx.Response(401 if failure == "exchange" else 201, json={"token": issued})
        if request.url.path == "/publish-task/claim":
            claimed_with.append(request.headers["x-session-token"])
        return await normal(request)

    desk.respond = gateway
    await desk.run_for(monkeypatch, 11)
    assert exchanges == [0, 0]
    assert [t for t, _ in desk.reports] == [0, 5, 10]
    message = capsys.readouterr().err
    if failure:
        assert desk.attempts == ([0] if failure == "exchange" else [0, 0])
        assert "claim" in message and "paused" in message and "401" in message
    else:
        assert desk.attempts == [0, 0, 0]
        assert not message
    assert all(token == issued for token in claimed_with[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"task": False}, {"task": {}}, {"task": {"workflowId": "job"}}])
async def test_successful_http_status_alone_cannot_reset_claim_retries(monkeypatch, payload):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = ClaimDesktop(httpx.Response(502), httpx.Response(200, json=payload))
    await desk.run_for(monkeypatch, 7)
    assert desk.attempts == [0, 2, 6]


@pytest.mark.asyncio
async def test_valid_job_resets_claim_delay_while_other_successes_do_not(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    task = {"workflowId": "item", "provider": "bitbrowser", "profileId": "one",
            "action": "check", "platform": "tiktok", "requiredCapability": "tiktok.check"}

    def expiry(seconds=900):
        return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()

    def assignment():
        return httpx.Response(200, json={"task": {
            "workflowId": "item", "task": task, "leaseGrantId": "10000000-0000-4000-8000-000000000001",
            "claimedAt": expiry(0), "leaseExpiresAt": expiry(), "renewAfterSeconds": 2,
        }})

    desk = ClaimDesktop(httpx.Response(502), assignment, httpx.Response(503),
                        httpx.Response(502), httpx.Response(504), WORKER_MAX_CONCURRENCY="2",
                        WORKER_HEARTBEAT_INTERVAL_SECONDS="3", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="3")
    normal = desk.respond
    renewals, receipts = [], []

    async def gateway(request):
        path = request.url.path
        if path == "/publish-task/profile-lease/renew":
            renewals.append(desk.now)
            return httpx.Response(200, json={"expiresAt": expiry()})
        if path == "/publish-task/profile-lease/complete":
            return httpx.Response(200, json={"idle": False})
        if path == "/publish-task/result":
            assert json.loads(request.content)["receipt"]["platformLogin"] == "valid"
            receipts.append(desk.now)
            return httpx.Response(200, json={})
        return await normal(request)

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        assert args[:2] == ["tiktok", "check"]
        await asyncio.sleep(5)
        return subprocess.CompletedProcess(args, 0, "valid", "")

    desk.respond = gateway
    simulate_cli(monkeypatch, command)
    await desk.run_for(monkeypatch, 17)
    assert desk.attempts == [0, 2, 2, 4, 8, 16]
    assert renewals == [4, 6] and receipts == [7]
    assert desk.bit == [0, 3, 6, 9, 12, 15]
    assert any(8 < t < 16 for t, _ in desk.reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 403])
async def test_drain_interrupts_pending_claim_waits(monkeypatch, status):
    desk = ClaimDesktop(httpx.Response(status, headers={"Retry-After": "120"}))
    monkeypatch.setattr(Worker, "draining", property(lambda worker: desk.now >= 5))
    await desk.run_for(monkeypatch, 9)
    assert desk.attempts == [0]
    assert [(t, report["freeSlots"]) for t, report in desk.reports] == [(0, 1), (5, 0)]


@pytest.mark.asyncio
async def test_corrected_credentials_can_exchange_again_without_resetting_backoff(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = ClaimDesktop(httpx.Response(502), httpx.Response(401), httpx.Response(401),
                        httpx.Response(401), httpx.Response(503), WORKER_HEARTBEAT_INTERVAL_SECONDS="5")
    normal = desk.respond
    exchanges = []

    async def gateway(request):
        if request.url.path == "/session":
            exchanges.append(desk.now)
        if request.url.path == "/session/report" and desk.now == 5:
            desk.settings.auth.client_id = "corrected"
        return await normal(request)

    desk.respond = gateway
    await desk.run_for(monkeypatch, 12)
    assert exchanges[:2] == [0, 2]
    assert len(exchanges) == 3 and 5 <= exchanges[2] <= 6
    corrected = exchanges[2]
    assert desk.attempts == [0, 2, 2, corrected, corrected, corrected + 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"renewAfterSeconds": 0}, {"renewAfterSeconds": -1}, {"renewAfterSeconds": True},
    {"renewAfterSeconds": "bad"}, {"renewAfterSeconds": .001}, {"renewAfterSeconds": 900},
    {"renewAfterSeconds": 901}, {"leaseExpiresAt": "bad"}, {"leaseGrantId": ""},
    {"claimedAt": "2030-01-01T00:00:00Z"}, {"claimedAt": "2030-01-01T00:00:01Z"},
])
async def test_bad_grant_does_not_reset_claim_backoff_or_start_a_command(monkeypatch, invalid):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    task = {"workflowId": "item", "provider": "bitbrowser", "profileId": "one",
            "action": "check", "platform": "tiktok", "requiredCapability": "tiktok.check"}
    record = {"workflowId": "item", "task": task, "leaseGrantId": "10000000-0000-4000-8000-000000000001",
              "claimedAt": "2029-12-31T23:45:00Z", "leaseExpiresAt": "2030-01-01T00:00:00Z",
              "renewAfterSeconds": 2, **invalid}
    calls = []

    async def command(args, *pos, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"sau {__version__}", "")
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "valid", "")

    desk = ClaimDesktop(httpx.Response(502), httpx.Response(200, json={"task": record}), httpx.Response(503))
    simulate_cli(monkeypatch, command)
    await desk.run_for(monkeypatch, 15)
    assert desk.attempts == [0, 2, 6, 14]
    assert calls == []
