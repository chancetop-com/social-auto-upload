"""Worker configuration and full outbound snapshots, using Local API wire fixtures."""
import json
from pathlib import Path
import sys

import httpx
import pytest

from sau_worker.worker import Settings, Worker
from gateway_credentials import CLIENT_ENV, assert_signed_post


def test_desktop_defaults_and_local_override():
    defaults = Settings.from_env(CLIENT_ENV)
    assert defaults.gateway == "https://publish-task-gateway-web-api.connexup-dev.net"
    assert defaults.capacity == 1
    assert Path(defaults.cli[0]).is_absolute()
    local = Settings.from_env({**CLIENT_ENV, "SAU_GATEWAY_URL": "http://127.0.0.1:8080",
                               "WORKER_MAX_CONCURRENCY": "3", "SAU_CLI_PATH": sys.executable})
    assert (local.gateway, local.capacity, local.cli) == ("http://127.0.0.1:8080", 3, (sys.executable,))
    with pytest.raises(ValueError):
        Settings.from_env({**CLIENT_ENV, "SAU_GATEWAY_URL": "http://example.com"})


@pytest.mark.asyncio
async def test_reconnect_reports_pages_additions_removals_and_one_provider_offline(tmp_path):
    snapshots = []
    changed = False
    def endpoint(request):
        body = json.loads(request.content)
        if request.url.host == "gateway.test":
            assert_signed_post(request)
            assert "local-token" not in request.content.decode()
            snapshots.append(body)
            return httpx.Response(200, json={"lastContactAt": "2026-01-01T00:00:00Z"})
        assert {"x-client-id", "x-hmac", "x-timestamp"}.isdisjoint(request.headers)
        page = body["page"]
        if request.url.path == "/browser/list":
            assert request.headers["x-api-key"] == "local-token-bit"
            assert "authorization" not in request.headers
            size = body["pageSize"]
            if changed:
                return httpx.Response(503)
            ids = [str(i) for i in range(size)] if page == 0 else ["last"]
            return httpx.Response(200, json={"success": True, "data": {"list": [{"id": i, "name": i} for i in ids]}})
        assert request.url.path == "/api/v2/browser-profile/list"
        assert request.headers["Authorization"] == "Bearer local-token-ads"
        size = body["limit"]
        ids = [str(i) for i in range(size)] if page == 1 else ["added" if changed else "removed"]
        return httpx.Response(200, json={"code": 0, "data": {"list": [
            {"profile_id": i, "name": i, "password": "must-remain-local"} for i in ids]}})
    config = Settings.from_env({"SAU_GATEWAY_URL": "https://gateway.test", "SAU_CLI_PATH": str(tmp_path / "uninstalled-sau"),
                                **CLIENT_ENV,
                                "BITBROWSER_API_KEY": "local-token-bit", "ADSPOWER_API_KEY": "local-token-ads"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        worker = Worker(config, client)
        await worker.report()
        changed = True
        await worker.report()
        other = Worker(config, client)
        await other.report()
    assert snapshots[0]["sessionId"] == snapshots[1]["sessionId"] != snapshots[2]["sessionId"]
    providers = {p["provider"]: p for p in snapshots[0]["providers"]}
    assert {"profileId": "last", "name": "last"} in providers["bitbrowser"]["profiles"]
    updated = {p["provider"]: p for p in snapshots[1]["providers"]}
    assert updated["bitbrowser"] == {"provider": "bitbrowser", "available": False, "profiles": []}
    assert updated["adspower"]["profiles"][-1] == {"profileId": "added", "name": "added"}
    assert all(p["profileId"] != "removed" for p in updated["adspower"]["profiles"])
    assert "must-remain-local" not in str(snapshots)


@pytest.mark.asyncio
async def test_run_resends_full_session_after_connection_loss(tmp_path):
    reports = []
    class ObservedReconnect(Exception):
        pass

    def gateway(request):
        assert request.url.path == "/session"
        reports.append(json.loads(request.content))
        if len(reports) == 1:
            raise httpx.ConnectError("fixture offline", request=request)
        raise ObservedReconnect()

    config = Settings.from_env({"SAU_GATEWAY_URL": "https://gateway.test", "SAU_CLI_PATH": str(tmp_path / "uninstalled-sau"),
                                **CLIENT_ENV})
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        with pytest.raises(ObservedReconnect):
            await Worker(config, client).run()
    assert reports[0]["sessionId"] == reports[1]["sessionId"]
    assert reports[1]["providers"] == []
    assert reports[1]["capacity"] == reports[1]["freeSlots"] == 1
    assert "cliRelease" in reports[1]


def test_location_hub_signature_matches_bytes_sent(monkeypatch):
    # Fixed Location Hub vector includes TreeMap ordering, a repeated parameter,
    # Java whitespace and the exact JSON serialization including spaces.
    from sau_worker.auth import GatewayAuth
    monkeypatch.setattr("sau_worker.auth.time.time_ns", lambda: 1734345555123000000)
    url = ("https://example.test:8443/prefix/a%2Fb?"
           "z=%E4%B8%AD%2F%2B&b=%20&%EE%80%80=2&c=%C2%A0&%F0%90%80%80=1&a=Sam%27s+%28%21%2A%7E%29&z=other")
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as client:
        request = client.post(url, content='{ "caption":"雪" }'.encode(), auth=GatewayAuth.from_env(CLIENT_ENV)).request
    assert request.headers["x-hmac"] == "J3hdGakQ3aNbQWiGMwixK7dkywnlczCoID+Qzdzuwq8="
    assert request.headers["x-timestamp"] == "1734345555123"


def test_adopt_legacy_managed_install_replaces_previous_rollout_markers(tmp_path, monkeypatch):
    from uuid import uuid4
    from sau_worker import desktop, rollout
    from sau_worker.state import read, write

    root = tmp_path / "installed"
    state = root / "state"
    state.mkdir(parents=True)
    (state / "machine-id").write_text(CLIENT_ENV["SAU_CLIENT_ID"])
    program = root / "program"
    program.mkdir()
    write(program / "release.json", {"target": "macos-arm64", "revision": "a" * 40})
    (program / "package.sha256").write_text("a" * 64)
    prior = root / ".versions"
    (prior / "previous").mkdir(parents=True)
    (prior / "rollback").touch()
    image = tmp_path / "image"
    image.mkdir()
    batch = {"releaseId": str(uuid4()), "batchId": str(uuid4()), "target": "macos-arm64",
             "sha256": "b" * 64, "revision": "b" * 40}
    write(image / "release.json", batch)
    package = tmp_path / "approved.zip"
    package.write_bytes(b"approved fixture")
    # The installer applies its saved settings to the process environment.
    monkeypatch.setattr(desktop.os, "environ", {
        **CLIENT_ENV, "SAU_DEV_CHROME_ALIASES": "fixture", "SAU_VERIFIED_ARCHIVE": str(package),
    })
    monkeypatch.setattr(desktop, "drain", lambda root: None)
    monkeypatch.setattr(desktop, "verify_image", lambda image, batch: None)
    monkeypatch.setattr("sau_worker.supervisor.owner_directory", lambda: tmp_path)
    login = []
    monkeypatch.setattr(desktop, "native_login", lambda root, **action: login.append(action))

    def progress(request):
        assert_signed_post(request)
        assert request.url.path == "/session/release/progress"
        assert json.loads(request.content)["machineId"] == CLIENT_ENV["SAU_CLIENT_ID"]
        return httpx.Response(200, json={"active": True})

    auth = Settings.from_env(CLIENT_ENV).auth
    client = httpx.Client(base_url="https://gateway.test", transport=httpx.MockTransport(progress))
    monkeypatch.setattr(rollout, "release_agent", lambda root: rollout.ReleaseAgent(root, client, auth))
    assert desktop.adopt(root, image, batch) == 0
    assert read(state / "upgrade.json")["step"] == "validating"
    assert (prior / "switch").read_text() == batch["sha256"]
    assert not (prior / "rollback").exists() and not (prior / "previous").exists()
    assert (root / ".retired-release/rollback").exists()
    assert (prior / "next/package.sha256").read_text() == batch["sha256"]
    assert login == [{"remove": True}, {"start": True}]
