"""Signed desktop claims through loopback HTTPS and a disposable Gateway schema."""
import json
import ssl
import sys

import httpx
import pytest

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
