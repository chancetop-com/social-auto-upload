"""Observe scheduling through two Gateway listeners and signed desktop requests."""
from concurrent.futures import ThreadPoolExecutor
import os
import time
from uuid import uuid4

import pytest

from gateway_fixture import MACHINES, desktop_auth, isolated_channel, live_gateway, loopback_tls
from test_publish_api import claim, session_report, video
from test_releases import TARGET, manifest, poll, post, progress, session


def worker(gateway, machine, *, slots=1, target=TARGET):
    sid = str(uuid4())
    report = {
        **session_report(sid), "freeSlots": slots,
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


@pytest.mark.parametrize("worker_polls", [False, True])
def test_next_batch_needs_a_new_worker_report_after_reconnect(gateway, monkeypatch, worker_polls):
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
    first, next_machine = MACHINES[:2]
    worker(gateway, first)
    release = register(gateway, manifest())
    trial = {**release, **release["batches"][0]}
    report = worker(gateway, next_machine)
    time.sleep(1.1)
    poll(gateway, next_machine, revision="0" * 40)
    if worker_polls:
        assert claim(gateway, report["sessionId"], next_machine) is None
    for phase in ("draining", "staging", "switched"):
        assert progress(gateway, first, trial, phase)["active"]
    sid = session(gateway, first, trial, "worker", releaseCheckConfigured=False)
    assert progress(gateway, first, trial, "ready", sessionId=sid)["confirmed"]
    assert [batch["phase"] for batch in batches(gateway, release)] == ["ready"]
    post(gateway, "/session/report", report, next_machine)
    _, second = batches(gateway, release)
    assert second["machineId"] == next_machine and second["phase"] == "assigned"


@pytest.fixture(params=[False, True], ids=["database", "redis"])
def release_api(gateway_env, monkeypatch, request):
    use_redis = request.param
    if use_redis:
        if not (url := os.getenv("GATEWAY_TEST_REDIS_URL")):
            pytest.skip("set GATEWAY_TEST_REDIS_URL for Redis presence")
        monkeypatch.setenv("GATEWAY_REDIS_URL", url)
        monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", isolated_channel("ready"))
    with live_gateway() as api:
        yield api


def test_revoked_installation_needs_a_new_worker_before_the_next_batch(release_api):
    api = release_api
    first, second = MACHINES[:2]
    worker(api, first)
    release = register(api, manifest())
    trial = {**release, **release["batches"][0]}
    revoked = worker(api, second)["sessionId"]
    api.internal.post(f"/internal/sessions/{revoked}/revoke").raise_for_status()
    for phase in ("draining", "staging", "switched"):
        assert progress(api, first, trial, phase)["active"]
    sid = session(api, first, trial, "worker", releaseCheckConfigured=False)
    assert progress(api, first, trial, "ready", sessionId=sid)["confirmed"]
    for extra in ({"sessionId": revoked}, {}):
        assert not poll(api, second, revision="0" * 40, **extra)["assignment"]
        assert [b["phase"] for b in batches(api, release)] == ["ready"]
    worker(api, second)
    _, admitted = batches(api, release)
    assert admitted["machineId"] == second and admitted["phase"] == "assigned"


def test_ready_status_requires_more_than_discovery_and_claims(release_api, monkeypatch):
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
    api = release_api
    machine = MACHINES[0]
    worker(api, machine)
    release = register(api, manifest())
    trial = {**release, **release["batches"][0]}
    for phase in ("draining", "staging", "switched"):
        assert progress(api, machine, trial, phase)["active"]
    sid = session(api, machine, trial, "worker", releaseCheckConfigured=False)
    assert progress(api, machine, trial, "ready", sessionId=sid)["confirmed"]
    assert register(api, manifest())["onlineReady"]

    time.sleep(1.1)
    poll(api, machine, revision=trial["revision"])
    assert claim(api, sid, machine) is None
    release = register(api, manifest())
    node, = release["nodes"]
    assert node["online"] and node["workerOnline"]
    assert not release["onlineReady"]
    assert node["workerConfirmed"] is False


def test_online_ready_follows_the_current_pair_after_a_completed_rollout(release_api):
    api, machine = release_api, MACHINES[0]
    worker(api, machine)
    release = register(api, manifest())
    trial = {**release, **release["batches"][0]}
    for phase in ("draining", "staging", "switched"):
        assert progress(api, machine, trial, phase)["active"]
    sid = session(api, machine, trial, "worker", releaseCheckConfigured=False)
    assert progress(api, machine, trial, "ready", sessionId=sid)["confirmed"]
    path = "/internal/releases/" + release["releaseId"]
    assert api.internal.get(path).raise_for_status().json()["onlineReady"]

    installation = {"machineId": machine, "revision": trial["revision"], "target": TARGET}
    for change in ({"cliRelease": None, "preparedStarts": False, "capabilities": []},
                   {"release": "old"}, {"cliRelease": "old"}, {"preparedStarts": False},
                   {"capabilities": [{"platform": "tiktok", "action": "check"}]}):
        session(api, machine, trial, "worker", installation=installation, **change)
        status = api.internal.get(path).raise_for_status().json()
        node, = status["nodes"]
        assert node["workerOnline"] and node["workerConfirmed"]
        assert not status["onlineReady"] and not node["ready"]
        assert [b["phase"] for b in status["batches"]] == ["ready"]
    session(api, machine, trial, "worker", installation=installation)
    assert api.internal.get(path).raise_for_status().json()["onlineReady"]


def test_only_current_explicit_contact_renews_across_restart(gateway_env, monkeypatch):
    from datetime import datetime

    def wait_past(batch):
        deadline = datetime.fromisoformat(batch["validationDeadline"]).timestamp()
        time.sleep(max(0, deadline - time.time() + .2))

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
        wait_past(original)
        assert batches(restarted, release) == [renewed]
        wait_past(renewed)
        expired, replacement = batches(restarted, release)
        assert expired["phase"] == "expired"
        assert replacement["replacementFor"] == original["batchId"]
        assert replacement["machineId"] == b and replacement["phase"] == "assigned"
        assert not progress(peer, a, {**release, **original}, "ready")["confirmed"]


def test_previous_worker_cannot_claim_after_replacement(gateway):
    machine = MACHINES[0]
    original = worker(gateway, machine)
    current = worker(gateway, machine)
    task = video("current-binding-only")
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    stale = gateway.public.post("/publish-task/claim", auth=desktop_auth(machine),
                                json={"sessionId": original["sessionId"], "waitSeconds": 0})
    assert stale.status_code in (404, 409) or stale.json()["task"] is None
    assert claim(gateway, current["sessionId"])["task"] == task


def test_committed_claim_outweighs_a_delayed_free_slot_report(gateway):
    idle, claimed = MACHINES[:2]
    worker(gateway, idle)
    owner = worker(gateway, claimed)
    task = video("claimed-before-registration")
    gateway.internal.post("/internal/occurrences", json=task).raise_for_status()
    grant = claim(gateway, owner["sessionId"], claimed)
    assert grant["task"] == task
    post(gateway, "/session/report", owner, claimed)
    release = register(gateway, manifest())
    batch, = batches(gateway, release)
    assert batch["machineId"] == idle
    status = gateway.internal.get("/internal/occurrences/" + task["workflowId"]).json()
    assert status["sessionId"] == owner["sessionId"] and status["state"] == "claimed"


def test_late_defect_immediately_rechecks_available_approved_catchup(gateway):
    a, b = MACHINES[:2]
    worker(gateway, a)
    good = register(gateway, manifest())
    initial = {**good, **good["batches"][0]}
    for phase in ("draining", "staging", "switched"):
        progress(gateway, a, initial, phase)
    sid = session(gateway, a, initial, "worker", releaseCheckConfigured=False)
    assert progress(gateway, a, initial, "ready", sessionId=sid)["confirmed"]

    bad = register(gateway, manifest("2" * 40))
    trial = {**bad, **bad["batches"][0]}
    for phase in ("draining", "staging", "switched"):
        progress(gateway, a, trial, phase)
    sid = session(gateway, a, trial, "worker", releaseCheckConfigured=False)
    assert progress(gateway, a, trial, "ready", sessionId=sid)["confirmed"]
    worker(gateway, b)
    assert batches(gateway, bad)[-1]["phase"] == "assigned"
    progress(gateway, a, trial, "defect", reason="late paired runtime failure")
    assert batches(gateway, bad)[-1]["phase"] == "paused"
    catchup = batches(gateway, good)[-1]
    assert catchup["machineId"] == b and catchup["phase"] == "assigned"


def test_concurrent_releases_keep_only_latest_pin_even_when_older_registration_replays(gateway_env):
    with live_gateway() as a, live_gateway() as b:
        worker(a, MACHINES[0])
        worker(b, MACHINES[1], target="windows-x86_64")
        with ThreadPoolExecutor(2) as pool:
            releases = list(pool.map(register, (a, b), (manifest(), manifest("2" * 40))))
        statuses = [register(b, manifest(r["revision"])) for r in releases]
        latest, = [r for r in statuses if not r["superseded"]]
        retired, = [r for r in statuses if r["superseded"]]
        assert all(batch["phase"] == "superseded" for batch in retired["batches"])
        active, = latest["batches"]
        assert active["phase"] == "assigned"
        assert batches(a, latest) == [active]


def test_wrong_target_cannot_renew_or_redirect_an_existing_assignment(gateway):
    machine = MACHINES[0]
    report = worker(gateway, machine)
    release = register(gateway, manifest())
    assignment = {**release, **release["batches"][0]}
    wrong = poll(gateway, machine, sessionId=report["sessionId"], revision="0" * 40,
                 target="windows-x86_64", batchId=assignment["batchId"])
    assert wrong["assignment"] is None
    assert batches(gateway, release) == release["batches"]
    assert progress(gateway, machine, assignment, "draining")["active"]


def test_migrated_registration_recovers_and_expires_without_any_worker(gateway_env, monkeypatch):

    import psycopg

    from sau_gateway.database import downgrade, migrate

    monkeypatch.setenv("GATEWAY_RELEASE_DISCONNECT_SECONDS", "2")
    with live_gateway() as initial:
        for machine in MACHINES[:2]:
            assert poll(initial, machine)["assignment"] is None

    # Reproduce a registration from the previous schema committed before
    # discovery, with neither a valid Worker nor a notification producer.
    downgrade(gateway_env, "0004_live_session_commands")
    release_id = uuid4()
    with psycopg.connect(gateway_env) as db:
        db.execute(
            "INSERT INTO desktop_release (release_id, revision, version) VALUES (%s, %s, '0.1.0')",
            (release_id, "1" * 40),
        )
    migrate(gateway_env)
    with live_gateway() as restarted:
        release = {"releaseId": str(release_id)}
        first, = batches(restarted, release)
        assert first["phase"] == "assigned"
        time.sleep(2.25)
        expired, second = batches(restarted, release)
        assert expired["phase"] == "expired"
        assert second["machineId"] != first["machineId"] and second["phase"] == "assigned"
