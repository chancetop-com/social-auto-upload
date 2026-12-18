"""Observe scheduling through two Gateway listeners and signed desktop requests."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from gateway_fixture import MACHINES, live_gateway, loopback_tls
from test_releases import TARGET, manifest, poll, post, progress, session


def worker(gateway, machine, *, slots=1, target=TARGET):
    sid = str(uuid4())
    report = {
        "sessionId": sid, "mode": "worker", "release": "0.1.0", "cliRelease": "0.1.0",
        "preparedStarts": True, "capacity": 1, "freeSlots": slots, "providers": [],
        "capabilities": [{"platform": "tiktok", "action": "upload-video"}],
        "installation": {"machineId": machine, "target": target, "revision": "0" * 40},
    }
    post(gateway, "/session/report", report, machine)
    return report


def register(gateway, release):
    response = gateway.internal.post("/internal/releases", json=release)
    response.raise_for_status()
    return response.json()


def batches(gateway, release):
    response = gateway.internal.get("/internal/releases/" + release["releaseId"])
    response.raise_for_status()
    return response.json()["batches"]


def test_concurrent_registration_assigns_idle_machine_once_without_discovery(gateway_env, tmp_path):
    tls = loopback_tls(tmp_path)
    with live_gateway(tls=tls) as a, live_gateway(tls=tls) as b:
        idle, busy = MACHINES[:2]
        worker(a, idle)
        worker(b, busy, slots=0, target="windows-x86_64")
        with ThreadPoolExecutor(2) as pool:
            first, duplicate = pool.map(lambda gateway: register(gateway, manifest()), (a, b))
        assert duplicate["releaseId"] == first["releaseId"]
        batch, = batches(b, first)
        assert batch["machineId"] == idle and batch["phase"] == "assigned"


def test_first_report_and_ready_drive_rollout_to_last_busy_machine(gateway):
    release = register(gateway, manifest())
    idle, busy = MACHINES[:2]
    worker(gateway, idle)
    first, = batches(gateway, release)
    assert first["machineId"] == idle
    worker(gateway, busy, slots=0, target="windows-x86_64")
    assignment = {**release, **first}
    for phase in ("draining", "staging", "switched"):
        assert progress(gateway, idle, assignment, phase)["active"]
    sid = session(gateway, idle, assignment, "worker", releaseCheckConfigured=False)
    assert progress(gateway, idle, assignment, "ready", sessionId=sid)["confirmed"]
    ready, second = batches(gateway, release)
    assert ready["phase"] == "ready"
    assert second["machineId"] == busy and second["phase"] == "assigned"
    assert second["target"] == "windows-x86_64"


def test_only_current_explicit_contact_renews_across_restart(gateway_env, monkeypatch):
    import time

    monkeypatch.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "2")
    a, b = MACHINES[:2]
    old = {"revision": "0" * 40}
    with live_gateway() as first:
        report = worker(first, a)
        release = register(first, manifest())
        original, = batches(first, release)
        assert poll(first, b, **old)["assignment"] is None
    with live_gateway() as restarted, live_gateway() as peer:
        post(peer, "/session/report", report, a)
        poll(peer, a, **old)
        poll(peer, a, batchId=str(uuid4()), **old)
        poll(peer, b, batchId=original["batchId"], **old)
        assert batches(peer, release) == [original]
        time.sleep(.5)
        poll(peer, a, batchId=original["batchId"], **old)
        renewed, = batches(peer, release)
        assert renewed["validationDeadline"] > original["validationDeadline"]
        time.sleep(1.65)
        assert batches(restarted, release) == [renewed]
        time.sleep(.65)
        expired, replacement = batches(restarted, release)
        assert expired["phase"] == "expired"
        assert replacement["replacementFor"] == original["batchId"]
        assert replacement["machineId"] == b and replacement["phase"] == "assigned"
        assert not progress(peer, a, {**release, **original}, "ready")["confirmed"]
