from uuid import uuid4

import pytest

from gateway_fixture import MACHINES, desktop_auth, live_gateway

TARGET = "macos-arm64"


def manifest(revision="1" * 40):
    return {"revision": revision, "version": "0.1.0"}


def test_operator_registers_pinned_revision_and_finds_same_release_after_restart(gateway):
    body = manifest()
    assert gateway.public.post("/internal/releases", json=body).status_code == 404
    release = gateway.internal.post("/internal/releases", json=body).json()
    assert release["revision"] == body["revision"]
    assert gateway.internal.post("/internal/releases", json=body).json()["releaseId"] == release["releaseId"]
    assert gateway.internal.post("/internal/releases", json={**body, "version": "0.2.0"}).status_code == 409
    # A release CLI that still sends the retired field must not fail. The field is
    # ignored, so the registration lands on the same revision.
    retired = gateway.internal.post("/internal/releases", json={**body, "environment": "uat"})
    assert retired.status_code == 200
    assert retired.json()["releaseId"] == release["releaseId"]
    with live_gateway() as restarted:
        status = restarted.internal.get("/internal/releases/" + release["releaseId"]).json()
        assert status["revision"] == body["revision"]


def test_registration_ignores_retired_contract_version(gateway):
    body = {**manifest(), "contractVersion": 1}
    release = gateway.internal.post("/internal/releases", json=body)
    assert release.status_code == 200


def post(client, path, body, machine):
    res = client.public.post(path, json=body, auth=desktop_auth(machine))
    res.raise_for_status()
    return res.json()


def poll(client, machine, **current):
    return post(client, "/session/release/discover", {"machineId": machine, "target": TARGET, **current}, machine)


def progress(client, machine, assignment, phase, **extra):
    return post(
        client,
        "/session/release/progress",
        {"machineId": machine, "releaseId": assignment["releaseId"], "batchId": assignment["batchId"], "phase": phase, **extra},
        machine,
    )


def session(client, machine, assignment, mode, **changes):
    sid = str(uuid4())
    report = {
        "sessionId": sid,
        "mode": mode,
        "release": "0.1.0",
        "cliRelease": "0.1.0",
        "preparedStarts": True,
        "capacity": 1,
        "freeSlots": 1,
        "capabilities": [{"platform": "tiktok", "action": "check"}],
        "providers": [{"provider": "local-chrome", "available": True, "profiles": [{"name": "fixture", "profileId": "fixture"}]}],
        "installation": {"machineId": machine, **{k: assignment[k] for k in ("revision", "target", "batchId")}},
    }
    if mode == "worker":
        report["capabilities"] += [{"platform": "tiktok", "action": action} for action in ("upload-video", "upload-note")]
    post(client, "/session/report", {**report, **changes}, machine)
    return sid


def validate(client, machine, assignment):
    sid = session(client, machine, assignment, "worker")
    old = progress(client, machine, assignment, "ready", sessionId=sid, checkWorkflowId="missing")
    assert not old["confirmed"]
    check = session(client, machine, assignment, "self-check")
    record = post(
        client,
        "/session/" + check + "/self-check",
        {"provider": "local-chrome", "profileId": "fixture", "platform": "tiktok"},
        machine,
    )
    claim = post(client, "/publish-task/claim", {"sessionId": check, "waitSeconds": 0}, machine)
    assert claim["task"]["workflowId"] == record["workflowId"]
    post(
        client,
        "/publish-task/result",
        {
            "sessionId": check,
            "workflowId": record["workflowId"],
            "receipt": {"cloudConnected": True, "cliInvoked": True, "profileVisible": True, "platformLogin": "valid", "exitCode": 0},
        },
        machine,
    )
    lease = {"sessionId": check, "workflowId": record["workflowId"], "leaseGrantId": claim["task"]["leaseGrantId"]}
    post(client, "/publish-task/profile-lease/complete", lease, machine)
    post(client, "/publish-task/profile-lease/release", {**lease, "windowClosed": True}, machine)
    return {"sessionId": sid, "checkWorkflowId": record["workflowId"]}


def test_one_at_a_time_requires_new_observed_worker_and_check_receipt(gateway):
    body = manifest()
    release = gateway.internal.post("/internal/releases", json=body).json()
    a, b = MACHINES[:2]
    old = {"revision": "0" * 40}
    first = poll(gateway, a, **old)["assignment"]
    assert first["revision"] == body["revision"]
    assert poll(gateway, b, **old)["assignment"] is None
    for phase in ("draining", "staging", "switched"):
        assert progress(gateway, a, first, phase)["active"]
    for report in ({}, {"releaseCheckConfigured": True}, {"releaseCheckConfigured": False, "cliRelease": None},
                   {"releaseCheckConfigured": False, "capabilities": []}):
        sid = session(gateway, a, first, "worker", **report)
        assert not progress(gateway, a, first, "ready", sessionId=sid)["confirmed"]
    evidence = validate(gateway, a, first)
    check = {"platform": "tiktok", "action": "check"}
    for missing in (
        {"capabilities": [check]},
        {"capabilities": [check, {"platform": "tiktok", "action": "upload-video"}]},
        {"preparedStarts": False},
        {"providers": [{"provider": "local-chrome", "available": True, "profiles": []}]},
        {"providers": [{"provider": "local-chrome", "available": False, "profiles": [{"profileId": "fixture", "name": "fixture"}]}]},
    ):
        sid = session(gateway, a, first, "worker", **missing)
        assert not progress(gateway, a, first, "ready", **{**evidence, "sessionId": sid})["confirmed"]
    evidence["sessionId"] = session(gateway, a, first, "worker")
    assert progress(gateway, a, first, "ready", **evidence)["confirmed"]
    assert progress(gateway, a, first, "ready", **evidence)["confirmed"]
    second = poll(gateway, b, **old)["assignment"]
    assert second["batchId"] != first["batchId"]
    fresh = poll(gateway, MACHINES[3])
    assert fresh["assignment"] is None and fresh["approved"]["revision"] == first["revision"]
    info = gateway.internal.get("/internal/releases/" + release["releaseId"]).json()
    assert info["batches"][0]["phase"] == "ready" and not info["onlineReady"]


def test_disconnect_replacement_late_observation_and_release_defect(gateway, monkeypatch):
    import time

    monkeypatch.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "1")
    body = manifest()
    release = gateway.internal.post("/internal/releases", json=body).json()
    path = "/internal/releases/" + release["releaseId"]
    a, b = MACHINES[:2]
    old = {"revision": "0" * 40}
    first = poll(gateway, a, **old)["assignment"]
    assert poll(gateway, b, **old)["assignment"] is None
    assert gateway.internal.get(path).json()["batches"][0]["validationDeadline"]
    time.sleep(1.05)
    second = poll(gateway, b, **old)["assignment"]
    assert second["batchId"] != first["batchId"]
    # A later ready report cannot grant B's validation; a confirmed late defect
    # must still pause this revision while B is preparing to switch.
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
    repair = gateway.internal.post("/internal/releases", json=manifest("2" * 40)).json()
    poll(gateway, a, **old)
    assert not gateway.internal.get("/internal/releases/" + repair["releaseId"]).json()["pauseReason"]


def test_first_install_online_completion_and_returning_offline_node(gateway, monkeypatch):
    import time

    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
    release = gateway.internal.post("/internal/releases", json=manifest()).json()
    path = "/internal/releases/" + release["releaseId"]
    offline, a = MACHINES[:2]
    # The first bootstrap can acquire the canary before there is any approved release.
    discovery = poll(gateway, a)
    first = discovery["assignment"]
    assert discovery["approved"] is None
    old = {"revision": "0" * 40}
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
    old = {"revision": "0" * 40}
    report = {
        "sessionId": sid,
        "mode": "worker",
        "release": "0.1.0",
        "cliRelease": "0.1.0",
        "preparedStarts": True,
        "capacity": 1,
        "freeSlots": 1,
        "capabilities": [{"platform": "tiktok", "action": "upload-video"}],
        "providers": [{"provider": "local-chrome", "available": True, "profiles": [{"name": "fixture", "profileId": "operator-approved"}]}],
        "installation": {"machineId": node, "target": TARGET, **old},
    }
    post(gateway, "/session/report", report, node)
    gateway.internal.post("/internal/releases", json=manifest()).raise_for_status()
    assignment = poll(gateway, node, sessionId=sid, **old)["assignment"]
    assert progress(gateway, node, assignment, "draining")["active"]
    offer = {"task": video("future-cache"), "expiresAt": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    gateway.internal.post("/internal/preparations", json=offer).raise_for_status()
    assert post(gateway, "/publish-task/claim", {"sessionId": sid, "waitSeconds": 0, "acceptPreparation": True}, node)["task"] is None


def test_confirmed_defect_fences_restarted_workers_by_revision(gateway):
    from test_publish_api import video

    original = manifest()
    gateway.internal.post("/internal/releases", json=original).raise_for_status()
    node = MACHINES[0]
    old = {"revision": "0" * 40}
    batch = poll(gateway, node, **old)["assignment"]
    progress(gateway, node, batch, "defect", reason="Paired CLI cannot start")
    task = video("do-not-dispatch-to-defective-runtime")
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    sid = str(uuid4())
    report = {
        "sessionId": sid,
        "mode": "worker",
        "release": "0.1.0",
        "cliRelease": "0.1.0",
        "preparedStarts": True,
        "capacity": 1,
        "freeSlots": 1,
        "capabilities": [{"platform": "tiktok", "action": "upload-video"}],
        "providers": [{"provider": "local-chrome", "available": True, "profiles": [{"name": "fixture", "profileId": "operator-approved"}]}],
        "installation": {"machineId": node, "target": TARGET, "revision": original["revision"]},
    }
    post(gateway, "/session/report", report, node)
    assert post(gateway, "/publish-task/claim", {"sessionId": sid, "waitSeconds": 0}, node) == {"task": None}


def test_paused_rollout_allows_one_returning_installation_at_a_time_to_catch_up(gateway):
    old = {"revision": "0" * 40}
    canary, a, b = MACHINES[:3]
    good = manifest()
    gateway.internal.post("/internal/releases", json=good).raise_for_status()
    first = poll(gateway, canary, **old)["assignment"]
    for phase in ("draining", "staging", "switched"):
        progress(gateway, canary, first, phase)
    assert progress(gateway, canary, first, "ready", **validate(gateway, canary, first))["confirmed"]
    good_pins = {"revision": first["revision"]}

    bad = manifest("2" * 40)
    gateway.internal.post("/internal/releases", json=bad).raise_for_status()
    broken = poll(gateway, canary, **good_pins)["assignment"]
    progress(gateway, canary, broken, "defect", reason="Runtime cannot start")
    assert poll(gateway, canary, **good_pins)["assignment"] is None

    wrong_target = post(
        gateway,
        "/session/release/discover",
        {"machineId": MACHINES[4], "target": "windows-x86_64", **old},
        MACHINES[4],
    )
    assert wrong_target == {"assignment": None, "approved": None}
    # A desktop already on newer registered revision cannot be rolled back by discovery.
    assert poll(gateway, MACHINES[3], revision=bad["revision"])["assignment"] is None

    catchup = poll(gateway, a, **old)["assignment"]
    assert catchup and catchup["revision"] == first["revision"]
    assert poll(gateway, b, **old)["assignment"] is None
    for phase in ("draining", "staging", "switched"):
        progress(gateway, a, catchup, phase)
    assert progress(gateway, a, catchup, "ready", **validate(gateway, a, catchup))["confirmed"]
    second = poll(gateway, b, **old)["assignment"]
    assert second and second["releaseId"] == first["releaseId"] and second["batchId"] != catchup["batchId"]
    assert poll(gateway, a, **good_pins)["assignment"] is None


@pytest.mark.parametrize(("target_source", "check_exit"), [
    ("configured", 0), ("saved", 0), ("incomplete", 0), ("absent", 0), ("configured", 10),
])
def test_real_worker_release_validation(gateway, tmp_path, monkeypatch, target_source, check_exit):
    import asyncio
    import json
    import sys

    import httpx
    from sau_worker import __version__
    from sau_worker.rollout import ReleaseAgent
    from sau_worker.worker import Settings, Worker

    body = manifest("3" * 40)
    release = gateway.internal.post("/internal/releases", json=body).json()
    machine = MACHINES[0]
    assignment = poll(gateway, machine, revision="0" * 40)["assignment"]
    for phase in ("draining", "staging"):
        assert progress(gateway, machine, assignment, phase)["active"]

    (tmp_path / "program").mkdir()
    (tmp_path / "state").mkdir()
    (tmp_path / "program/release.json").write_text(
        json.dumps({"schema": 1, "revision": body["revision"], "target": TARGET, "version": __version__})
    )
    (tmp_path / "program/release.revision").write_text(body["revision"])
    (tmp_path / "state/machine-id").write_text(machine)
    (tmp_path / "state/upgrade.json").write_text(
        json.dumps(
            {
                "releaseId": assignment["releaseId"],
                "batchId": assignment["batchId"],
                "revision": body["revision"],
                "target": TARGET,
                "step": "validating",
            }
        )
    )
    cli = tmp_path / "stub_sau_cli.py"
    login_message = "valid" if check_exit == 0 else "login required"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "from pathlib import Path\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('sau {__version__}')\n"
        "else:\n"
        "    (Path(os.environ['SAU_INSTALL_ROOT']) / 'check-called').touch()\n"
        "    if marker := os.environ.get('SAU_WINDOW_CLOSED_FILE'):\n"
        "        Path(marker).touch()\n"
        f"    print({login_message!r})\n"
        f"    sys.exit({check_exit})\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)

    from gateway_fixture import credentials

    env = {
        **credentials(machine),
        "SAU_GATEWAY_URL": str(gateway.public.base_url),
        "SAU_INSTALL_ROOT": str(tmp_path),
        "SAU_CLI_PATH": str(cli),
        "SAU_DEV_CHROME_ALIASES": "fixture",
    }
    target = {"provider": "local-chrome", "profile": "fixture", "platform": "tiktok"}
    for name, value in target.items():
        key = "SAU_RELEASE_CHECK_" + name.upper()
        monkeypatch.delenv(key, raising=False)
        if target_source == "configured" or (target_source == "incomplete" and name == "provider"):
            env[key] = value
    if target_source == "saved":
        (tmp_path / "state/release-check-target.json").write_text(json.dumps(target))
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    if target_source == "configured" and check_exit == 0:
        # A restarted worker must validate this batch under its own session.
        (tmp_path / "state/release-check-result.json").write_text(json.dumps({
            "batchId": assignment["batchId"], "sessionId": str(uuid4()), "checkWorkflowId": "prior-process",
        }))

    async def validate_with_worker():
        settings = Settings.from_env(env)
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            worker = Worker(settings, client)
            await worker.report()
            session = gateway.internal.get("/internal/sessions/" + worker.session_id).json()
            assert session["installation"]["batchId"] == assignment["batchId"]
            assert session["freeSlots"] == 0
            assert await worker.validate_release()
            return worker.session_id

    # The supervisor signs the switch before the new worker can start its check.
    agent = ReleaseAgent(tmp_path, gateway.public, desktop_auth(machine))
    agent.discover()
    info = gateway.internal.get("/internal/releases/" + release["releaseId"]).json()
    assert info["batches"][0]["phase"] == "switched"
    worker_session_id = asyncio.run(validate_with_worker())
    skipped = target_source in {"absent", "incomplete"}
    assert (tmp_path / "check-called").exists() is (not skipped)
    if check_exit:
        agent.discover()
        assert not (tmp_path / "state/release-check-result.json").exists()
        assert (tmp_path / "state/upgrade.json").exists()
        info = gateway.internal.get("/internal/releases/" + release["releaseId"]).json()
        assert info["batches"][0]["phase"] == "switched"
        assert not info["batches"][0]["checkSkipped"]
        return
    receipt = json.loads((tmp_path / "state/release-check-result.json").read_text())
    assert receipt["batchId"] == assignment["batchId"]
    assert receipt["sessionId"] == worker_session_id
    assert receipt["checkWorkflowId"] != "prior-process"

    agent.discover()
    info = gateway.internal.get("/internal/releases/" + release["releaseId"]).json()
    assert info["onlineReady"] is True
    assert info["batches"][0]["phase"] == "ready"
    assert info["batches"][0]["checkSkipped"] is skipped
    assert info["batches"][0]["checkWorkflowId"] == receipt["checkWorkflowId"]
    assert (receipt["checkWorkflowId"] is None) is skipped
    assert not (tmp_path / "state/upgrade.json").exists()
