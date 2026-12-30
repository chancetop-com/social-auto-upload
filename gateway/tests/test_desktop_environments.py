"""Independent DEV and UAT release drills. Every endpoint and Git fetch is local."""
from contextlib import ExitStack
import json
import os
import subprocess

import pytest

from gateway_fixture import independent_redis_servers, live_gateway
from installed_fixture import Fleet, GIT, ROOT, fleet, local_services, wait_for


def prepare_source(lab):
    def git(*args):
        return subprocess.check_output(["git", "-C", lab.repo, *args], text=True,
                                       env={**GIT, "HOME": str(lab.tmp), "PATH": os.defpath}).strip()

    # The operator CLI checks the origin's name. The synthetic checkout can
    # only use file transport and the desktop fetches directly from its path.
    git("remote", "add", "origin", "https://github.com/chancetop-com/social-auto-upload.git")
    for file in ("cli/sau_cli.py", "cli-service/sau_worker/__init__.py"):
        path = lab.repo / file
        path.write_text(path.read_text().replace("0.1.0", "0.2.0"))
    (lab.repo / "fixture-version").write_text("0.2.0")
    git("add", ".")
    git("commit", "-qm", "update both desktop packages")
    lab.pins["v2"] = git("rev-parse", "HEAD")
    git("restore", "--source", lab.pins["v1"], "--worktree", "--staged", ".")
    git("commit", "-qm", "restore the last verified pair")
    lab.pins["recovery"] = git("rev-parse", "HEAD")
    assert git("rev-parse", "HEAD^{tree}") == git("rev-parse", lab.pins["v1"] + "^{tree}")


@pytest.fixture
def environments(tmp_path, monkeypatch, request, another_gateway_database):
    dev_redis = local_services()
    uat_db = os.getenv("GATEWAY_TEST_UAT_DATABASE_URL")
    uat_redis = os.getenv("GATEWAY_TEST_UAT_REDIS_URL")
    if not uat_db or not uat_redis:
        pytest.skip("supply separate disposable loopback UAT PostgreSQL and Redis")
    if uat_db == os.environ["GATEWAY_TEST_DATABASE_URL"]:
        pytest.fail("DEV and UAT must use separate PostgreSQL databases")
    with monkeypatch.context() as other:
        other.setenv("GATEWAY_TEST_DATABASE_URL", uat_db)
        other.setenv("GATEWAY_TEST_REDIS_URL", uat_redis)
        local_services()
    with independent_redis_servers((dev_redis, uat_redis)), ExitStack() as cleanup:
        monkeypatch.setenv("GATEWAY_RELEASE_NAMESPACE", "dev")
        dev = request.getfixturevalue("fleet")
        dev_admin = cleanup.enter_context(live_gateway())
        with monkeypatch.context() as other:
            other.setenv("GATEWAY_TEST_DATABASE_URL", uat_db)
            other.setenv("GATEWAY_TEST_REDIS_URL", uat_redis)
            cleanup.enter_context(another_gateway_database(other))
            other.setenv("GATEWAY_REDIS_URL", uat_redis)
            directory = tmp_path / "uat"
            directory.mkdir()
            other.setenv("GATEWAY_RELEASE_NAMESPACE", "uat")
            uat = Fleet(directory, cleanup, None)
            uat_admin = cleanup.enter_context(live_gateway())
        yield {"dev": (dev, dev_admin), "uat": (uat, uat_admin)}


def register(lab, admin, namespace, label, *, superseded=False):
    # A caller-owned loopback tunnel. The dedicated registration suite also
    # exercises kubectl ownership, listener replacement and signal cleanup.
    receipt = lab.tmp / "archive"
    script = os.environ.get("REGISTER_RELEASE_SCRIPT", ROOT / "desktop/register-desktop-release.sh")
    result = subprocess.run([
        "/bin/bash", script, "--sau", lab.repo, "--ref", lab.pins[label],
        "--context", "local-" + namespace, "--namespace", namespace, "--reuse-forward",
        "--port", str(admin.internal.base_url.port), "--evidence", receipt, "--allow-unpushed",
    ], capture_output=True, text=True, timeout=15, cwd=lab.tmp,
        env={**GIT, "HOME": str(lab.tmp), "PATH": os.environ["PATH"]})
    assert result.returncode == 0, result.stderr
    record = json.loads((receipt / "registrations.jsonl").read_text().splitlines()[-1])
    assert record["namespace"] == namespace and record["revision"] == lab.pins[label]
    release = lab.status(record)
    assert release["revision"] == record["revision"] and release["superseded"] is superseded
    assert release["version"] == record["version"]
    if superseded:
        assert json.JSONDecoder().raw_decode(result.stdout)[0]["superseded"] is True
    return release


def control(node, *args):
    return json.loads(subprocess.check_output(
        [node.root / "cli-service", *args], env=node.env, cwd=node.home, text=True, timeout=20))


def verify(node, label, version):
    session = node.await_ready(label)
    status = control(node, "status")
    assert status["gatewayOrigin"] == str(node.lab.b.public.base_url)
    assert status["sessionId"] == session
    assert status["revision"] == node.lab.pins[label]
    assert status["release"] == status["cliRelease"] == version
    report = node.lab.session(session)
    assert report is not None
    assert report["online"] and report["mode"] == "worker" and report["preparedStarts"]
    assert report["installation"]["revision"] == node.lab.pins[label]
    assert report["release"] == report["cliRelease"] == version
    assert [p["profileId"] for provider in report["providers"] for p in provider["profiles"]] == [node.home.name]
    return session


def test_new_gateway_reads_the_active_desktop_release_and_session(fleet):
    initial = fleet.release("v1")
    node = fleet.install(approved=True, heartbeat=1)
    session = verify(node, "v1", "0.1.0")
    wait_for(lambda: fleet.status(initial)["onlineReady"])

    # A fresh listener shares the stores but has never seen this worker.
    with live_gateway() as replacement:
        status = replacement.internal.get("/internal/releases/" + initial["releaseId"]).raise_for_status().json()
        assert status["revision"] == fleet.pins["v1"] and not status["superseded"]
        assert status["onlineReady"] and status["version"] == "0.1.0"
        worker, = status["nodes"]
        assert worker["workerSessionId"] == session and worker["workerConfirmed"]
        report = replacement.internal.get("/internal/sessions/" + session).raise_for_status().json()
        assert report["online"] and report["installation"]["revision"] == fleet.pins["v1"]


def test_independent_desktop_rollout_and_compatible_recovery(environments):
    installed = {}
    for namespace, (lab, admin) in environments.items():
        prepare_source(lab)
        release = register(lab, admin, namespace, "v1")
        node = lab.install(approved=True, alias=namespace + "-trial", heartbeat=1)
        session = verify(node, "v1", "0.1.0")
        check = control(node, "check", "--provider", "local-chrome", "--profile-id", node.home.name,
                        "--platform", "tiktok")
        receipt = lab.receipt(check["workflowId"])["receipt"]
        assert receipt["cloudConnected"] and receipt["profileVisible"] and receipt["cliInvoked"]
        assert receipt["platformLogin"] == "valid"
        installed[namespace] = node, session, release
    for namespace, (lab, admin) in environments.items():
        other = "uat" if namespace == "dev" else "dev"
        peer, peer_session, peer_release = installed[other]
        node, session, initial = installed[namespace]
        assert lab.a.internal.get("/internal/releases/" + peer_release["releaseId"]).status_code == 404
        assert lab.session(peer_session) is None
        follower = lab.install(approved=True, alias=namespace + "-second", heartbeat=1)
        verify(follower, "v1", "0.1.0")
        wait_for(lambda: lab.status(initial)["onlineReady"])
        nodes = [node, follower]
        for machine in nodes:
            machine.hold("check")
        upgrade = register(lab, admin, namespace, "v2")
        batch, = upgrade["batches"]
        first, second = sorted(nodes, key=lambda m: m.machine != batch["machineId"])
        wait_for(lambda: "v2" in first.calls("check"))
        assert len(lab.status(upgrade)["batches"]) == 1 and second.installs() == ["v1"]
        first.release("check")
        wait_for(lambda: "v2" in second.calls("check"))
        assert lab.status(upgrade)["batches"][0]["phase"] == "ready"
        second.release("check")
        for machine in nodes:
            verify(machine, "v2", "0.2.0")
        # A replay is a lookup. Only a new, reviewed recovery commit can
        # replace the active pin, even if its paired sources exactly match v1.
        lookup = register(lab, admin, namespace, "v1", superseded=True)
        assert lookup["releaseId"] == initial["releaseId"] and lab.status(upgrade)["onlineReady"]
        recovery = register(lab, admin, namespace, "recovery")
        assert recovery["releaseId"] not in {upgrade["releaseId"], initial["releaseId"]}
        for machine in nodes:
            fresh = verify(machine, "recovery", "0.1.0")
            assert machine.installs() == ["v1", "v2", "v1"] and not machine.calls("upload-video")
            if machine == node:
                assert fresh != session
                installed[namespace] = node, fresh, recovery
        final = lab.status(recovery)
        assert final["onlineReady"] and final["presenceStatus"] == "ready"
        assert len(final["batches"]) == 2 and all(b["checkWorkflowId"] for b in final["batches"])
        assert verify(peer, "v1" if namespace == "dev" else "recovery", "0.1.0") == peer_session
        assert peer.lab.status(peer_release)["onlineReady"] and not peer.lab.status(peer_release)["superseded"]
