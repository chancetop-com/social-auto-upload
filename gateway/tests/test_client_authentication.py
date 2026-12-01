"""Conformance with Kiosk/Location Hub HMAC + non-expiring session token authentication."""
import base64
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient

from gateway_fixture import MACHINES, desktop_auth
from sau_gateway.authentication import SignedRoute


def test_kiosk_hmac_signature_without_required_client_id(monkeypatch):
    # Produced with Location Hub / Kiosk buildRequestString, core-ng 9.3.0 Encodings
    # and javax.crypto.Mac. Includes raw path, duplicate/blank/unicode query and JSON.
    timestamp = 1800000000000
    secret = base64.b64encode(b"location-hub-conformance-test").decode()
    monkeypatch.setenv("GATEWAY_AUTH_SECRET_KEY", secret)
    monkeypatch.setattr("sau_gateway.authentication.time.time_ns", lambda: timestamp * 1_000_000)
    app = FastAPI()
    routes = APIRouter(route_class=SignedRoute)

    @routes.post("/session")
    def echo(body: dict, request: Request):
        return {"body": body, "clientIdHeader": request.headers.get("x-client-id")}

    app.include_router(routes)
    path = "/sess%69on?z=+!*%27()%2F%E5%92%96%E5%95%A1&empty=+&z=ignored&nbsp=%C2%A0&%EE%80%80=end&%F0%90%80%80=yes"
    headers = {"content-type": "application/json", "x-timestamp": str(timestamp),
               "x-hmac": "qJk7MjZ83GioLyGbnnLJMDCkQcQXMldyotnkCgDd4EU="}
    body = '{"标题": "☕"}'.encode()
    with TestClient(app, base_url="https://gw.example:8443") as client:
        assert client.post(path, headers=headers, content=body).json() == {
            "body": {"标题": "☕"}, "clientIdHeader": None}
        with_client = dict(headers, **{"x-client-id": MACHINES[0]})
        assert client.post(path, headers=with_client, content=body).json() == {
            "body": {"标题": "☕"}, "clientIdHeader": MACHINES[0]}
        for header, code in (("x-hmac", "MISSING_HMAC"), ("x-timestamp", "MISSING_TIMESTAMP")):
            incomplete = {k: v for k, v in headers.items() if k != header}
            rejected = client.post(path, headers=incomplete, content=body)
            assert rejected.status_code == 401 and rejected.json()["error_code"] == code
        rejected = client.post(path, headers=headers, content=body + b" ")
        assert rejected.status_code == 401 and rejected.json()["error_code"] == "INVALID_HMAC"
        assert client.post(path, headers=dict(headers, host="other.example"), content=body).status_code == 401
        assert client.post(path.replace("%69", "i"), headers=headers, content=body).status_code == 401
        for skew in (300_001, -300_001):
            monkeypatch.setattr("sau_gateway.authentication.time.time_ns", lambda: (timestamp + skew) * 1_000_000)
            assert client.post(path, headers=headers, content=body).json()["error_code"] == "INVALID_TIMESTAMP"


def test_auth_session_token_lifecycle_follows_kiosk(gateway):
    owner_auth = desktop_auth(MACHINES[0])
    public = gateway.public
    res = public.post("/session", json={"device_id": MACHINES[0], "version": "0.1.0"}, auth=owner_auth)
    assert res.status_code == 201
    assert set(res.json()) == {"token"}
    token = res.json()["token"]

    refreshed = public.post("/session", json={"device_id": MACHINES[0], "token": token, "version": "0.2.0"},
                            auth=owner_auth)
    assert refreshed.status_code == 201
    assert refreshed.json()["token"] == token

    # Kiosk refreshes a known token onto the device id supplied with the request.
    moved = public.post("/session", json={"device_id": MACHINES[1], "token": token, "version": "0.2.0"},
                        auth=owner_auth)
    assert moved.status_code == 201
    assert moved.json()["token"] == token
    pinned = desktop_auth(MACHINES[1])
    pinned.session_token = token
    assert public.post("/publish-task/claim", json={"sessionId": str(uuid4()), "waitSeconds": 0},
                       auth=pinned).status_code == 404

    # An unknown token is replaced, and the caller persists the returned token.
    replacement = public.post("/session", json={"device_id": MACHINES[0], "token": str(uuid4()),
                                                "version": "0.2.0"}, auth=owner_auth)
    assert replacement.status_code == 201
    assert replacement.json()["token"] != token

    # Auto-exchanged by GatewayAuth; reaches require_owner (404 for unknown sessionId).
    no_token = public.post("/publish-task/claim", json={"sessionId": str(uuid4()), "waitSeconds": 0},
                           auth=desktop_auth(MACHINES[2]))
    assert no_token.status_code == 404

    import httpx
    raw = httpx.Client(base_url=public.base_url, trust_env=False)
    try:
        from sau_worker.auth import GatewayAuth
        hmac_only = GatewayAuth(key=owner_auth.key, client_id=owner_auth.client_id,
                                device_id=MACHINES[0], session_token=None)
        # Send directly to a protected route without a token by signing manually via _sign.
        req = raw.build_request("POST", "/publish-task/claim", json={"sessionId": str(uuid4()), "waitSeconds": 0})
        hmac_only._sign(req)
        r1 = raw.send(req)
        assert r1.status_code == 401 and r1.json()["error_code"] == "MISSING_SESSION_TOKEN"
        req.headers["x-session-token"] = "not-a-uuid"
        r2 = raw.send(req)
        assert r2.status_code == 401 and r2.json()["error_code"] == "INVALID_SESSION_TOKEN"
    finally:
        raw.close()


def test_unchanged_refresh_does_not_rewrite_cache(gateway_env):
    from sau_gateway.database import Store

    class Recorder:
        def __init__(self):
            self.puts = []

        def get(self, token):
            return None

        def put(self, session):
            self.puts.append(session)

        def close(self):
            pass

    store = Store(gateway_env)
    recorder = Recorder()
    store.session_cache = recorder
    try:
        first = store.create_auth_session(UUID(MACHINES[0]), version="0.1.0")
        assert len(recorder.puts) == 1
        same = store.create_auth_session(UUID(MACHINES[0]), token=first["token"], version="0.1.0")
        assert same["token"] == first["token"]
        assert len(recorder.puts) == 1
        moved = store.create_auth_session(UUID(MACHINES[1]), token=first["token"], version="0.1.0")
        assert moved["deviceId"] == UUID(MACHINES[1])
        assert len(recorder.puts) == 2
    finally:
        store.close()


def test_clients_cannot_reuse_another_installations_session_or_rollout(gateway):
    session_id = str(uuid4())
    report = {"sessionId": session_id, "release": "0.1.0", "mode": "self-check", "contractVersion": 1,
              "capacity": 1, "freeSlots": 1, "capabilities": [], "providers": []}
    owner, other = (desktop_auth(machine) for machine in MACHINES[:2])
    public = gateway.public
    public.post("/session/report", json=report, auth=owner).raise_for_status()
    assert public.post("/session/report", json=report, auth=other).status_code == 409
    assert public.post("/publish-task/claim", json={"sessionId": session_id, "waitSeconds": 0},
                       auth=other).status_code == 404
    discovery = {"machineId": MACHINES[0], "target": "macos-arm64"}
    assert public.post("/session/release/discover", json=discovery, auth=other).status_code == 403
    assert public.post("/session/release/discover", json=discovery, auth=owner).status_code == 200
    assert public.post("/publish-task/claim", json={"sessionId": session_id, "waitSeconds": 0},
                       auth=owner).json() == {"task": None}
