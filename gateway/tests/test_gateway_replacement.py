"""Compatible gateway replacement with disposable storage and signed loopback workers."""
import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
import json
import multiprocessing
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import time
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from dispatch_fixture import dispatch
from retiring_gateway_process import serve
from test_profile_leases import enqueue_check
from test_publish_api import postiz, video
from test_recovery import wait_until_cutoff
from test_worker_profile_takeover import paired_cli, provider_api, wait_for_file


COMPATIBLE_REVISION = "47d6cf5c9b7223d7d46155402a7e4105cf5c5740"


@pytest.fixture(params=[None, COMPATIBLE_REVISION], ids=["current", "compatible-47d6cf5c"])
def retiring_source(request, tmp_path):
    if not request.param:
        return None
    # Load only the previously reviewed gateway package, never a live checkout.
    tree = subprocess.check_output(
        ["git", "--no-replace-objects", "archive", "--format=zip", request.param,
         "--", ":(glob)gateway/sau_gateway/**/*.py"],
        cwd=Path(__file__).resolve().parents[2], env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )
    with ZipFile(BytesIO(tree)) as source:
        source.extractall(tmp_path)
    return tmp_path / "gateway"


@asynccontextmanager
async def retiring_gateway(tls, source=None):
    # Uvicorn installs signal handlers only in the main thread of a process.
    with socket.create_server(("127.0.0.1", 0)) as public, socket.create_server(("127.0.0.1", 0)) as private:
        urls = [f"https://127.0.0.1:{s.getsockname()[1]}" for s in (public, private)]
        child = multiprocessing.get_context("spawn").Process(target=serve, args=(public, private, tls, source))
        child.start()
    try:
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=tls[0]), trust_env=False) as client:
            until = time.monotonic() + 10
            for url in urls:
                while True:
                    assert child.is_alive() and time.monotonic() < until
                    try:
                        if (await client.get(url + "/health-check")).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(.03)
            yield urls[0], client
        await asyncio.to_thread(child.join, 30)
        assert child.exitcode in (0, -signal.SIGTERM)
    finally:
        if child.is_alive():
            child.kill()
        child.join(5)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_type", ["claim", "start"])
async def test_sigterm_refuses_new_work_and_closes_an_idle_poll(dispatch, postiz, request_type):
    worker = dispatch.worker("operator-approved")
    idle = dispatch.worker("idle")
    api = dispatch.api.internal
    async with retiring_gateway(dispatch.tls) as (retiring, client):
        for desktop in (worker, idle):
            desktop.settings.gateway = retiring
            desktop.client = client
            await desktop.report()
        task = video("handover/" + request_type)
        postiz[1]["task"] = task
        api.post("/internal/occurrences", json=task).raise_for_status()
        body = {"sessionId": worker.session_id, "waitSeconds": 0}
        if request_type == "start":
            claim = await worker.claim(0)
            body = {"sessionId": worker.session_id, "workflowId": task["workflowId"], "preparedMedia": task["media"]}

        def last_contact():
            return api.get("/internal/sessions/" + idle.session_id).raise_for_status().json()["lastContactAt"]

        before = last_contact()
        poll = asyncio.create_task(idle.claim(30))
        try:
            async with asyncio.timeout(5):
                while last_contact() == before:
                    await asyncio.sleep(.02)
            assert not poll.done()
            response = await client.post(
                retiring + "/publish-task/" + request_type, headers={"x-test-retire": "1"},
                auth=worker.settings.auth, json=body)
            assert response.status_code == 503
            assert await asyncio.wait_for(poll, 8) is None
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    assert not postiz[0] and not dispatch.uploads()
    current = api.get("/internal/occurrences/" + task["workflowId"]).raise_for_status().json()
    for desktop in (worker, idle):
        desktop.settings.gateway = str(dispatch.api.public.base_url)
        desktop.client = dispatch.client
    assert await idle.claim(0) is None
    if request_type == "claim":
        assert current["state"] == "pending"
        assert (await worker.claim(0))["task"] == task
    else:
        assert current["state"] == "claimed" and current["leaseGrantId"] == claim["leaseGrantId"]
        assert await worker.claim(0) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["publish", "profile", "session"])
async def test_self_check_only_accepts_the_requested_check_and_profile(dispatch, mismatch):
    # An incompatible peer could echo the check ID but return a different task.
    # The real Gateway behind the transport still validates the signed session.
    requests = []

    async def incompatible_peer(request):
        requests.append(request.url.path)
        response = await dispatch.client.send(request)
        if request.url.path != "/publish-task/claim":
            return response
        record = response.json()["task"]
        if mismatch == "publish":
            record["task"] = video(record["workflowId"])
        elif mismatch == "profile":
            record["task"]["profileId"] = "other"
        else:
            record["sessionId"] = str(uuid4())
        return httpx.Response(200, json={"task": record})

    checker = dispatch.worker("operator-approved,other", self_check=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(incompatible_peer)) as client:
        checker.client = client
        with pytest.raises(RuntimeError):
            await checker.check("local-chrome", "operator-approved", "tiktok")
    assert "/publish-task/claim" in requests
    assert "/publish-task/start" not in requests
    assert "/publish-task/result" not in requests
    assert not dispatch.uploads()


@pytest.fixture
def short_intervals(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_RESULT_TIMEOUT_SECONDS", "3")


@pytest.mark.asyncio
async def test_active_command_renews_on_replacement_and_settles_once_after_lost_ack(
        short_intervals, postiz, dispatch, tmp_path, gateway_env, retiring_source):
    api = dispatch.api.internal
    renewed = asyncio.Event()
    receipts = []

    async def watch_replacement(response):
        path = response.request.url.path
        if path == "/publish-task/profile-lease/renew":
            response.raise_for_status()
            await response.aread()
            assert json.loads(response.request.content) == identity
            assert response.json()["expiresAt"] > original["leaseExpiresAt"]
            renewed.set()
        elif path == "/publish-task/result" and not receipts:
            response.raise_for_status()
            await response.aread()
            receipts.append(json.loads(response.request.content))
            raise httpx.ReadError("lost acknowledgement", request=response.request)

    dispatch.client.event_hooks["response"].append(watch_replacement)
    with provider_api(False) as (provider, opened):
        settings = {"BITBROWSER_API_BASE": provider, "BITBROWSER_API_KEY": "fixture"}
        peer = dispatch.worker("", **settings)
        await peer.report()
        owner = dispatch.worker("", **settings)
        owner.settings.cli = (sys.executable, str(paired_cli(tmp_path)), "A")
        running = None
        try:
            async with retiring_gateway(dispatch.tls, retiring_source) as (retiring, client):
                owner.settings.gateway, owner.client = retiring, client
                await owner.report()
                task = dict(video("series/42"), provider="bitbrowser", profileId="shared")
                api.post("/internal/occurrences", json=task).raise_for_status()
                postiz[1]["task"] = task
                original = await owner.claim(0)
                identity = {k: original[k] for k in ("sessionId", "workflowId", "leaseGrantId")}
                running = asyncio.create_task(owner.finish(original))
                await wait_for_file(tmp_path / "A.waiting")
                owner.settings.gateway, owner.client = str(dispatch.api.public.base_url), dispatch.client
                response = await client.post(
                    retiring + "/publish-task/claim", headers={"x-test-retire": "1"},
                    auth=owner.settings.auth, json={"sessionId": owner.session_id, "waitSeconds": 0})
                if retiring_source and response.status_code == 200:
                    # The previous server may finish a poll before its shutdown
                    # callback runs. It must not assign any new work.
                    assert response.json()["task"] is None
                else:
                    assert response.status_code == 503

            await owner.report_session()
            await asyncio.wait_for(renewed.wait(), 5)
            await wait_until_cutoff(gateway_env, original["resultDeadlineAt"])
            lookup = "/internal/occurrences/series/42"
            pending = api.get(lookup).raise_for_status().json()
            assert pending["state"] == "unknown" and pending["receipt"] is None
            assert pending["sessionId"] == owner.session_id and pending["task"] == task
            assert pending["leaseGrantId"] == original["leaseGrantId"]
            assert api.post("/internal/occurrences", json=task).raise_for_status().json() == pending
            enqueue_check(dispatch.api, "next-check")
            assert await peer.claim(0) is None  # The original profile is still in use.

            (tmp_path / "A.finish").touch()
            with pytest.raises(httpx.ReadError, match="lost acknowledgement"):
                await asyncio.wait_for(running, 5)
            settled = api.get(lookup).raise_for_status().json()
            assert settled["workflowId"] == "series/42" and settled["state"] == "succeeded"
            assert settled["resultDeadlineAt"] == original["resultDeadlineAt"]
            assert settled["receiptHistory"] == [{"outcome": "published", "exitCode": 0, "cliInvoked": True}]
            assert await owner.post("/publish-task/result", receipts[0]) == settled
            assert api.get(lookup).raise_for_status().json() == settled
            check = await peer.claim(0)
            assert check["workflowId"] == "next-check" and check["leaseGrantId"] != original["leaseGrantId"]
            assert (await peer.finish(check))["receipt"]["platformLogin"] == "valid"
            assert await owner.claim(0) is None and await peer.claim(0) is None
            assert opened == ["A"] and len(postiz[0]) == 1 and not dispatch.uploads()
        finally:
            if running and not running.done():
                (tmp_path / "A.finish").touch()
                await asyncio.gather(running, return_exceptions=True)
