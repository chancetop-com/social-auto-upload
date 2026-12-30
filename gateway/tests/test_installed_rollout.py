"""Local signed rollout, with the real macOS host, Supervisor and Worker processes."""
from datetime import datetime
import json
import signal
import subprocess
import time
from uuid import uuid4

import httpx
import psycopg
import pytest

from gateway_fixture import MACHINES
from installed_fixture import fleet, wait_for
from test_publish_api import postiz
from test_release_notifications import summary_clock
from test_release_schedule import worker
from test_releases import poll, progress


@pytest.mark.parametrize("label", ["v1", "v2"])
def test_status_matches_the_live_worker_even_in_a_shell_for_another_gateway(fleet, label):
    first = fleet.release("v1")
    release = first
    if label == "v2":
        release = fleet.release("v2")
        assert release["version"] != first["version"]
    node = fleet.install(approved=True)
    session = node.await_ready(label)
    result = subprocess.check_output(
        [node.root / "cli-service", "status"], cwd=node.home, text=True, timeout=10,
        env={**node.env, "SAU_GATEWAY_URL": str(fleet.a.public.base_url)},
    )
    status = json.loads(result)
    assert status["gatewayOrigin"] == str(fleet.b.public.base_url)
    assert status["sessionId"] == session
    report = fleet.b.internal.get("/internal/sessions/" + session).raise_for_status().json()
    assert report["online"] and report["mode"] == "worker"
    assert status["revision"] == report["installation"]["revision"] == fleet.pins[label]
    assert status["release"] == report["release"] == release["version"]
    assert status["cliRelease"] == report["cliRelease"] == release["version"]


def test_first_install_without_a_worker_validates_then_stops_discovery(fleet):
    release = fleet.release("v1")
    assert release["batches"] == []
    node = fleet.install(approved=True)
    discovery = fleet.events("discover")[0]
    assert discovery["machineId"] == node.machine
    assert not discovery.get("sessionId") and not discovery.get("revision")
    assert discovery["assigned"] == fleet.pins["v1"]

    node.await_ready("v1")
    result = fleet.status(release)
    batch, = result["batches"]
    assert result["onlineReady"] and batch["phase"] == "ready" and batch["checkWorkflowId"]
    assert node.calls("check") == ["v1"]
    assert node.installs() == ["v1"]
    idle = len(fleet.events("discover"))
    time.sleep(5.5)
    assert len(fleet.events("discover")) == idle


def test_idle_desktop_switches_before_last_busy_worker_and_fences_both_task_orders(postiz, fleet):
    busy = fleet.install(heartbeat=1)
    idle = fleet.install()
    old_busy, old_idle = busy.await_ready("v1"), idle.await_ready("v1")
    busy.hold("upload-video")
    fleet.publish(busy, postiz, "first")
    wait_for(lambda: busy.calls("upload-video"))
    idle.hold("check")
    waiting = wait_for(lambda: [e for e in fleet.events("claim") if e["sessionId"] == old_idle and "end" not in e])
    started = time.monotonic()
    release = fleet.release("v2")
    batch, = release["batches"]
    assert batch["machineId"] == idle.machine
    wait_for(lambda: waiting[0].get("hint"), timeout=3)
    assert waiting[0]["hint"] == batch["batchId"] and waiting[0]["end"] - started < 3
    fleet.publish(idle, postiz, "second")
    wait_for(lambda: idle.calls("check"))
    assert idle.calls("upload-video") == []
    assert busy.installs() == ["v1"]
    assert not [e for e in fleet.trace if e.get("sessionId") == old_busy and e.get("hint")]
    idle.release("check")
    wait_for(lambda: fleet.receipt("second")["state"] == "succeeded")
    fresh = idle.await_ready("v2")
    assert fresh != old_idle and fleet.receipt("second")["sessionId"] == fresh
    assert idle.calls("upload-video") == ["v2"]
    confirmed = next(e for e in fleet.events("progress") if e.get("phase") == "ready" and e["confirmed"])
    assert confirmed["sessionId"] == fresh

    def next_drain():
        return next((e for e in fleet.events("progress")
                     if e["machineId"] == busy.machine and e["phase"] == "draining"), None)

    drain = wait_for(next_drain, timeout=4)
    assert drain["start"] - confirmed["end"] < 4
    assert busy.installs() == ["v1"] and busy.status()["activeCount"] == 1
    assert next(e for e in fleet.events("heartbeat") if e.get("hint") == drain["batchId"])["sessionId"] == old_busy
    busy.release("upload-video")
    assert busy.await_ready("v2") != old_busy
    first = fleet.receipt("first")
    assert first["state"] == "succeeded" and first["sessionId"] == old_busy
    assert first["receipt"] == {"cliInvoked": True, "outcome": "published", "exitCode": 0}
    assert busy.calls("upload-video") == ["v1"] and len(postiz[0]) == 2
    print("both workers ready and claiming ms", round((time.monotonic() - started) * 1000))
    result = fleet.status(release)
    assert result["onlineReady"] and [b["machineId"] for b in result["batches"]] == [idle.machine, busy.machine]
    for node, batch in zip((idle, busy), result["batches"]):
        assert batch["phase"] == "ready" and batch["checkWorkflowId"]
        phases = [e["phase"] for e in fleet.events("progress") if e.get("batchId") == batch["batchId"]]
        assert list(dict.fromkeys(phases)) == ["draining", "staging", "switched", "ready"]
        assert node.installs() == ["v1", "v2"] and node.calls("check") == ["v2"]
    print("registration to poll ms", round((waiting[0]["end"] - started) * 1000),
          "ready to next drain ms", round((drain["start"] - confirmed["end"]) * 1000))


def test_probe_failure_after_activation_restores_previous_and_pauses_next_desktop(fleet):
    nodes = [fleet.install(), fleet.install()]
    originals = {}
    for node in nodes:
        originals[node] = node.await_ready("v1")
        (node.home / "reject-activated").touch()
    release = fleet.release("v2")
    batch, = release["batches"]
    trial, = [node for node in nodes if node.machine == batch["machineId"]]
    other, = [node for node in nodes if node != trial]
    wait_for(lambda: trial.calls("failed-probe") or trial.calls("check"))
    assert trial.calls("failed-probe") == ["v2"]
    assert trial.await_ready("v1") != originals[trial]
    assert trial.installs() == ["v1", "v2"] and not trial.calls("check")
    status = fleet.status(release)
    assert status["pauseReason"] and not status["onlineReady"]
    failed, = status["batches"]
    assert failed["phase"] == "defect"
    assert other.await_ready("v1") == originals[other] and other.installs() == ["v1"]


def test_restart_after_atomic_handoff_rechecks_the_batch_before_switching(fleet):
    node = fleet.install()
    original = node.await_ready("v1")
    wait_for(lambda: fleet.events("claim"))
    node.signal("pid", signal.SIGSTOP)
    release = fleet.release("v2")
    batch, = release["batches"]
    notice = node.state / "upgrade-hint.json"
    wait_for(notice.exists, timeout=3)
    assert json.loads(notice.read_text()) == {"batchId": batch["batchId"], "sessionId": original}
    assert not node.status()["upgrade"]
    assert len(fleet.events("claim")) == 1
    node.crash()
    node.start()
    assert node.await_ready("v2") != original
    assert not notice.exists() and node.installs() == ["v1", "v2"]
    finished, = fleet.status(release)["batches"]
    assert finished["batchId"] == batch["batchId"] and finished["phase"] == "ready"
    assert node.calls("check") == ["v2"]


def test_supervisor_crash_during_drain_resumes_batch_without_replaying_authorized_publish(postiz, fleet):
    node = fleet.install(heartbeat=1)
    original = node.await_ready("v1")
    node.hold("upload-video")
    fleet.publish(node, postiz, "survivor")
    wait_for(lambda: node.calls("upload-video"))
    release = fleet.release("v2")
    batch, = release["batches"]
    wait_for(lambda: any(p.get("phase") == "draining" for p in fleet.events("progress")))
    node.signal("pid", signal.SIGKILL)
    node.host.wait(5)
    node.start()
    wait_for(lambda: any(d.get("batchId") == batch["batchId"] for d in fleet.events("discover")))
    assert node.status()["activeCount"] == 1 and node.installs() == ["v1"]
    node.release("upload-video")
    assert node.await_ready("v2") != original
    finished, = fleet.status(release)["batches"]
    assert finished["batchId"] == batch["batchId"] and finished["phase"] == "ready"
    receipt = fleet.receipt("survivor")
    assert receipt["state"] == "succeeded" and receipt["sessionId"] == original
    assert node.installs() == ["v1", "v2"] and node.calls("upload-video") == ["v1"]
    assert len(postiz[0]) == 1


@pytest.mark.parametrize("point", ["staging", "after-switch", "activated", "validating"])
def test_host_restart_continues_the_same_batch_with_one_installed_image(fleet, point):
    node = fleet.install()
    original = node.await_ready("v1")
    node.hold(point)
    release = fleet.release("v2")
    batch, = release["batches"]
    marker = node.home / "blocked"
    wait_for(lambda: (marker.exists() and marker.read_text() == point) or node.calls("check"))
    assert marker.exists() and marker.read_text() == point
    pre_activation = point in ("staging", "after-switch")
    assert node.status()["revision"] == fleet.pins["v1" if pre_activation else "v2"]
    if not pre_activation:
        assert (node.root / ".versions/previous/release.revision").read_text() == fleet.pins["v1"]
    if point == "validating":
        assert any(e["phase"] == "switched" for e in fleet.events("progress"))
    node.crash()
    node.release(point)
    node.start()
    fresh = node.await_ready("v2")
    assert fresh != original and node.calls("check") == ["v2"]
    assert node.installs() == ["v1", "v2"]
    final, = fleet.status(release)["batches"]
    assert final["batchId"] == batch["batchId"] and final["phase"] == "ready"
    assert [e["sessionId"] for e in fleet.events("progress") if e["phase"] == "ready"] == [fresh]


@pytest.mark.parametrize("fleet", ["registered", "assigned", "notified"], indirect=True)
def test_lost_gateway_is_recovered_by_busy_worker_without_admin_requests(postiz, summary_clock, fleet):
    node = fleet.install(heartbeat=1)
    session = node.await_ready("v1")
    node.hold("upload-video")
    fleet.publish(node, postiz, "single")
    wait_for(lambda: node.calls("upload-video"))
    wait_for(lambda: fleet.events("heartbeat"))
    before = len(fleet.events("heartbeat"))
    try:
        fleet.release("v2")
    except httpx.TransportError:
        pass  # A notification can race the HTTP reply. Verify the process exit independently.
    fleet.verify_crash()
    if fleet.point != "notified":
        wait_for(lambda: any("end" in e for e in fleet.events("heartbeat")[before:]))
        assert not any(e.get("hint") for e in fleet.events("heartbeat"))
        if fleet.point == "assigned":
            fleet.lose_binding(session)
        summary_clock(10)
    expected = "report" if fleet.point == "assigned" else "heartbeat"
    recovered = wait_for(lambda: next((e for e in fleet.events(expected) if e.get("hint")), None), timeout=4)
    assert recovered["sessionId"] == session
    print("sender killed after", fleet.point, "hint via", expected)
    draining = wait_for(lambda: next((e for e in fleet.events("progress") if e["phase"] == "draining"), None))
    assert draining["batchId"] == recovered["hint"] and node.status()["activeCount"] == 1
    node.release("upload-video")
    assert node.await_ready("v2") != session
    record = fleet.b.internal.get("/internal/releases/" + draining["releaseId"]).raise_for_status().json()
    batch, = record["batches"]
    assert batch["batchId"] == draining["batchId"] and batch["phase"] == "ready"
    assert node.installs() == ["v1", "v2"] and node.calls("upload-video") == ["v1"]
    assert fleet.b.internal.get("/internal/occurrences/single").json()["state"] == "succeeded"


@pytest.mark.parametrize("fleet", ["ready"], indirect=True)
def test_ready_commit_survives_sender_death_and_advances_peer_without_admin_query(postiz, summary_clock, fleet):
    trial = fleet.install(gateway=fleet.a)
    next_node = fleet.install(heartbeat=1)
    trial.await_ready("v1")
    next_node.await_ready("v1")
    next_node.hold("upload-video")
    fleet.publish(next_node, postiz, "follower")
    wait_for(lambda: next_node.calls("upload-video"))
    release = fleet.release("v2")
    assert release["batches"][0]["machineId"] == trial.machine
    fleet.verify_crash()
    assert trial.calls("check") == ["v2"]
    summary_clock(10)
    wait_for(lambda: any(p.get("machineId") == next_node.machine and p["phase"] == "draining"
                         for p in fleet.events("progress")), timeout=4)
    next_node.release("upload-video")
    next_node.await_ready("v2")
    trial.crash()
    trial.env["SAU_GATEWAY_URL"] = str(fleet.b.public.base_url)
    trial.start()
    trial.await_ready("v2")
    result = fleet.b.internal.get("/internal/releases/" + release["releaseId"]).raise_for_status().json()
    assert result["onlineReady"]
    assert [(b["machineId"], b["phase"]) for b in result["batches"]] == [
        (trial.machine, "ready"), (next_node.machine, "ready"),
    ]
    for node in (trial, next_node):
        assert node.calls("check") == ["v2"] and node.installs() == ["v1", "v2"]
    assert next_node.calls("upload-video") == ["v1"] and len(postiz[0]) == 1


def test_worker_contact_cannot_renew_a_disconnected_supervisor_or_confirm_a_replacement(
        postiz, fleet, monkeypatch):
    def wait_past(batch):
        until = datetime.fromisoformat(batch["validationDeadline"]).timestamp()
        time.sleep(max(0, until - time.time() + .25))

    node = fleet.install(heartbeat=1)
    session = node.await_ready("v1")
    wait_for(lambda: fleet.events("claim"))
    node.signal("pid", signal.SIGSTOP)
    monkeypatch.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "4")
    release = fleet.release("v2")
    first, = release["batches"]
    wait_for((node.state / "upgrade-hint.json").exists)
    worker(fleet.a, MACHINES[1], target="windows-x86_64")
    identity = {"sessionId": session, "revision": fleet.pins["v1"], "target": first["target"]}
    # Both listeners see the first timer. Only the explicitly matching contact extends it.
    wait_for(lambda: any(e.get("hint") == first["batchId"] for e in fleet.events("heartbeat")))
    time.sleep(1)
    poll(fleet.b, node.machine, batchId=first["batchId"], **identity)
    renewed, = fleet.status(release)["batches"]
    assert renewed["validationDeadline"] > first["validationDeadline"]
    fleet.lose_binding(session)
    wait_for(lambda: any(e.get("hint") == first["batchId"] for e in fleet.events("report")))
    poll(fleet.a, node.machine, **identity)
    poll(fleet.b, node.machine, batchId=str(uuid4()), **identity)
    wait_past(first)
    assert fleet.status(release)["batches"] == [renewed]
    wait_past(renewed)
    expired, replacement = fleet.status(release)["batches"]
    assert expired["phase"] == "expired" and replacement["replacementFor"] == first["batchId"]
    assert replacement["machineId"] == MACHINES[1] and replacement["target"] == "windows-x86_64"
    assert replacement["phase"] == "assigned"
    late = {**release, **first}
    assert not progress(fleet.b, node.machine, late, "ready", sessionId=session)["confirmed"]
    assert fleet.status(release)["batches"][-1] == replacement
    progress(fleet.a, node.machine, late, "defect", reason="late activation defect")
    paused = fleet.status(release)
    assert paused["pauseReason"] and paused["batches"][-1]["phase"] == "paused"
    node.signal("pid", signal.SIGCONT)
    wait_for(lambda: not (node.state / "upgrade-hint.json").exists())
    fleet.publish(node, postiz, "resumed")
    wait_for(lambda: fleet.receipt("resumed")["state"] == "succeeded")
    assert node.await_ready("v1") == session and node.installs() == ["v1"]
    assert node.calls("upload-video") == ["v1"]


def test_crash_and_offline_return_catch_up_to_approved_release_without_a_configured_check(fleet, monkeypatch):
    node = fleet.install(check=False)
    original = node.await_ready("v1")
    initial = len(fleet.events("discover"))
    node.signal("workerPid", signal.SIGKILL)
    wait_for(lambda: len(fleet.events("discover")) > initial, timeout=3)
    assert node.await_ready("v1") != original
    assert node.status()["lastExit"]["reason"] == "unexpected"

    node.stop()
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "3")
    time.sleep(3.2)
    release = fleet.release("v2")
    assert not release["onlineReady"] and not release["batches"]
    first = fleet.install(approved=True, heartbeat=1)
    first.await_ready("v2")
    approved, = fleet.status(release)["batches"]
    assert approved["phase"] == "ready" and approved["machineId"] == first.machine
    node.start()
    node.await_ready("v2")
    first_batch, catchup = fleet.status(release)["batches"]
    assert first_batch == approved and catchup["machineId"] == node.machine
    assert catchup["phase"] == "ready" and catchup["checkSkipped"]
    assert node.installs() == ["v1", "v2"] and node.calls("check") == []
    assert first.installs() == ["v2"] and first.calls("check") == ["v2"]


@pytest.mark.parametrize("point", ["before-switch", "after-switch", "activated"])
def test_no_worker_remains_when_activated_batch_expires_and_restart_restores_previous(fleet, monkeypatch, point):
    node = fleet.install()
    original = node.await_ready("v1")
    node.hold(point)
    with monkeypatch.context() as short:
        short.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "4")
        release = fleet.release("v2")
        wait_for((node.home / "blocked").exists)
        assert not node.status()["workerPid"]
        node.crash()
        before, = fleet.status(release)["batches"]
        assert before["phase"] == "staging"
    assert poll(fleet.b, MACHINES[1], target="windows-x86_64")["assignment"] is None
    deadline = datetime.fromisoformat(before["validationDeadline"]).timestamp()
    time.sleep(max(0, deadline - time.time() + .3))
    expired, replacement = fleet.status(release)["batches"]
    assert expired["phase"] == "expired" and replacement["replacementFor"] == before["batchId"]
    assert replacement["machineId"] == MACHINES[1]
    node.release(point)
    node.start()
    assert node.await_ready("v1") != original
    assert node.installs() == ["v1", "v2"] and not node.calls("check")
    restored = fleet.status(release)
    assert not restored["pauseReason"] and restored["batches"] == [expired, replacement]


def test_assignment_then_post_during_inflight_lookup_only_runs_on_new_worker(postiz, fleet, gateway_env):
    with psycopg.connect(gateway_env) as db:
        # Keep the first claim inside its last lookup until both transactions have committed.
        db.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
        node = fleet.install()
        original = node.await_ready("v1")
        wait_for(lambda: db.execute("""
            SELECT 1 FROM pg_locks WHERE relation = 'media_preparation'::regclass AND NOT granted
        """).fetchone())
        release = fleet.release("v2")
        fleet.publish(node, postiz, "during-lookup")
        poll, = fleet.events("claim")
        assert poll["sessionId"] == original and "end" not in poll
    wait_for(lambda: poll.get("hint"), timeout=3)
    assert poll["hint"] == release["batches"][0]["batchId"] and not poll["hasTask"]
    wait_for(lambda: fleet.receipt("during-lookup")["state"] == "succeeded")
    fresh = node.await_ready("v2")
    assert fresh != original and fleet.receipt("during-lookup")["sessionId"] == fresh
    assert node.installs() == ["v1", "v2"] and node.calls("upload-video") == ["v2"]
    assert len(postiz[0]) == 1


def test_first_report_throttled_during_switch_keeps_the_active_batch(fleet, monkeypatch):
    from fastapi import HTTPException
    from sau_gateway.database import Store

    node = fleet.install()
    node.await_ready("v1")
    report = Store.report
    throttled = False

    def throttle_once(store, session, client):
        nonlocal throttled
        if (not throttled and session.mode == "worker" and session.installation
                and session.installation.revision == fleet.pins["v2"]):
            throttled = True
            # The Supervisor will discover again before the Worker can retry.
            raise HTTPException(503, "Presence recovering", headers={"Retry-After": "7"})
        return report(store, session, client)

    monkeypatch.setattr(Store, "report", throttle_once)
    fleet.release("v2")
    node.await_ready("v2")
    assert throttled
    assert node.installs() == ["v1", "v2"]
