"""Signed desktop claims through loopback HTTPS and a disposable Gateway schema."""
import asyncio
import json
import ssl
import sys

import httpx
import pytest

from dispatch_fixture import dispatch
from test_targeted_dispatch import waiting
from gateway_fixture import credentials, tls_ingress
from sau_worker import __version__
from sau_worker.worker import Settings, Worker


@pytest.mark.asyncio
async def test_signed_long_poll_keeps_task_empty_and_self_check_contracts(gateway, tmp_path):
    claims = []

    async def observe(response):
        if response.request.url.path == "/publish-task/claim":
            await response.aread()
            claims.append((json.loads(response.request.content), response.json()))

    with tls_ingress(gateway.public.base_url.port, tmp_path) as (public, ca):
        settings = Settings.from_env({**credentials(), "SAU_GATEWAY_URL": str(public.base_url),
                                      "SAU_DEV_CHROME_ALIASES": "first,second"})
        settings.cli = (sys.executable, "-c",
                        f"import sys; print('sau {__version__}' if '--version' in sys.argv else 'valid')")
        async with httpx.AsyncClient(trust_env=False, verify=ssl.create_default_context(cafile=ca),
                                     event_hooks={"response": [observe]}) as client:
            worker = Worker(settings, client)
            await worker.report()
            assert await worker.claim(0) is None
            assert await worker.claim(15) is None
            task = {"workflowId": "normal", "platform": "tiktok", "action": "check",
                    "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "first"}
            gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
            claimed = await worker.claim()
            assert claimed["task"] == task and claimed["sessionId"] == worker.session_id
            assert (await worker.finish(claimed))["state"] == "succeeded"

            checker = Worker(settings, client, self_check=True)
            checked = await checker.check("local-chrome", "second", "tiktok")
            assert checked["state"] == "succeeded"

    assert [body["waitSeconds"] for body, _ in claims[:2]] == [0, 15]
    assert [reply for _, reply in claims[:2]] == [{"task": None}, {"task": None}]
    assert 25 <= claims[2][0]["waitSeconds"] <= 30
    assert claims[2][1] == {"task": claimed}
    assert claims[3][0] == {"sessionId": checker.session_id, "waitSeconds": 5, "acceptPreparation": False}
    assert claims[3][1]["task"]["workflowId"] == checked["workflowId"]


@pytest.fixture
def short_lease(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "3")
    monkeypatch.setenv("GATEWAY_TARGETED_WAKEUPS", "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_poll_waiting_longer_than_validity_can_still_execute_a_fresh_grant(short_lease, dispatch, legacy):
    if legacy:
        async def omit_wait(response):
            response.headers.pop("X-SAU-Claim-Wait-Ms", None)
        dispatch.client.event_hooks["response"].append(omit_wait)
    worker = dispatch.worker("window")
    await worker.report()
    async with waiting(dispatch, worker.claim(25)) as (poll,):
        await asyncio.sleep(4)
        task = {"workflowId": "fresh", "platform": "tiktok", "action": "check",
                "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "window"}
        dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
        claimed = await asyncio.wait_for(poll, timeout=3)
        assert (await worker.finish(claimed))["state"] == "succeeded"
