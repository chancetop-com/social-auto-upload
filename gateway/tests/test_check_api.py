"""Public API checks against a disposable PostgreSQL schema in the fixture database."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from gateway_fixture import live_gateway


def test_operator_sees_the_receipt_for_the_original_claim_after_restart(gateway):
    session = str(uuid4())
    task = {"workflowId": str(uuid4()), "requiredCapability": "tiktok.check",
            "provider": "bitbrowser", "profileId": "window", "platform": "tiktok", "action": "check"}
    path = "/internal/occurrences/" + task["workflowId"]
    assert gateway.public.post("/internal/occurrences", json=task).status_code == 404
    assert gateway.internal.post("/internal/occurrences", json=task).json()["state"] == "pending"
    report = {"sessionId": session, "release": "0.1.0", "capacity": 1, "freeSlots": 1,
              "capabilities": [{"platform": "tiktok", "action": "check"}], "providers": [
                  {"provider": "bitbrowser", "available": True, "profiles": [{"profileId": "window", "name": "Shop"}]}]}
    assert gateway.internal.post("/session/report", json=report).status_code == 404
    assert gateway.public.post("/session/report", json=report).json()["lastContactAt"]
    claim = {"sessionId": session, "waitSeconds": 0}
    assert gateway.public.post("/publish-task/claim", json=claim).json()["task"]["task"] == task
    assert gateway.public.post("/publish-task/claim", json=claim).json() == {"task": None}
    receipt = {"cloudConnected": True, "cliInvoked": True, "profileVisible": True, "platformLogin": "valid", "exitCode": 0}
    result = {"sessionId": session, "workflowId": task["workflowId"], "receipt": receipt}
    assert gateway.public.post("/publish-task/result", json={**result, "sessionId": str(uuid4())}).status_code == 404
    assert gateway.public.post("/publish-task/result", json=result).json()["state"] == "succeeded"
    altered = {**receipt, "platformLogin": "unknown"}
    assert gateway.public.post("/publish-task/result", json={**result, "receipt": altered}).json()["receipt"] == receipt
    assert gateway.internal.post("/internal/occurrences", json=task).json()["receipt"] == receipt
    with live_gateway() as restarted:
        assert restarted.internal.get(path).json()["receipt"] == receipt


def test_retired_version_fields_are_ignored_for_wire_compatibility(gateway):
    session = str(uuid4())
    report = {"sessionId": session, "release": "0.1.0", "contractVersion": 1, "capacity": 1, "freeSlots": 1,
              "capabilities": [{"platform": "tiktok", "action": "check"}], "providers": [
                  {"provider": "bitbrowser", "available": True, "profiles": [{"profileId": "window", "name": "Shop"}]}]}
    gateway.public.post("/session/report", json=report).raise_for_status()
    task = {"workflowId": "retired-fields", "release": "0.1.0", "contractVersion": 1,
            "requiredCapability": "tiktok.check", "provider": "bitbrowser", "profileId": "window",
            "platform": "tiktok", "action": "check"}
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    claimed = gateway.public.post("/publish-task/claim", json={"sessionId": session, "waitSeconds": 0}).json()
    assert claimed["task"]["workflowId"] == "retired-fields"


def test_one_reported_free_slot_bounds_concurrent_claims(gateway):
    session = str(uuid4())
    report = {"sessionId": session, "release": "0.1.0", "capacity": 3, "freeSlots": 1,
              "capabilities": [{"platform": "tiktok", "action": "check"}], "providers": [
                  {"provider": "adspower", "available": True, "profiles": [{"profileId": "a", "name": "Prep"}]}]}
    gateway.public.post("/session/report", json=report).raise_for_status()
    base = {"requiredCapability": "tiktok.check",
            "platform": "tiktok", "action": "check", "provider": "adspower", "profileId": "a"}
    for workflow, change in [("wrong-profile", {"profileId": "b"}),
                             ("wrong-platform", {"requiredCapability": "instagram.check", "platform": "instagram"}),
                             ("first", {}), ("second", {})]:
        gateway.internal.post("/internal/occurrences", json={**base, "workflowId": workflow, **change}).raise_for_status()
    command = {**base, "workflowId": "unknown-command", "action": "shell", "argv": ["test"]}
    assert gateway.internal.post("/internal/occurrences", json=command).status_code == 422
    claim = {"sessionId": session, "waitSeconds": 0}
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(gateway.public.post, "/publish-task/claim", json=claim) for _ in range(2)]
        records = [request.result().json()["task"] for request in requests]
    assert [record["workflowId"] for record in records if record] == ["first"]
    assert records.count(None) == 1
