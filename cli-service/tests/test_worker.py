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


@pytest.mark.parametrize("name, value", [
    ("WORKER_CLAIM_WAIT_SECONDS", "31"),
    ("WORKER_CLAIM_WAIT_SECONDS", "0"),
    ("WORKER_HEARTBEAT_INTERVAL_SECONDS", "-1"),
    ("WORKER_HEARTBEAT_INTERVAL_SECONDS", "60"),
    ("WORKER_HEARTBEAT_INTERVAL_SECONDS", "120"),
    ("WORKER_PROFILE_SYNC_INTERVAL_SECONDS", "1.5"),
    ("WORKER_RETRY_INITIAL_SECONDS", "NaN"),
    ("WORKER_RETRY_MAX_SECONDS", "1"),
    ("WORKER_PROVIDER_RETRY_MAX_SECONDS", "1"),
])
def test_invalid_polling_settings_name_the_offending_variable(name, value):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({**CLIENT_ENV, name: value})


@pytest.mark.asyncio
async def test_reconnect_reports_pages_additions_removals_and_one_provider_offline(tmp_path):
    snapshots = []
    changed = False
    def endpoint(request):
        body = json.loads(request.content)
        if request.url.host == "gateway.test":
            if request.url.path == "/session":
                return httpx.Response(201, json={"token": CLIENT_ENV["SAU_SESSION_TOKEN"]})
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
async def test_claim_uses_configured_wait_unless_explicitly_overridden():
    waits = []

    def gateway(request):
        if request.url.path == "/session":
            return httpx.Response(201, json={"token": CLIENT_ENV["SAU_SESSION_TOKEN"]})
        waits.append(json.loads(request.content)["waitSeconds"])
        return httpx.Response(200, json={"task": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        await Worker(Settings.from_env(CLIENT_ENV), client).claim()
        worker = Worker(Settings.from_env({**CLIENT_ENV, "WORKER_CLAIM_WAIT_SECONDS": "30"}), client)
        await worker.claim()
        await worker.claim(5)
        await worker.claim(0)
    assert waits == [15, 30, 5, 0]


@pytest.mark.asyncio
async def test_run_resends_full_session_after_connection_loss(tmp_path):
    reports = []
    class ObservedReconnect(Exception):
        pass

    def gateway(request):
        if request.url.path == "/session":
            return httpx.Response(201, json={"token": CLIENT_ENV["SAU_SESSION_TOKEN"]})
        assert request.url.path == "/session/report"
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
    with httpx.Client(transport=httpx.MockTransport(
            lambda req: httpx.Response(201, json={"token": CLIENT_ENV["SAU_SESSION_TOKEN"]})
            if req.url.path == "/session" else httpx.Response(200))) as client:
        request = client.post(url, content='{ "caption":"雪" }'.encode(), auth=GatewayAuth.from_env(CLIENT_ENV)).request
    assert request.headers["x-hmac"] == "J3hdGakQ3aNbQWiGMwixK7dkywnlczCoID+Qzdzuwq8="
    assert request.headers["x-timestamp"] == "1734345555123"


def test_gateway_auth_exchanges_and_persists_session_token(tmp_path):
    from sau_worker.auth import GatewayAuth

    state = tmp_path / "state"
    state.mkdir()
    calls = []
    issued = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    def handler(request):
        calls.append((request.url.path, request.headers.get("x-session-token")))
        if request.url.path == "/session":
            assert request.headers.get("x-hmac")
            assert request.headers.get("x-timestamp")
            body = json.loads(request.content)
            assert body["device_id"]
            assert body["version"]
            assert "token" not in body
            return httpx.Response(201, json={"token": issued})
        return httpx.Response(200, json={"ok": True})

    env = {
        "SAU_CLIENT_ID": CLIENT_ENV["SAU_CLIENT_ID"],
        "SAU_CLIENT_SECRET": CLIENT_ENV["SAU_CLIENT_SECRET"],
        "SAU_INSTALL_ROOT": str(tmp_path),
    }
    auth = GatewayAuth.from_env(env)
    with httpx.Client(base_url="https://gateway.test", transport=httpx.MockTransport(handler)) as client:
        assert client.post("/publish-task/claim", json={}, auth=auth).json() == {"ok": True}
        assert client.post("/publish-task/claim", json={}, auth=auth).json() == {"ok": True}
    assert calls == [
        ("/session", None),
        ("/publish-task/claim", issued),
        ("/publish-task/claim", issued),
    ]
    assert (state / "session-token").read_text() == issued


def test_gateway_auth_refreshes_stored_token_without_replacing_it(tmp_path):
    from sau_worker.auth import GatewayAuth

    state = tmp_path / "state"
    state.mkdir()
    (state / "session-token").write_text(CLIENT_ENV["SAU_SESSION_TOKEN"])
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/session":
            body = json.loads(request.content)
            assert body["token"] == CLIENT_ENV["SAU_SESSION_TOKEN"]
            return httpx.Response(201, json={"token": CLIENT_ENV["SAU_SESSION_TOKEN"]})
        return httpx.Response(200, json={"ok": True})

    auth = GatewayAuth.from_env({
        "SAU_CLIENT_ID": CLIENT_ENV["SAU_CLIENT_ID"],
        "SAU_CLIENT_SECRET": CLIENT_ENV["SAU_CLIENT_SECRET"],
        "SAU_INSTALL_ROOT": str(tmp_path),
    })
    with httpx.Client(base_url="https://gateway.test", transport=httpx.MockTransport(handler)) as client:
        assert client.post("/publish-task/claim", json={}, auth=auth).json() == {"ok": True}
    assert calls == ["/session", "/publish-task/claim"]
    assert (state / "session-token").read_text() == CLIENT_ENV["SAU_SESSION_TOKEN"]
