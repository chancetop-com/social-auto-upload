"""Signed Worker request timelines during a Gateway outage."""
import asyncio
import random

import httpx
import pytest

from test_polling import Desktop, PublishingDesktop, provider, simulate_cli


@pytest.mark.asyncio
async def test_simultaneous_failures_keep_one_recovery_timeline_and_claim_history(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: (low + high) / 2)
    desk = Desktop(WORKER_CLAIM_WAIT_SECONDS="2", WORKER_HEARTBEAT_INTERVAL_SECONDS="5",
                   WORKER_PROFILE_SYNC_INTERVAL_SECONDS="2", ADSPOWER_API_KEY="ads")
    desk.failed_claims = {0, 1, 3, 96}
    desk.failed_reports = range(5, 96)
    desk.bit_removed = {8, 12, 22, 94, 96}
    await desk.run_for(monkeypatch, 105)

    assert [t for t, _ in desk.reports] == [0, 5, 6, 8, 12, 20, 36, 66, 96, 98, 100, 105]
    assert not provider(dict(desk.reports)[96], "bitbrowser")["profiles"]
    assert provider(dict(desk.reports)[96], "adspower")["profiles"]
    assert [t for t, _ in desk.claims] == [0, 1, 3, 96, 104]
    assert len({body["sessionId"] for _, body in desk.reports}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 422])
async def test_invalid_report_waits_for_corrected_auth_or_inventory(monkeypatch, capsys, status):
    desk = Desktop(ADSPOWER_API_KEY="ads", WORKER_PROFILE_SYNC_INTERVAL_SECONDS="2")
    normal = desk.respond
    exchanges = []
    if status in (400, 422):
        desk.bit_removed = range(10, 20)

    async def gateway(request):
        path = request.url.path
        if path == "/session":
            exchanges.append(desk.now)
        if path == "/browser/list" and desk.now == 10 and status in (401, 403):
            desk.settings.auth.client_id = "corrected"
        response = await normal(request)
        if path == "/session/report" and desk.now < 10:
            return httpx.Response(status, text="untrusted reply")
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 15)
    reports = [t for t, _ in desk.reports]
    assert exchanges == ([0, 0] if status == 401 else [0])
    assert reports[:-1] == ([0, 0] if status == 401 else [0])
    assert 10 <= reports[-1] <= 11
    assert desk.claims == [(reports[-1], 15)]
    message = capsys.readouterr().err
    assert "report" in message and "paused" in message and str(status) in message
    assert "untrusted reply" not in message


@pytest.mark.asyncio
async def test_corrected_access_rechecks_windows_that_disappeared_while_paused(monkeypatch):
    desk = Desktop(ADSPOWER_API_KEY="ads")
    desk.bit_offline = range(1, 16)
    normal = desk.respond

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/report" and desk.now == 0:
            asyncio.get_running_loop().call_later(10, setattr, desk.settings.auth, "client_id", "corrected")
            return httpx.Response(403)
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 15)
    recovered = desk.reports[1][1]
    assert not provider(recovered, "bitbrowser")["available"]
    assert provider(recovered, "adspower")["profiles"]
    assert desk.claims == [(10, 15)]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [{}, {"error": "failed"}, {"reportSequence": 1}, {"reportSequence": 2.0},
                                   {"sessionId": "another-session"}])
async def test_acknowledgement_must_belong_to_the_recovery_report(monkeypatch, stale):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = Desktop()
    normal = desk.respond
    desk.failed_reports = {0}

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/report" and desk.now == 2:
            return httpx.Response(200, json=stale)
        return response

    desk.respond = gateway
    await desk.run_for(monkeypatch, 7)
    assert [t for t, _ in desk.reports] == [0, 2, 6]
    assert desk.claims == [(6, 15)]


@pytest.mark.asyncio
async def test_capacity_change_before_recovery_ack_requires_the_latest_report(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = PublishingDesktop()
    desk.failed_reports = {5}
    normal = desk.respond

    async def authorize():
        await asyncio.sleep(2)

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/report" and desk.now in (7, 9):
            await asyncio.sleep(2)
        return response

    desk.authorize = authorize
    desk.respond = gateway
    await desk.publish(monkeypatch)
    assert desk.executions == [8]
    assert [(t, body["freeSlots"]) for t, body in desk.reports if 5 < t < 11] == [(6, 1), (7, 1), (9, 2)]
    assert min(t for t, _ in desk.claims if t > 5) == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("preflight_fails, recovery", [(False, 96), (True, 97)])
async def test_overlapping_retry_after_windows_share_one_recovery_deadline(
        monkeypatch, preflight_fails, recovery):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    desk = PublishingDesktop()
    normal = desk.respond

    async def gateway(request):
        response = await normal(request)
        if request.url.path == "/session/report":
            if desk.now == 5 or (preflight_fails and desk.now == 6):
                return httpx.Response(429, headers={"Retry-After": "90"})
            if desk.now == recovery:
                return httpx.Response(503)
        return response

    desk.respond = gateway
    simulate_cli(monkeypatch, desk.command)
    await desk.run_for(monkeypatch, 106)
    retry = 105 if preflight_fails else 100
    assert [t for t, _ in desk.reports if 5 <= t <= retry] == [5, 6, recovery, retry]
    assert min(t for t, _ in desk.claims if t > 5) == retry
    assert desk.executions == ([] if preflight_fails else [6])
