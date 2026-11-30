import base64
import json
import os
import subprocess
import sys
import time

import pytest

from desktop.tests.signing_fixture import CLIENT_ID, CREDENTIALS, assert_signed


def test_staging_builds_runtime_and_probes_before_switch(tmp_path):
    from sau_worker.rollout import ReleaseDefect, StageError, stage

    assignment = {
        "releaseId": "r",
        "batchId": "b",
        "target": "macos-arm64",
        "revision": "a" * 40,
    }
    (tmp_path / "program").mkdir()

    def failing_builder(root, revision, target, image):
        raise StageError("transient git network error")

    def ok_builder(root, revision, target, image):
        (image / "runtime/bin").mkdir(parents=True)
        (image / "runtime/bin/python").write_bytes(b"fixture")
        (image / "release.json").write_text("{}")

    def incomplete_probe(p, a):
        assert p.is_relative_to(tmp_path / ".versions") and a == assignment
        assert (p / "runtime/bin/python").read_bytes() == b"fixture"
        raise ReleaseDefect("paired CLI failed")

    with pytest.raises(StageError):
        stage(tmp_path, assignment, builder=failing_builder, check=incomplete_probe)
    assert not (tmp_path / ".versions/switch").exists()

    with pytest.raises(ReleaseDefect):
        stage(tmp_path, assignment, builder=ok_builder, check=incomplete_probe)
    assert not (tmp_path / ".versions/switch").exists()

    stage(tmp_path, assignment, builder=ok_builder, check=lambda path, a: None)
    assert (tmp_path / ".versions/next/release.revision").read_text() == assignment["revision"]
    assert (tmp_path / ".versions/switch").read_text() == assignment["revision"]
    assert list((tmp_path / "program").iterdir()) == []


@pytest.mark.parametrize("step", ["staged", "old-moved", "committed"])
@pytest.mark.parametrize("windows", [False, True])
def test_login_host_resumes_each_interrupted_rename(tmp_path, step, windows):
    from sau_worker.host import write_host

    root = tmp_path / "operator root"
    versions = root / ".versions"
    state = root / "state"
    versions.mkdir(parents=True)
    state.mkdir()
    new, old = versions / "next", root / "program"
    new.mkdir()
    old.mkdir()
    (old / "release.revision").write_text("a" * 40)
    (new / "release.revision").write_text("b" * 40)
    (versions / "switch").write_text("b" * 40)
    if step in ("old-moved", "committed"):
        old.rename(versions / "previous")
    if step == "committed":
        new.rename(old)
    path = write_host(root, windows=windows)
    pwsh = os.environ.get("SAU_TEST_PWSH")
    if windows and not pwsh:
        pytest.skip("PowerShell required")
    run = [pwsh, "-NoProfile", "-NonInteractive", "-File", path] if windows else ["/bin/sh", path]
    # Exercise the same native recovery used at login without starting a worker.
    subprocess.run([*run, "recover"], check=True, env={**os.environ, "HOME": str(tmp_path)})
    assert (old / "release.revision").read_text() == "b" * 40
    assert (versions / "previous/release.revision").read_text() == "a" * 40
    (versions / "rollback").touch()
    subprocess.run([*run, "recover"], check=True, env={**os.environ, "HOME": str(tmp_path)})
    assert (old / "release.revision").read_text() == "a" * 40


def test_observation_reads_current_revision_and_keeps_machine_id_across_sessions(tmp_path):
    from sau_worker.rollout import installation

    state = tmp_path / "state"
    state.mkdir()
    program = tmp_path / "program"
    program.mkdir()
    (program / "release.json").write_text(json.dumps({"revision": "a" * 40, "target": "macos-arm64"}))
    (program / "release.revision").write_text("a" * 40)
    before = installation(tmp_path)
    assert before["revision"] == "a" * 40 and before["target"] == "macos-arm64"
    assert (state / "machine-id").read_text().strip() == before["machineId"]
    (state / "upgrade.json").write_text(
        json.dumps(
            {
                "batchId": "batch",
                "revision": "b" * 40,
                "target": "macos-arm64",
                "step": "validating",
            }
        )
    )
    assert installation(tmp_path) == before
    (program / "release.json").write_text(json.dumps({"revision": "b" * 40, "target": "macos-arm64"}))
    (program / "release.revision").write_text("b" * 40)
    assert installation(tmp_path) == {**before, "batchId": "batch", "revision": "b" * 40}


def test_grant_drains_before_staging_and_transient_error_does_not_switch(tmp_path, monkeypatch):
    import httpx
    from sau_worker.auth import GatewayAuth
    from sau_worker.rollout import ReleaseAgent, StageError

    (tmp_path / "state").mkdir()
    program = tmp_path / "program"
    program.mkdir()
    (program / "release.json").write_text(json.dumps({"revision": "a" * 40, "target": "macos-arm64"}))
    (program / "release.revision").write_text("a" * 40)
    batch = {
        "batchId": "35bdd7f9-ca24-4c4b-a90e-334be9d69027",
        "releaseId": "84e3d341-a494-4dc8-9030-48b061c27ebc",
        "revision": "c" * 40,
        "target": "macos-arm64",
    }
    phases = []

    def send(request):
        assert_signed(request.headers, request.method, request.url.host, request.url.path, request.content)
        if request.url.path.endswith("/discover"):
            return httpx.Response(200, json={"assignment": batch, "approved": None})
        phases.append(json.loads(request.content)["phase"])
        return httpx.Response(200, json={"active": True, "confirmed": False})

    monkeypatch.setattr("sau_worker.rollout.stage", lambda *a, **kw: (_ for _ in ()).throw(StageError("git timeout")))
    client = httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(send))
    agent = ReleaseAgent(tmp_path, client, GatewayAuth.from_env(CREDENTIALS))
    agent.discover()
    assert agent.needs_drain() and phases == ["draining"]
    assert not agent.after_drain()
    assert phases == ["draining", "draining", "staging"]
    assert not (tmp_path / ".versions/switch").exists()
    assert (program / "release.revision").read_text() == "a" * 40


def test_worker_waits_for_batch_bound_gateway_check_receipt(tmp_path, monkeypatch):
    import asyncio
    from uuid import uuid4

    import httpx
    from sau_worker.worker import Settings, Worker

    (tmp_path / "program").mkdir()
    (tmp_path / "state").mkdir()
    batch = {
        "revision": "d" * 40,
        "target": "macos-arm64",
        "batchId": str(uuid4()),
        "releaseId": str(uuid4()),
        "step": "validating",
    }
    (tmp_path / "program/release.json").write_text(json.dumps(batch))
    (tmp_path / "program/release.revision").write_text(batch["revision"])
    (tmp_path / "state/upgrade.json").write_text(json.dumps(batch))
    monkeypatch.setenv("SAU_INSTALL_ROOT", str(tmp_path))
    monkeypatch.setenv("SAU_RELEASE_CHECK_PROVIDER", "local-chrome")
    monkeypatch.setenv("SAU_RELEASE_CHECK_PROFILE", "fixture")
    monkeypatch.setenv("SAU_RELEASE_CHECK_PLATFORM", "tiktok")
    seen = []

    async def post(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        return httpx.Response(200, json={"confirmed": False, "active": True})

    async def check(self, provider, profile, platform):
        await self.report(discover=False)
        assert (provider, profile, platform) == ("local-chrome", "fixture", "tiktok")
        return {"state": "succeeded", "workflowId": "check.test"}

    monkeypatch.setattr(Worker, "check", check)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
            worker = Worker(Settings.from_env(CREDENTIALS), client)
            worker.cli_release = "0.1.0"
            await worker.report(discover=False)
            assert seen[-1][1]["installation"]["batchId"] == batch["batchId"]
            assert worker.free_slots == 0
            (tmp_path / "state/release-check-result.json").write_text(
                json.dumps(
                    {"batchId": batch["batchId"], "sessionId": str(uuid4()), "checkWorkflowId": "prior-process"}
                )
            )
            assert await worker.validate_release()
            receipt = json.loads((tmp_path / "state/release-check-result.json").read_text())
            assert receipt == {
                "batchId": batch["batchId"],
                "sessionId": worker.session_id,
                "checkWorkflowId": "check.test",
            }
            assert seen[-1][1]["mode"] == "self-check"
            assert seen[-1][1]["sessionId"] != worker.session_id
            assert seen[-1][1]["installation"] == seen[0][1]["installation"]

    asyncio.run(scenario())


@pytest.mark.parametrize("windows", [False, True])
def test_approved_bootstrap_signs_discovery_and_validates_target(tmp_path, windows):
    import platform
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from uuid import uuid4

    from desktop.tests.test_bootstrap import DESKTOP

    requests = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            wire_body = self.rfile.read(int(self.headers["Content-Length"]))
            assert_signed(self.headers, "POST", "127.0.0.1", self.path, wire_body)
            requests.append((self.path, json.loads(wire_body)))
            if self.path == "/auth/session":
                body = json.dumps({"token": str(uuid4()), "deviceId": requests[-1][1]["deviceId"]}).encode()
            else:
                body = json.dumps(
                    {
                        "approved": {
                            "releaseId": str(uuid4()),
                            "revision": "b" * 40,
                            "target": "wrong-target",
                            "version": "0.1.0",
                        },
                    }
                ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    if windows and not os.environ.get("SAU_TEST_PWSH"):
        pytest.skip("PowerShell required")
    if not windows and platform.system() != "Darwin":
        pytest.skip("macOS bootstrap required")
    root = tmp_path / "Worker root"
    args = (
        [
            os.environ["SAU_TEST_PWSH"],
            "-NoProfile",
            "-File",
            DESKTOP / "bootstrap.ps1",
            "-Approved",
            "-InstallRoot",
            root,
        ]
        if windows
        else ["/bin/sh", DESKTOP / "bootstrap.sh", "--approved", root]
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
        thread = Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        env = {
            **os.environ,
            "HOME": str(tmp_path),
            **CREDENTIALS,
            "SAU_GATEWAY_URL": f"http://127.0.0.1:{peer.server_port}",
            "LOCALAPPDATA": str(tmp_path),
            "PROCESSOR_ARCHITECTURE": "AMD64",
        }
        try:
            run = subprocess.run(args, env=env, text=True, capture_output=True, timeout=20, check=False)
        finally:
            peer.shutdown()
    assert run.returncode, run.stdout
    assert [path for path, _ in requests] == ["/auth/session", "/session/release/discover"]
    assert requests[0][1]["deviceId"] == requests[1][1]["machineId"]
    assert not (root / "state/machine-id").exists()
    assert not (root / "state/session-token").exists()
    assert not (root / "program").exists()
    assert "release revision or target" in run.stderr.lower()


@pytest.mark.skipif(os.name == "nt", reason="POSIX kill injection")
def test_interrupted_staging_can_retry_and_switch(tmp_path):
    from sau_worker.host import write_host
    from sau_worker.rollout import stage

    root = tmp_path / "operator"
    root.mkdir()
    program = root / "program"
    program.mkdir()
    (program / "release.revision").write_text("a" * 40)
    revision = "b" * 40
    ready = tmp_path / "partial"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import sys, time
from sau_worker.rollout import stage
def slow_builder(root, rev, target, image):
    (image / "runtime/bin").mkdir(parents=True)
    (image / "runtime/bin/python").write_bytes(b"partial")
    Path(sys.argv[2]).touch()
    time.sleep(60)
stage(Path(sys.argv[1]), {"revision": sys.argv[3], "target": "macos-arm64"}, builder=slow_builder)
""",
            root,
            ready,
            revision,
        ]
    )
    try:
        until = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < until:
            time.sleep(0.02)
        assert ready.exists()
    finally:
        child.kill()
        child.wait(5)
    assert (program / "release.revision").read_text() == "a" * 40

    def ok_builder(r, rev, target, image):
        (image / "runtime/bin").mkdir(parents=True)
        (image / "runtime/bin/python").write_bytes(b"complete new runtime")

    stage(root, {"revision": revision, "target": "macos-arm64"}, builder=ok_builder, check=lambda *_: None)
    path = write_host(root, windows=False)
    subprocess.run([path, "recover"], check=True)
    assert (program / "release.revision").read_text() == revision
    assert (program / "runtime/bin/python").read_bytes() == b"complete new runtime"


def test_foreground_run_enters_recoverable_host_before_loading_program(tmp_path):
    from sau_worker.desktop import launcher_script

    launcher = tmp_path / "cli-service"
    launcher.write_text(launcher_script(windows=False))
    launcher.chmod(0o700)
    host = tmp_path / "release-host.sh"
    host.write_text("#!/bin/sh\nexit 17\n")
    host.chmod(0o700)
    assert subprocess.run([launcher, "run"], check=False).returncode == 17
    windows = launcher_script(windows=True)
    assert "release-host.ps1" in windows and '=="run"' in windows


def test_late_validation_keeps_the_approved_installed_program(tmp_path):
    from uuid import uuid4

    import httpx
    from sau_worker.auth import GatewayAuth
    from sau_worker.rollout import ReleaseAgent
    from sau_worker.state import write

    state, program = tmp_path / "state", tmp_path / "program"
    state.mkdir()
    program.mkdir()
    (tmp_path / ".versions/previous").mkdir(parents=True)
    batch = {
        "batchId": str(uuid4()),
        "releaseId": str(uuid4()),
        "revision": "c" * 40,
        "target": "macos-arm64",
        "step": "validating",
    }
    write(program / "release.json", {"revision": batch["revision"], "target": batch["target"]})
    (program / "release.revision").write_text(batch["revision"])
    (program / "paired-worker").write_text("healthy")
    write(state / "upgrade.json", batch)
    write(state / "release-check-result.json", {"batchId": batch["batchId"], "sessionId": str(uuid4()), "checkWorkflowId": "check-A"})
    reports = []
    approved = {key: batch[key] for key in ("releaseId", "revision", "target")}
    approved["version"] = "0.1.0"

    def gateway(request):
        assert request.method == "POST"
        if request.url.path == "/session/release/discover":
            return httpx.Response(200, json={"approved": approved, "assignment": None})
        assert request.url.path == "/session/release/progress"
        reports.append(json.loads(request.content))
        return httpx.Response(200, json={"active": False, "confirmed": False})

    with httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(gateway)) as client:
        agent = ReleaseAgent(tmp_path, client, GatewayAuth.from_env(CREDENTIALS))
        agent.discover()
        assert not agent.needs_drain()
        agent.discover()
    assert [(r["phase"], r["batchId"]) for r in reports] == [("ready", batch["batchId"])]
    assert (program / "paired-worker").read_text() == "healthy"
    assert not (tmp_path / ".versions").exists()
    assert not (state / "upgrade.json").exists()


def test_git_env_configures_credentials_and_worker_strips_them(monkeypatch):
    from sau_worker.auth import GatewayAuth
    from sau_worker.rollout import _git_env
    from sau_worker.worker import Settings, Worker

    env = _git_env({"SAU_GIT_SSH_KEY": "/tmp/id_ed25519", "SAU_GITHUB_TOKEN": "ghp_secret123"})
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "-i /tmp/id_ed25519" in env["GIT_SSH_COMMAND"]
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    expected_b64 = base64.b64encode(b"x-access-token:ghp_secret123").decode("ascii")
    assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {expected_b64}"

    monkeypatch.setenv("SAU_GITHUB_TOKEN", "ghp_secret123")
    monkeypatch.setenv("SAU_GIT_SSH_KEY", "/tmp/id_ed25519")
    monkeypatch.setenv("SAU_REPO_URL", "https://github.com/org/repo.git")
    worker = Worker(Settings(gateway="https://gw.test", auth=GatewayAuth.from_env(CREDENTIALS), cli=(sys.executable, "-m", "sau_cli"), capacity=1, providers={}), None)
    seen_env = {}

    class DummyCtx:
        def __init__(self, args, child_env):
            seen_env.update(child_env)

        def __enter__(self):
            class Proc:
                args = []
                returncode = 0

                def communicate(self, timeout=None):
                    return ("sau 0.1.0\n", "")

            return Proc()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(worker, "open_command", lambda args, child_env: DummyCtx(args, child_env))
    worker.command(["--version"])
    assert "SAU_GITHUB_TOKEN" not in seen_env
    assert "SAU_GIT_SSH_KEY" not in seen_env
    assert "SAU_REPO_URL" not in seen_env
