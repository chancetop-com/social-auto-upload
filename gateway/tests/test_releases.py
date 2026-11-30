from hashlib import sha256
from uuid import uuid4

from gateway_fixture import MACHINES, desktop_auth, live_gateway

TARGET = "macos-arm64"


def artifact(gateway, revision="1" * 40):
    content = ("verified fixture bytes " + revision).encode()
    digest = sha256(content).hexdigest()
    url = "/internal/releases/packages/" + digest
    gateway.internal.put(url, content=content).raise_for_status()
    return {"environment": "dev", "revision": revision, "version": "0.1.0", "contractVersion": 1,
            "packages": {TARGET: digest}}


def test_operator_registers_pinned_content_and_finds_same_release_after_restart(gateway):
    body = artifact(gateway)
    assert gateway.public.post("/internal/releases", json=body).status_code == 404
    release = gateway.internal.post("/internal/releases", json=body).json()
    assert release["revision"] == body["revision"]
    assert gateway.internal.post("/internal/releases", json=body).json()["releaseId"] == release["releaseId"]
    assert gateway.internal.post("/internal/releases", json={**body, "environment": "uat"}).status_code == 422
    assert gateway.internal.put("/internal/releases/packages/" + "0" * 64, content=b"wrong").status_code == 422
    with live_gateway() as restarted:
        status = restarted.internal.get("/internal/releases/" + release["releaseId"]).json()
        assert status["packages"] == body["packages"]
        url = "/session/release/packages/" + body["packages"][TARGET]
        assert restarted.public.get(url, auth=None).status_code == 401
        assert restarted.public.get(url).content == ("verified fixture bytes " + body["revision"]).encode()


def post(client, path, body, machine):
    res = client.public.post(path, json=body, auth=desktop_auth(machine))
    res.raise_for_status()
    return res.json()


def poll(client, machine, **current):
    return post(client, "/session/release/discover", {"machineId": machine, "target": TARGET, **current}, machine)


def progress(client, machine, assignment, phase, **extra):
    return post(client, "/session/release/progress", {"machineId": machine, "releaseId": assignment["releaseId"],
                "batchId": assignment["batchId"], "phase": phase, **extra}, machine)


def session(client, machine, assignment, mode, **changes):
    sid = str(uuid4())
    report = {"sessionId": sid, "mode": mode, "release": "0.1.0", "cliRelease": "0.1.0", "preparedStarts": True, "contractVersion": 1,
              "capacity": 1, "freeSlots": 1, "capabilities": [{"platform": "tiktok", "action": "check"}],
              "providers": [{"provider": "local-chrome", "available": True,
                             "profiles": [{"name": "fixture", "profileId": "fixture"}]}],
              "installation": {"machineId": machine, **{k: assignment[k] for k in ("revision", "sha256", "target", "batchId")}}}
    if mode == "worker":
        report["capabilities"] += [{"platform": "tiktok", "action": action} for action in ("upload-video", "upload-note")]
    post(client, "/session", {**report, **changes}, machine)
    return sid


def validate(client, machine, assignment):
    sid = session(client, machine, assignment, "worker")
    old = progress(client, machine, assignment, "ready", sessionId=sid, checkWorkflowId="missing")
    assert not old["confirmed"]
    check = session(client, machine, assignment, "self-check")
    record = post(client, "/session/" + check + "/self-check",
                  {"provider": "local-chrome", "profileId": "fixture", "platform": "tiktok"}, machine)
    claim = post(client, "/publish-task/claim", {"sessionId": check, "waitSeconds": 0}, machine)
    assert claim["task"]["workflowId"] == record["workflowId"]
    post(client, "/publish-task/result", {"sessionId": check, "workflowId": record["workflowId"],
         "receipt": {"cloudConnected": True, "cliInvoked": True, "profileVisible": True, "platformLogin": "valid", "exitCode": 0}}, machine)
    lease = {"sessionId": check, "workflowId": record["workflowId"], "leaseGrantId": claim["task"]["leaseGrantId"]}
    post(client, "/publish-task/profile-lease/complete", lease, machine)
    post(client, "/publish-task/profile-lease/release", {**lease, "windowClosed": True}, machine)
    return {"sessionId": sid, "checkWorkflowId": record["workflowId"]}


def test_one_at_a_time_requires_new_observed_worker_and_check_receipt(gateway):
    manifest = artifact(gateway)
    release = gateway.internal.post("/internal/releases", json=manifest).json()
    a, b = MACHINES[:2]
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    first = poll(gateway, a, **old)["assignment"]
    assert first["sha256"] == manifest["packages"][TARGET]
    assert poll(gateway, b, **old)["assignment"] is None
    for phase in ("draining", "staging", "switched"):
        assert progress(gateway, a, first, phase)["active"]
    evidence = validate(gateway, a, first)
    check = {"platform": "tiktok", "action": "check"}
    for missing in ({"capabilities": [check]},
                    {"capabilities": [check, {"platform": "tiktok", "action": "upload-video"}]},
                    {"preparedStarts": False},
                    {"providers": [{"provider": "local-chrome", "available": True, "profiles": []}]},
                    {"providers": [{"provider": "local-chrome", "available": False,
                                    "profiles": [{"profileId": "fixture", "name": "fixture"}]}]}):
        sid = session(gateway, a, first, "worker", **missing)
        assert not progress(gateway, a, first, "ready", **{**evidence, "sessionId": sid})["confirmed"]
    evidence["sessionId"] = session(gateway, a, first, "worker")
    assert progress(gateway, a, first, "ready", **evidence)["confirmed"]
    assert progress(gateway, a, first, "ready", **evidence)["confirmed"]
    second = poll(gateway, b, **old)["assignment"]
    assert second["batchId"] != first["batchId"]
    fresh = poll(gateway, MACHINES[3])
    assert fresh["assignment"] is None and fresh["approved"]["sha256"] == first["sha256"]
    info = gateway.internal.get("/internal/releases/" + release["releaseId"]).json()
    assert info["batches"][0]["phase"] == "ready" and not info["onlineReady"]


def test_disconnect_replacement_late_observation_and_package_defect(gateway, monkeypatch):
    import time
    monkeypatch.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "1")
    manifest = artifact(gateway)
    release = gateway.internal.post("/internal/releases", json=manifest).json()
    path = "/internal/releases/" + release["releaseId"]
    a, b = MACHINES[:2]
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    first = poll(gateway, a, **old)["assignment"]
    assert poll(gateway, b, **old)["assignment"] is None
    assert gateway.internal.get(path).json()["batches"][0]["validationDeadline"]
    time.sleep(1.05)
    second = poll(gateway, b, **old)["assignment"]
    assert second["batchId"] != first["batchId"]
    # A later ready report cannot grant B's validation; a confirmed late package
    # defect must still pause this revision while B is preparing to switch.
    assert progress(gateway, a, first, "ready") == {"active": False, "confirmed": False}
    info = gateway.internal.get(path).json()
    assert info["batches"][1]["replacementFor"] == first["batchId"]
    assert info["batches"][0]["latePhase"] == "ready" and not info["onlineReady"]
    assert progress(gateway, b, second, "draining")["active"]
    progress(gateway, a, first, "defect", reason="paired CLI missing")
    info = gateway.internal.get(path).json()
    assert info["pauseReason"] == "paired CLI missing"
    assert poll(gateway, b, **old)["assignment"] is None
    assert not progress(gateway, b, second, "staging")["active"]
    repair = gateway.internal.post("/internal/releases", json=artifact(gateway, "2" * 40)).json()
    poll(gateway, a, **old)
    assert not gateway.internal.get("/internal/releases/" + repair["releaseId"]).json()["pauseReason"]


def test_first_install_online_completion_and_returning_offline_node(gateway, monkeypatch):
    import time
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
    release = gateway.internal.post("/internal/releases", json=artifact(gateway)).json()
    path = "/internal/releases/" + release["releaseId"]
    offline, a = MACHINES[:2]
    # The first bootstrap can acquire the canary before there is any approved package.
    discovery = poll(gateway, a)
    first = discovery["assignment"]
    assert discovery["approved"] is None
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    assert poll(gateway, offline, **old)["assignment"] is None
    for phase in ("draining", "staging", "switched"):
        progress(gateway, a, first, phase)
    time.sleep(1.05)
    evidence = validate(gateway, a, first)
    assert progress(gateway, a, first, "ready", **evidence)["confirmed"]
    status = gateway.internal.get(path).json()
    assert status["onlineReady"]
    assert next(x for x in status["nodes"] if x["machineId"] == offline)["online"] is False
    returning = poll(gateway, offline, **old)
    assert returning["approved"]["revision"] == returning["assignment"]["revision"] == first["revision"]
    assert not gateway.internal.get(path).json()["onlineReady"]


def test_pending_drain_withdraws_preparation_as_well_as_publication(gateway):
    from datetime import datetime, timedelta, timezone
    from test_publish_api import video

    node, sid = MACHINES[0], str(uuid4())
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    report = {"sessionId": sid, "mode": "worker", "release": "0.1.0", "cliRelease": "0.1.0", "preparedStarts": True, "contractVersion": 1,
              "capacity": 1, "freeSlots": 1, "capabilities": [{"platform": "tiktok", "action": "upload-video"}],
              "providers": [{"provider": "local-chrome", "available": True,
                             "profiles": [{"name": "fixture", "profileId": "operator-approved"}]}],
              "installation": {"machineId": node, "target": TARGET, **old}}
    post(gateway, "/session", report, node)
    gateway.internal.post("/internal/releases", json=artifact(gateway)).raise_for_status()
    assignment = poll(gateway, node, sessionId=sid, **old)["assignment"]
    assert progress(gateway, node, assignment, "draining")["active"]
    offer = {"task": video("future-cache"), "expiresAt": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    gateway.internal.post("/internal/preparations", json=offer).raise_for_status()
    assert post(gateway, "/publish-task/claim", {"sessionId": sid, "waitSeconds": 0, "acceptPreparation": True}, node)["task"] is None


def test_confirmed_defect_fences_restarted_workers_by_package_digest(gateway):
    from test_publish_api import video

    original = artifact(gateway)
    gateway.internal.post("/internal/releases", json=original).raise_for_status()
    node = MACHINES[0]
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    batch = poll(gateway, node, **old)["assignment"]
    progress(gateway, node, batch, "defect", reason="Paired CLI cannot start")
    task = video("do-not-dispatch-to-defective-runtime")
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    for revision in (original["revision"], "2" * 40):
        sid = str(uuid4())
        report = {"sessionId": sid, "mode": "worker", "release": "0.1.0", "cliRelease": "0.1.0", "preparedStarts": True,
                  "contractVersion": 1, "capacity": 1, "freeSlots": 1,
                  "capabilities": [{"platform": "tiktok", "action": "upload-video"}],
                  "providers": [{"provider": "local-chrome", "available": True,
                                 "profiles": [{"name": "fixture", "profileId": "operator-approved"}]}],
                  "installation": {"machineId": node, "target": TARGET, "revision": revision, "sha256": batch["sha256"]}}
        post(gateway, "/session", report, node)
        assert post(gateway, "/publish-task/claim", {"sessionId": sid, "waitSeconds": 0}, node)["task"] is None
    retry = gateway.internal.post("/internal/releases", json={**original, "revision": "2" * 40})
    assert retry.status_code == 409


def test_late_defect_pauses_a_newer_release_only_when_it_reuses_the_same_bytes(gateway):
    original = artifact(gateway)
    first = gateway.internal.post("/internal/releases", json=original).json()
    node = MACHINES[0]
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    validation = poll(gateway, node, **old)["assignment"]
    second = gateway.internal.post("/internal/releases", json={**original, "revision": "2" * 40}).json()
    next_batch = poll(gateway, node, **old)["assignment"]
    progress(gateway, node, validation, "defect", reason="Paired runtime cannot start")
    prior = gateway.internal.get("/internal/releases/" + first["releaseId"]).json()
    now = gateway.internal.get("/internal/releases/" + second["releaseId"]).json()
    assert prior["batches"][0]["latePhase"] == "defect" and prior["batches"][0]["phase"] == "superseded"
    assert now["pauseReason"] == "Paired runtime cannot start" and now["batches"][0]["phase"] == "paused"
    assert not progress(gateway, node, next_batch, "draining")["active"]


def test_paused_rollout_allows_one_returning_installation_at_a_time_to_catch_up(gateway):
    old = {"revision": "0" * 40, "sha256": "0" * 64}
    canary, a, b = MACHINES[:3]
    good = artifact(gateway)
    gateway.internal.post("/internal/releases", json=good).raise_for_status()
    first = poll(gateway, canary, **old)["assignment"]
    for phase in ("draining", "staging", "switched"):
        progress(gateway, canary, first, phase)
    assert progress(gateway, canary, first, "ready", **validate(gateway, canary, first))["confirmed"]
    good_pins = {k: first[k] for k in ("revision", "sha256")}

    bad = artifact(gateway, "2" * 40)
    gateway.internal.post("/internal/releases", json=bad).raise_for_status()
    broken = poll(gateway, canary, **good_pins)["assignment"]
    progress(gateway, canary, broken, "defect", reason="Package cannot start")
    assert poll(gateway, canary, **good_pins)["assignment"] is None

    wrong_target = post(gateway, "/session/release/discover", {
        "machineId": MACHINES[4], "target": "windows-x86_64", **old}, MACHINES[4])
    assert wrong_target == {"assignment": None, "approved": None}
    # A desktop already on newer registered pins cannot be rolled back by discovery.
    assert poll(gateway, MACHINES[3], revision=bad["revision"], sha256=broken["sha256"])["assignment"] is None

    catchup = poll(gateway, a, **old)["assignment"]
    assert catchup and catchup["sha256"] == first["sha256"]
    assert poll(gateway, b, **old)["assignment"] is None
    for phase in ("draining", "staging", "switched"):
        progress(gateway, a, catchup, phase)
    assert progress(gateway, a, catchup, "ready", **validate(gateway, a, catchup))["confirmed"]
    second = poll(gateway, b, **old)["assignment"]
    assert second and second["releaseId"] == first["releaseId"] and second["batchId"] != catchup["batchId"]
    assert poll(gateway, a, **good_pins)["assignment"] is None
