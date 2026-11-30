"""Conformance with Location Hub and isolation between enrolled installations."""
import base64
import json
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
from gateway_fixture import MACHINES, desktop_auth
from sau_gateway.authentication import SignedRoute


def test_location_hub_reference_signature_and_revocation(tmp_path, monkeypatch):
    # Produced with Location Hub's buildRequestString, core-ng 9.3.0 Encodings
    # and javax.crypto.Mac. Includes raw path, duplicate/blank/unicode query and JSON.
    timestamp = 1800000000000
    registry = tmp_path / "clients.json"
    client_id = MACHINES[0]
    record = {"id": client_id, "active": True, "platform": "macos-arm64",
              "secret_key": base64.b64encode(b"location-hub-conformance-test").decode()}
    registry.write_text(json.dumps({client_id: record}))
    monkeypatch.setenv("GATEWAY_CLIENTS_FILE", str(registry))
    monkeypatch.setattr("sau_gateway.authentication.time.time_ns", lambda: timestamp * 1_000_000)
    app = FastAPI()
    routes = APIRouter(route_class=SignedRoute)

    @routes.post("/session")
    def echo(body: dict, request: Request):
        return {"clientId": request.state.client_id, "body": body}

    app.include_router(routes)
    path = "/sess%69on?z=+!*%27()%2F%E5%92%96%E5%95%A1&empty=+&z=ignored&nbsp=%C2%A0&%EE%80%80=end&%F0%90%80%80=yes"
    headers = {"content-type": "application/json", "x-client-id": client_id,
               "x-timestamp": str(timestamp), "x-hmac": "qJk7MjZ83GioLyGbnnLJMDCkQcQXMldyotnkCgDd4EU="}
    body = '{"标题": "☕"}'.encode()
    with TestClient(app, base_url="https://gw.example:8443") as client:
        assert client.post(path, headers=headers, content=body).json() == {"clientId": client_id, "body": {"标题": "☕"}}
        for header, code in (("x-client-id", "MISSING_CLIENT_ID"), ("x-hmac", "MISSING_HMAC"), ("x-timestamp", "MISSING_TIMESTAMP")):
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
        monkeypatch.setattr("sau_gateway.authentication.time.time_ns", lambda: timestamp * 1_000_000)
        registry.write_text(json.dumps({client_id: dict(record, active=False)}))
        assert client.post(path, headers=headers, content=body).json()["error_code"] == "INVALID_CLIENT"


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
