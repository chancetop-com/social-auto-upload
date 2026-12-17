"""Exercise a signed claim challenge through the disposable HTTPS ingress."""
import asyncio
from contextlib import suppress
import json
import ssl
import sys

import httpx
import pytest

from gateway_fixture import credentials, tls_ingress
from sau_worker import __version__
from sau_worker.worker import Settings, Worker


@pytest.mark.asyncio
async def test_claim_challenge_refreshes_auth_and_finishes_once_in_the_same_session(gateway, tmp_path):
    task = {"workflowId": "challenge", "platform": "tiktok", "action": "check",
            "requiredCapability": "tiktok.check", "provider": "local-chrome", "profileId": "first"}
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    challenges, claims, receipts = [], [], []
    completed = asyncio.Event()

    async def expire_first_signature(request):
        if request.url.path == "/publish-task/claim" and not claims:
            request.headers["x-timestamp"] = "0"

    async def observe(response):
        path = response.request.url.path
        if path == "/session":
            challenges.append(response.status_code)
        if path == "/publish-task/claim":
            claims.append((response.status_code, json.loads(response.request.content)["sessionId"]))
        if path == "/publish-task/result":
            await response.aread()
            receipts.append(response.json())
            completed.set()

    with tls_ingress(gateway.public.base_url.port, tmp_path) as (public, ca):
        settings = Settings.from_env({**credentials(), "SAU_GATEWAY_URL": str(public.base_url),
                                      "SAU_DEV_CHROME_ALIASES": "first"})
        settings.cli = (sys.executable, "-c",
                        f"import sys; print('sau {__version__}' if '--version' in sys.argv else 'valid')")
        hooks = {"request": [expire_first_signature], "response": [observe]}
        async with httpx.AsyncClient(trust_env=False, verify=ssl.create_default_context(cafile=ca),
                                     event_hooks=hooks) as client:
            worker = Worker(settings, client)
            polling = asyncio.create_task(worker.poll())
            try:
                await asyncio.wait_for(completed.wait(), timeout=8)
            finally:
                polling.cancel()
                with suppress(asyncio.CancelledError):
                    await polling

    assert challenges == [201, 201]
    assert claims[:2] == [(401, worker.session_id), (200, worker.session_id)]
    receipt, = receipts
    assert (receipt["workflowId"], receipt["sessionId"], receipt["state"]) == (
        "challenge", worker.session_id, "succeeded")
