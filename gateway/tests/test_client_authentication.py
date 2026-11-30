"""Conformance with Kiosk/Location Hub HMAC + non-expiring session token authentication."""
import base64
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import update

from gateway_fixture import MACHINES, desktop_auth
from sau_gateway.authentication import SignedRoute
from sau_gateway.database import Store
from sau_gateway.schema import ClientSession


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


def test_auth_session_token_lifecycle_and_revocation(gateway, gateway_env):
    owner_auth = desktop_auth(MACHINES[0])
    public = gateway.public
    res = public.post("/auth/session", json={"deviceId": MACHINES[0], "version": "0.1.0"}, auth=owner_auth)
    res.raise_for_status()
    token = res.json()["token"]
    assert res.json()["deviceId"] == MACHINES[0]

    refreshed = public.post("/auth/session", json={"deviceId": MACHINES[0], "token": token, "version": "0.2.0"},
                            auth=owner_auth)
    refreshed.raise_for_status()
    assert refreshed.json()["token"] == token

    mismatch = public.post("/auth/session", json={"deviceId": MACHINES[1], "token": token}, auth=owner_auth)
    assert mismatch.status_code == 400 and mismatch.json()["error_code"] == "DEVICE_ID_NOT_MATCH"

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
        # Send directly to /session without token by signing manually via _sign.
        req = raw.build_request("POST", "/publish-task/claim", json={"sessionId": str(uuid4()), "waitSeconds": 0})
        hmac_only._sign(req)
        r1 = raw.send(req)
        assert r1.status_code == 401 and r1.json()["error_code"] == "MISSING_SESSION_TOKEN"
        req.headers["x-session-token"] = "not-a-uuid"
        r2 = raw.send(req)
        assert r2.status_code == 401 and r2.json()["error_code"] == "INVALID_SESSION_TOKEN"
    finally:
        raw.close()

    # Revoking in DB immediately rejects both /auth/session refresh and protected routes.
    store = Store(gateway_env)
    try:
        with store.connect() as db:
            db.execute(update(ClientSession).where(ClientSession.token == token).values(active=False))
    finally:
        store.close()
    revoked_refresh = public.post("/auth/session", json={"deviceId": MACHINES[0], "token": token}, auth=owner_auth)
    assert revoked_refresh.status_code == 401 and revoked_refresh.json()["error_code"] == "INVALID_SESSION_TOKEN"

    pinned_auth = desktop_auth(MACHINES[0])
    pinned_auth.session_token = token
    revoked_use = public.post("/publish-task/claim", json={"sessionId": str(uuid4()), "waitSeconds": 0},
                              auth=pinned_auth)
    assert revoked_use.status_code == 401 and revoked_use.json()["error_code"] == "INVALID_SESSION_TOKEN"


def test_clients_cannot_reuse_another_installations_session_or_rollout(gateway):
    session_id = str(uuid4())
    report = {"sessionId": session_id, "release": "0.1.0", "mode": "self-check", "contractVersion": 1,
              "capacity": 1, "freeSlots": 1, "capabilities": [], "providers": []}
    owner, other = (desktop_auth(machine) for machine in MACHINES[:2])
    public = gateway.public
    public.post("/session", json=report, auth=owner).raise_for_status()
    assert public.post("/session", json=report, auth=other).status_code == 409
    assert public.post("/publish-task/claim", json={"sessionId": session_id, "waitSeconds": 0},
                       auth=other).status_code == 404
    discovery = {"machineId": MACHINES[0], "target": "macos-arm64"}
    assert public.post("/session/release/discover", json=discovery, auth=other).status_code == 403
    assert public.post("/session/release/discover", json=discovery, auth=owner).status_code == 200
    assert public.post("/publish-task/claim", json={"sessionId": session_id, "waitSeconds": 0},
                       auth=owner).json() == {"task": None}
