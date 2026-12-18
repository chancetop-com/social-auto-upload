import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
import pytest

from desktop.tests.signing_fixture import CREDENTIALS, assert_signed


def session_reply(request):
    if request.url.path == "/session":
        return httpx.Response(201, json={"token": CREDENTIALS["SAU_SESSION_TOKEN"]})
    return None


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
        if (reply := session_reply(request)) is not None:
            return reply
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
            if self.path == "/session":
                body = json.dumps({"token": str(uuid4())}).encode()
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
    assert [path for path, _ in requests] == ["/session", "/session/release/discover"]
    assert requests[0][1]["device_id"] == requests[1][1]["machineId"]
    assert (root / "state/machine-id").read_text().strip() == requests[0][1]["device_id"]
    assert (root / "state/session-token").is_file()
    assert "release revision or target" in run.stderr.lower()
    assert not (root / "program").exists()

    # Retrying after an interrupted bootstrap reuses the persisted machine-id and session-token.
    persisted_token = (root / "state/session-token").read_text().strip()
    requests.clear()
    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
        thread = Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        retry_env = {**env, "SAU_GATEWAY_URL": f"http://127.0.0.1:{peer.server_port}"}
        try:
            retry = subprocess.run(args, env=retry_env, text=True, capture_output=True, timeout=20, check=False)
        finally:
            peer.shutdown()
    assert retry.returncode, retry.stdout
    assert [path for path, _ in requests] == ["/session", "/session/release/discover"]
    assert requests[0][1]["token"] == persisted_token
    assert requests[1][1]["machineId"] == (root / "state/machine-id").read_text().strip()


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
        if (reply := session_reply(request)) is not None:
            return reply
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


def test_resolve_repo_url_prefers_explicit_then_pat_https_then_ssh():
    from sau_worker.rollout import DEFAULT_HTTPS_REPO_URL, DEFAULT_REPO_URL, resolve_repo_url

    assert resolve_repo_url({}) == DEFAULT_REPO_URL
    assert resolve_repo_url({"SAU_GITHUB_TOKEN": "ghp_pat"}) == DEFAULT_HTTPS_REPO_URL
    assert resolve_repo_url({"SAU_GIT_SSH_KEY": "/tmp/id", "SAU_GITHUB_TOKEN": "ghp_pat"}) == DEFAULT_REPO_URL
    assert (
        resolve_repo_url(
            {
                "SAU_REPO_URL": "https://mirror.example/sau.git",
                "SAU_GITHUB_TOKEN": "ghp_pat",
            }
        )
        == "https://mirror.example/sau.git"
    )


def fake_managed_venv(cmd, env):
    assert "--managed-python" in cmd
    python = Path(env["UV_PYTHON_INSTALL_DIR"]) / "bin/python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    executable = Path(cmd[-1]) / "bin/python"
    executable.parent.mkdir(parents=True, exist_ok=True)
    if not executable.exists():
        executable.symlink_to(python)
    return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS release host")
def test_switch_rebuilds_only_an_off_root_runtime_before_claim(tmp_path, monkeypatch):
    from sau_worker import rollout

    root = tmp_path / "worker"
    (root / ".versions").mkdir(parents=True)
    old_python = tmp_path / "other disk/python"
    old_python.parent.mkdir()
    old_python.touch()
    runtime = root / ".versions/staging/image/runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin/python").symlink_to(old_python)
    storage = root / "custom python"
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(storage))
    assignment = {"revision": "a" * 40, "target": "macos-arm64"}
    events = []

    def build(actual_root, revision, target, image):
        assert (actual_root, revision, target) == (root, assignment["revision"], assignment["target"])
        fake_managed_venv(["uv", "venv", "--managed-python", image / "runtime"],
                          {"UV_PYTHON_INSTALL_DIR": str(storage)})
        events.append("build")

    def check(image, assigned):
        assert assigned == assignment and rollout.target_python(image).resolve().is_relative_to(storage)
        assert (runtime / "bin/python").resolve() == old_python
        events.append("probe")

    (root / "state").mkdir()
    rollout.write(root / "state/upgrade.json", assignment)
    rollout.write(runtime.parent / "release.json", assignment)
    rollout.prepare_legacy_runtime_link(runtime.parent)
    runtime.parent.rename(root / "program")
    runtime = root / "program/runtime"
    assert runtime.readlink() == Path("runtime-bootstrap")
    monkeypatch.setattr(rollout, "build_runtime", build)
    monkeypatch.setattr(rollout, "probe", check)
    with monkeypatch.context() as unavailable:
        def offline(*_):
            raise rollout.StageError("temporarily offline")
        unavailable.setattr(rollout, "build_runtime", offline)
        with pytest.raises(rollout.StageError, match="temporarily offline"):
            rollout.complete_legacy_runtime(root, lambda: True)
        assert runtime.readlink() == Path("runtime-bootstrap")
        assert not (root / ".versions/rollback").exists()
    with monkeypatch.context() as invalid:
        def broken(*_):
            raise rollout.ReleaseDefect("invalid paired package")
        invalid.setattr(rollout, "build_runtime", broken)
        assert rollout.complete_legacy_runtime(root, lambda: True)
        assert runtime.readlink() == Path("runtime-bootstrap")
        (root / ".versions/rollback").unlink()
    assert not rollout.complete_legacy_runtime(root, lambda: False)
    assert rollout.complete_legacy_runtime(root, lambda: True)
    assert not rollout.complete_legacy_runtime(root, lambda: True)
    assert (runtime / "bin/python").resolve().is_relative_to(storage)
    assert events == ["build", "probe"]


def test_build_runtime_classifies_transient_build_dep_errors_and_caps_defect_reason(tmp_path, monkeypatch):
    from uuid import uuid4

    import httpx
    from sau_worker import __version__
    from sau_worker.auth import GatewayAuth
    from sau_worker.rollout import ReleaseAgent, ReleaseDefect, StageError, build_runtime

    root = tmp_path / "desktop-root"
    (root / "state").mkdir(parents=True)
    image = root / ".versions/staging/image"
    image.mkdir(parents=True)
    source = image.parent / "source"

    def fake_fetch(_root, _rev, dest, *, env=None):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "desktop").mkdir()
        (dest / "cli-service").mkdir()
        (dest / "desktop/requirements.lock").write_text("httpx==0.28.1\n")
        (dest / "pyproject.toml").write_text("[project]\nname='social-auto-upload'\n")
        (dest / "cli-service/pyproject.toml").write_text("[project]\nname='social-media-worker'\n")

    monkeypatch.setattr("sau_worker.rollout.fetch_source", fake_fetch)
    monkeypatch.setattr("sau_worker.rollout._uv_bin", lambda env=None: "/usr/bin/uv")

    def run_for(mode):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "venv":
                return fake_managed_venv(cmd, kwargs["env"])
            if "--require-hashes" in cmd:
                if mode == "deps_network":
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        "",
                        "error: Failed to fetch: https://pypi.org/simple/httpx/ while reading desktop/requirements.lock",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if mode == "app_offline_700":
                detail = (
                    "× Failed to download and build `file://" + str(source) + "`\n"
                    "├─▶ Failed to resolve requirements from `build-system.requires`\n"
                    "╰─▶ Failed to fetch: `https://pypi.org/simple/setuptools/` "
                    + ("extra-network-context " * 30)
                )
                assert len(detail) > 690
                return subprocess.CompletedProcess(cmd, 1, "", detail)
            if mode == "app_defect_750":
                detail = (
                    "error: Failed to parse `" + str(source / "pyproject.toml") + "`\n"
                    "╰─▶ invalid TOML syntax in project table: "
                    + ("bad-field-detail " * 45)
                )
                assert len(detail) > 700
                return subprocess.CompletedProcess(cmd, 1, "", detail)
            return subprocess.CompletedProcess(cmd, 0, __version__, "")

        return fake_run

    monkeypatch.setattr("sau_worker.rollout.subprocess.run", run_for("deps_network"))
    with pytest.raises(StageError):
        build_runtime(root, "a" * 40, "macos-arm64", image, env={})

    monkeypatch.setattr("sau_worker.rollout.subprocess.run", run_for("app_offline_700"))
    with pytest.raises(StageError):
        build_runtime(root, "a" * 40, "macos-arm64", image, env={})

    monkeypatch.setattr("sau_worker.rollout.subprocess.run", run_for("app_defect_750"))
    with pytest.raises(ReleaseDefect) as defect_exc:
        build_runtime(root, "a" * 40, "macos-arm64", image, env={})
    reason = str(defect_exc.value)
    assert 1 <= len(reason) <= 512
    assert reason.endswith("...")
    log_text = (root / "state/release-defect.log").read_text(encoding="utf-8")
    assert ("bad-field-detail " * 45).strip() in log_text

    # Oversized persisted defect strings are also capped before Gateway validation.
    (root / "program").mkdir()
    (root / "program/release.json").write_text(json.dumps({"revision": "a" * 40, "target": "macos-arm64"}))
    (root / "program/release.revision").write_text("a" * 40)
    batch = {
        "releaseId": str(uuid4()),
        "batchId": str(uuid4()),
        "revision": "b" * 40,
        "target": "macos-arm64",
        "step": "staging",
        "defect": "x" * 700,
    }
    (root / "state/upgrade.json").write_text(json.dumps(batch))
    posted = []

    def gateway(request):
        body = json.loads(request.content)
        if (reply := session_reply(request)) is not None:
            return reply
        if request.url.path == "/session/release/progress":
            posted.append(body)
            try:
                from sau_gateway.releases import Progress
            except ImportError:
                pass
            else:
                Progress.model_validate(body)
        return httpx.Response(200, json={"approved": None, "assignment": None, "active": False, "confirmed": False})

    with httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(gateway)) as client:
        agent = ReleaseAgent(root, client, GatewayAuth.from_env(CREDENTIALS))
        agent.discover()
    assert len(posted) == 1
    assert posted[0]["phase"] == "defect"
    assert len(posted[0]["reason"]) <= 512


def test_uv_hash_mismatch_is_a_release_defect_not_a_transient_retry(tmp_path, monkeypatch):
    from sau_worker.rollout import ReleaseDefect, build_runtime

    root = tmp_path / "desktop-root"
    (root / "state").mkdir(parents=True)
    image = root / ".versions/staging/image"
    image.mkdir(parents=True)

    def fake_fetch(_root, _rev, dest, *, env=None):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "desktop").mkdir()
        (dest / "cli-service").mkdir()
        (dest / "desktop/requirements.lock").write_text("idna==3.11\n")
        (dest / "pyproject.toml").write_text("[project]\nname='social-auto-upload'\n")
        (dest / "cli-service/pyproject.toml").write_text("[project]\nname='social-media-worker'\n")

    def fake_run(cmd, **kwargs):
        if cmd[1] == "venv":
            return fake_managed_venv(cmd, kwargs["env"])
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "  × Failed to download `idna==3.11`\n"
            "  ╰─▶ Hash mismatch for `idna==3.11`\n",
        )

    monkeypatch.setattr("sau_worker.rollout.fetch_source", fake_fetch)
    monkeypatch.setattr("sau_worker.rollout._uv_bin", lambda env=None: "/usr/bin/uv")
    monkeypatch.setattr("sau_worker.rollout.subprocess.run", fake_run)

    with pytest.raises(ReleaseDefect) as exc:
        build_runtime(root, "a" * 40, "macos-arm64", image, env={})
    assert "Hash mismatch" in str(exc.value)
    assert "Hash mismatch" in (root / "state/release-defect.log").read_text(encoding="utf-8")


def test_uv_offline_cache_miss_is_transient_but_an_online_solver_failure_is_a_defect(tmp_path, monkeypatch):
    from sau_worker.rollout import ReleaseDefect, StageError, build_runtime

    offline_stderr = (
        "  × No solution found when resolving dependencies for split (python_full_version >= '3.11')\n"
        "  ╰─▶ Because there is no version of idna==3.11 and your project depends on idna==3.11,\n"
        "      we can conclude that your project's requirements are unsatisfiable.\n"
        "      The network was disabled; idna==3.11 was not found in the cache.\n"
    )
    solver_only_stderr = (
        "  × No solution found when resolving dependencies for split (python_full_version >= '3.11')\n"
        "  ╰─▶ Because there is no version of idna==3.11 and your project depends on idna==3.11,\n"
        "      we can conclude that your project's requirements are unsatisfiable.\n"
    )

    def build(root, stderr):
        (root / "state").mkdir(parents=True)
        image = root / ".versions/staging/image"
        image.mkdir(parents=True)

        def fake_fetch(_root, _rev, dest, *, env=None):
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "desktop").mkdir()
            (dest / "cli-service").mkdir()
            (dest / "desktop/requirements.lock").write_text("idna==3.11\n")
            (dest / "pyproject.toml").write_text("[project]\nname='social-auto-upload'\n")
            (dest / "cli-service/pyproject.toml").write_text("[project]\nname='social-media-worker'\n")

        def fake_run(cmd, **kwargs):
            if cmd[1] == "venv":
                return fake_managed_venv(cmd, kwargs["env"])
            return subprocess.CompletedProcess(cmd, 1, "", stderr)

        monkeypatch.setattr("sau_worker.rollout.fetch_source", fake_fetch)
        monkeypatch.setattr("sau_worker.rollout._uv_bin", lambda env=None: "/usr/bin/uv")
        monkeypatch.setattr("sau_worker.rollout.subprocess.run", fake_run)
        build_runtime(root, "a" * 40, "macos-arm64", image, env={})

    (tmp_path / "offline").mkdir()
    with pytest.raises(StageError):
        build(tmp_path / "offline", offline_stderr)

    (tmp_path / "solver").mkdir()
    with pytest.raises(ReleaseDefect) as exc:
        build(tmp_path / "solver", solver_only_stderr)
    assert "Locked dependency install failed" in str(exc.value)
    assert "unsatisfiable" in (tmp_path / "solver/state/release-defect.log").read_text(encoding="utf-8")


def test_install_migration_drains_and_replaces_existing_release_preserving_state(tmp_path, monkeypatch):
    from sau_worker import __version__
    from sau_worker.desktop import install

    root = tmp_path / "Worker Root"
    program = root / "program"
    state = root / "state"
    (program / "runtime/bin").mkdir(parents=True)
    (state / "cli").mkdir(parents=True)
    old_rev = "1" * 40
    new_rev = "2" * 40
    target = "windows-x86_64" if os.name == "nt" else ("macos-arm64" if os.uname().machine == "arm64" else "macos-x86_64")
    (program / "release.revision").write_text(old_rev)
    (program / "release.json").write_text(json.dumps({"schema": 1, "revision": old_rev, "target": target, "version": __version__}))
    interp_name = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    (program / "runtime" / interp_name).parent.mkdir(parents=True, exist_ok=True)
    (program / "runtime" / interp_name).write_text("old-python")
    (state / "machine-id").write_text("11111111-1111-4111-8111-111111111111")
    (state / "session-token").write_text("22222222-2222-4222-8222-222222222222")
    (state / "cli/profile.txt").write_text("keep-me")
    (state / "upgrade.json").write_text(json.dumps({"step": "draining"}))
    (root / ".versions").mkdir()

    staged_image = tmp_path / "stage/image"
    staged_py = staged_image / "runtime" / interp_name
    staged_py.parent.mkdir(parents=True)
    staged_py.write_text("new-python")
    (staged_image / "release.json").write_text(
        json.dumps({"schema": 1, "revision": new_rev, "target": target, "version": __version__})
    )

    monkeypatch.setattr("sau_worker.desktop.sys.prefix", str(staged_image / "runtime"))
    monkeypatch.setattr("sau_worker.desktop.version", lambda pkg: __version__)
    (state / ".env").write_text("BITBROWSER_API_KEY=kept-bit-key\n", encoding="utf-8")
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(key, value)

    # Without SAU_BOOTSTRAP_MIGRATE=1, replacing another revision is rejected.
    monkeypatch.delenv("SAU_BOOTSTRAP_MIGRATE", raising=False)
    with pytest.raises(ValueError, match="Another release occupies this root"):
        install(root, new_rev, target)

    events = []
    monkeypatch.setenv("SAU_BOOTSTRAP_MIGRATE", "1")
    monkeypatch.setattr("sau_worker.desktop.drain", lambda r, force=False: events.append(("drain", r)))
    monkeypatch.setattr("sau_worker.desktop.subprocess.call", lambda cmd, cwd=None: events.append(("start", cmd)) or 0)

    assert install(root, new_rev, target) == 0
    assert events[0] == ("drain", root.resolve())
    assert events[1][0] == "start"
    assert events[1][1][1:] == ["-IB", "-m", "sau_worker.desktop", "start"]
    assert (program / "release.revision").read_text() == new_rev
    assert (program / "runtime" / interp_name).read_text() == "new-python"
    assert (state / "machine-id").read_text().strip() == "11111111-1111-4111-8111-111111111111"
    assert (state / "session-token").read_text().strip() == "22222222-2222-4222-8222-222222222222"
    assert (state / "cli/profile.txt").read_text() == "keep-me"
    assert (state / ".env").read_text() == "BITBROWSER_API_KEY=kept-bit-key\n"
    assert not (root / ".versions").exists()
    assert not (state / "upgrade.json").exists()


@pytest.mark.parametrize("backup_path", [".install-backup", ".install-deadbeef/previous-program"])
def test_install_recovers_program_moved_aside_by_an_interrupted_switch(tmp_path, monkeypatch, backup_path):
    from sau_worker import __version__
    from sau_worker.desktop import install

    root = tmp_path / "Interrupted Root"
    state = root / "state"
    state.mkdir(parents=True)
    old_rev = "1" * 40
    new_rev = "2" * 40
    target = "windows-x86_64" if os.name == "nt" else ("macos-arm64" if os.uname().machine == "arm64" else "macos-x86_64")
    interp_name = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    backup = root / backup_path
    (backup / "runtime" / interp_name).parent.mkdir(parents=True)
    (backup / "runtime" / interp_name).write_text("old-python")
    (backup / "release.json").write_text(json.dumps({"schema": 1, "revision": old_rev, "target": target, "version": __version__}))
    (backup / "release.revision").write_text(old_rev)
    (root / "cli-service").write_text("#!/bin/sh\nexit 0\n")
    (root / "release-host.sh").write_text("#!/bin/sh\nexit 0\n")
    (state / "machine-id").write_text("11111111-1111-4111-8111-111111111111")
    (state / "session-token").write_text("22222222-2222-4222-8222-222222222222")

    staged_image = tmp_path / "stage/image"
    staged_py = staged_image / "runtime" / interp_name
    staged_py.parent.mkdir(parents=True)
    staged_py.write_text("new-python")
    (staged_image / "release.json").write_text(
        json.dumps({"schema": 1, "revision": new_rev, "target": target, "version": __version__})
    )

    monkeypatch.setattr("sau_worker.desktop.sys.prefix", str(staged_image / "runtime"))
    monkeypatch.setattr("sau_worker.desktop.version", lambda pkg: __version__)
    monkeypatch.setattr("sau_worker.desktop.drain", lambda r, force=False: None)
    monkeypatch.setattr("sau_worker.desktop.subprocess.call", lambda cmd, cwd=None: 0)
    monkeypatch.setenv("SAU_BOOTSTRAP_MIGRATE", "1")
    (state / ".env").write_text("BITBROWSER_API_KEY=kept-bit-key\n", encoding="utf-8")
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(key, value)

    assert install(root, new_rev, target) == 0
    assert (root / "program/release.revision").read_text() == new_rev
    assert (root / "program/runtime" / interp_name).read_text() == "new-python"
    assert not (root / ".install-backup").exists()
    assert not list(root.glob(".install-*/previous-program"))


def test_install_writes_host_and_launcher_before_an_undelayed_backup_cleanup(tmp_path, monkeypatch, capsys):
    import shutil
    from pathlib import Path

    from sau_worker import __version__
    from sau_worker.desktop import install

    root = tmp_path / "Cleanup Root"
    program = root / "program"
    state = root / "state"
    old_rev = "1" * 40
    new_rev = "2" * 40
    target = "windows-x86_64" if os.name == "nt" else ("macos-arm64" if os.uname().machine == "arm64" else "macos-x86_64")
    interp_name = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    (program / "runtime" / interp_name).parent.mkdir(parents=True)
    (program / "runtime" / interp_name).write_text("old-python")
    (program / "release.json").write_text(json.dumps({"schema": 1, "revision": old_rev, "target": target, "version": __version__}))
    (program / "release.revision").write_text(old_rev)
    state.mkdir()
    (state / "machine-id").write_text("11111111-1111-4111-8111-111111111111")
    (state / "session-token").write_text("22222222-2222-4222-8222-222222222222")

    staged_image = tmp_path / "stage/image"
    staged_py = staged_image / "runtime" / interp_name
    staged_py.parent.mkdir(parents=True)
    staged_py.write_text("new-python")
    (staged_image / "release.json").write_text(
        json.dumps({"schema": 1, "revision": new_rev, "target": target, "version": __version__})
    )

    real_rmtree = shutil.rmtree

    def rmtree_with_held_backup(path, *args, **kwargs):
        if Path(path).name == ".install-backup":
            raise PermissionError("held by antivirus")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("sau_worker.desktop.sys.prefix", str(staged_image / "runtime"))
    monkeypatch.setattr("sau_worker.desktop.version", lambda pkg: __version__)
    monkeypatch.setattr("sau_worker.desktop.shutil.rmtree", rmtree_with_held_backup)
    monkeypatch.setattr("sau_worker.desktop.drain", lambda r, force=False: None)
    monkeypatch.setattr("sau_worker.desktop.subprocess.call", lambda cmd, cwd=None: 0)
    monkeypatch.setenv("SAU_BOOTSTRAP_MIGRATE", "1")
    (state / ".env").write_text("BITBROWSER_API_KEY=kept-bit-key\n", encoding="utf-8")
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(key, value)

    assert install(root, new_rev, target) == 0
    assert (program / "release.revision").read_text() == new_rev
    assert (program / "runtime" / interp_name).read_text() == "new-python"
    assert (root / "cli-service").is_file()
    assert "program" in (root / "cli-service").read_text()
    assert (root / ".install-backup/runtime" / interp_name).read_text() == "old-python"
    assert "could not be removed yet" in capsys.readouterr().err


def test_install_converts_a_31c0f1b_zip_layout_and_requires_migrate(tmp_path, monkeypatch):
    from sau_worker import __version__
    from sau_worker.desktop import install

    root = tmp_path / "Legacy ZIP Root"
    program = root / "program"
    state = root / "state"
    (program / "runtime").mkdir(parents=True)
    state.mkdir()
    old_rev = "1" * 40
    new_rev = "2" * 40
    target = "windows-x86_64" if os.name == "nt" else ("macos-arm64" if os.uname().machine == "arm64" else "macos-x86_64")
    legacy_python = program / "runtime" / ("python.exe" if os.name == "nt" else "bin/python3.11")
    legacy_python.parent.mkdir(parents=True, exist_ok=True)
    legacy_python.write_text("legacy-python")
    (program / "package.sha256").write_text("a" * 64)
    (program / "release.json").write_text(json.dumps({"schema": 1, "revision": old_rev, "target": target, "version": __version__}))
    (state / "machine-id").write_text("11111111-1111-4111-8111-111111111111")
    (state / "session-token").write_text("22222222-2222-4222-8222-222222222222")

    staged_image = tmp_path / "stage/image"
    interp_name = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    staged_py = staged_image / "runtime" / interp_name
    staged_py.parent.mkdir(parents=True)
    staged_py.write_text("new-python")
    (staged_image / "release.json").write_text(
        json.dumps({"schema": 1, "revision": new_rev, "target": target, "version": __version__})
    )

    monkeypatch.setattr("sau_worker.desktop.sys.prefix", str(staged_image / "runtime"))
    monkeypatch.setattr("sau_worker.desktop.version", lambda pkg: __version__)
    monkeypatch.setattr("sau_worker.desktop.drain", lambda r, force=False: None)
    monkeypatch.setattr("sau_worker.desktop.subprocess.call", lambda cmd, cwd=None: 0)
    (state / ".env").write_text("BITBROWSER_API_KEY=kept-bit-key\n", encoding="utf-8")
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(key, value)

    monkeypatch.delenv("SAU_BOOTSTRAP_MIGRATE", raising=False)
    with pytest.raises(ValueError, match="Another release occupies this root"):
        install(root, new_rev, target)

    monkeypatch.setenv("SAU_BOOTSTRAP_MIGRATE", "1")
    assert install(root, new_rev, target) == 0
    assert (program / "release.revision").read_text() == new_rev
    assert not (program / "package.sha256").exists()
    assert (program / "runtime" / interp_name).read_text() == "new-python"


@pytest.mark.skipif(os.name == "nt", reason="POSIX login host")
def test_expired_validation_restores_prior_program_without_reporting_a_defect(tmp_path):
    from uuid import uuid4
    from sau_worker.auth import GatewayAuth
    from sau_worker.host import write_host
    from sau_worker.rollout import ReleaseAgent
    from sau_worker.state import write

    state = tmp_path / "state"
    state.mkdir()
    batch = {"releaseId": str(uuid4()), "batchId": str(uuid4()), "revision": "b" * 40,
             "target": "macos-arm64", "step": "validating"}
    write(state / "upgrade.json", batch)
    previous, program = tmp_path / ".versions/previous", tmp_path / "program"
    for folder, revision in [(previous, "a" * 40), (program, batch["revision"])]:
        folder.mkdir(parents=True)
        (folder / "release.revision").write_text(revision)
        write(folder / "release.json", {"revision": revision, "target": batch["target"]})
    (tmp_path / ".versions/switch").write_text(batch["revision"])
    posted = []

    def send(request):
        assert_signed(request.headers, request.method, request.url.host, request.url.path, request.content)
        if (reply := session_reply(request)) is not None:
            return reply
        if request.url.path.endswith("/progress"):
            posted.append(json.loads(request.content))
            return httpx.Response(200, json={"active": False, "confirmed": False})
        return httpx.Response(200, json={"assignment": None, "approved": None})

    with httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(send)) as client:
        agent = ReleaseAgent(tmp_path, client, GatewayAuth.from_env(CREDENTIALS))
        agent.discover()
        assert agent.needs_drain()
        assert agent.after_drain()
        subprocess.run([write_host(tmp_path, windows=False), "recover"], check=True)
        agent.discover()
    assert (program / "release.revision").read_text() == "a" * 40
    assert not (state / "upgrade.json").exists()
    assert not posted


@pytest.mark.parametrize("wrong", ["machineId", "version"])
def test_validation_never_accepts_a_foreign_or_mispaired_activation(tmp_path, wrong):
    from uuid import uuid4
    from sau_worker.auth import GatewayAuth
    from sau_worker.rollout import ReleaseAgent
    from sau_worker.state import write

    state, program = tmp_path / "state", tmp_path / "program"
    state.mkdir()
    program.mkdir()
    machine = str(uuid4())
    (state / "machine-id").write_text(machine)
    batch = {"releaseId": str(uuid4()), "batchId": str(uuid4()), "target": "macos-arm64",
             "revision": "c" * 40}
    write(program / "release.json", {"target": batch["target"], "revision": batch["revision"], "version": "0.1.0"})
    (program / "release.revision").write_text(batch["revision"])
    write(state / "upgrade.json", {**batch, "step": "validating"})
    assignment = {**batch, "machineId": machine, "version": "0.1.0"}
    assignment[wrong] = str(uuid4()) if wrong == "machineId" else "0.2.0"
    phases = []

    def gateway(request):
        if (reply := session_reply(request)) is not None:
            return reply
        if request.url.path.endswith("/discover"):
            return httpx.Response(200, json={"assignment": assignment, "approved": None})
        phases.append(json.loads(request.content)["phase"])
        return httpx.Response(200, json={"active": True, "confirmed": False})

    with httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(gateway)) as client:
        agent = ReleaseAgent(tmp_path, client, GatewayAuth.from_env(CREDENTIALS))
        with pytest.raises(ValueError):
            agent.discover()
    assert phases == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX login host")
@pytest.mark.parametrize("interrupted", ["before-switch", "after-switch", "after-validating"])
@pytest.mark.parametrize("approved_elsewhere", [False, True])
def test_stale_switch_interruption_restarts_only_the_prior_program(tmp_path, interrupted, approved_elsewhere):
    from uuid import uuid4

    from sau_worker.auth import GatewayAuth
    from sau_worker.host import write_host
    from sau_worker.rollout import ReleaseAgent
    from sau_worker.state import write

    state, program, versions = tmp_path / "state", tmp_path / "program", tmp_path / ".versions"
    state.mkdir()
    pin = {"releaseId": str(uuid4()), "batchId": str(uuid4()), "revision": "b" * 40,
           "target": "macos-arm64"}
    for folder, revision in [(program, "a" * 40), (versions / "next", pin["revision"])]:
        folder.mkdir(parents=True)
        (folder / "release.revision").write_text(revision)
        write(folder / "release.json", {"revision": revision, "target": pin["target"]})
    step = "validating" if interrupted == "after-validating" else "staging"
    write(state / "upgrade.json", dict(pin, step=step))
    if interrupted != "before-switch":
        (versions / "switch").write_text(pin["revision"])
    if interrupted == "after-switch":
        # A staging process never acquired permission for a validation Worker.
        write(state / "release-check-result.json", dict(batchId=pin["batchId"], sessionId=str(uuid4()),
                                                        checkWorkflowId="old-process"))
    host = write_host(tmp_path, windows=False)
    subprocess.run([host, "recover"], check=True)
    posted = []

    def send(request):
        assert_signed(request.headers, request.method, request.url.host, request.url.path, request.content)
        if (reply := session_reply(request)) is not None:
            return reply
        if request.url.path.endswith("/progress"):
            posted.append(json.loads(request.content)["phase"])
            return httpx.Response(200, json={"active": False, "confirmed": False})
        approved = {k: pin[k] for k in ("releaseId", "revision", "target")} if approved_elsewhere else None
        return httpx.Response(200, json={"assignment": None, "approved": approved})

    with httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(send)) as client:
        def restart():
            agent = ReleaseAgent(tmp_path, client, GatewayAuth.from_env(CREDENTIALS))
            agent.discover()
            return agent

        recovered = restart()
        if recovered.needs_drain():
            # Restart a second time before the previous runtime is restored.
            assert restart().after_drain()
            subprocess.run([host, "recover"], check=True)
            restart()
    assert (program / "release.revision").read_text() == "a" * 40
    assert not (state / "upgrade.json").exists() and not posted


def monitor_with_gateway(tmp_path, receive):
    from sau_worker.auth import GatewayAuth
    from sau_worker.rollout import ReleaseAgent, ReleaseMonitor
    from sau_worker.state import write

    (tmp_path / "state").mkdir()
    program = tmp_path / "program"
    program.mkdir()
    (program / "release.revision").write_text("a" * 40)
    write(program / "release.json", {"revision": "a" * 40, "target": "macos-arm64"})

    def send(request):
        assert_signed(request.headers, request.method, request.url.host, request.url.path, request.content)
        return receive(request)

    client = httpx.Client(base_url="https://fixture.test", transport=httpx.MockTransport(send))
    return ReleaseMonitor(ReleaseAgent(tmp_path, client, GatewayAuth.from_env(CREDENTIALS)))


@pytest.mark.parametrize("code", [429, 503])
def test_discovery_respects_retry_after_even_when_a_hint_arrives(tmp_path, code):
    from threading import Event, Thread
    from uuid import uuid4
    from sau_worker.state import write

    times, failed, resumed = [], Event(), Event()

    def gateway(request):
        if (reply := session_reply(request)) is not None:
            return reply
        times.append(time.monotonic())
        if len(times) == 1:
            failed.set()
            return httpx.Response(code, headers={"Retry-After": "1"})
        resumed.set()
        return httpx.Response(200, json={"assignment": None, "approved": None})

    monitor = monitor_with_gateway(tmp_path, gateway)
    thread = Thread(target=monitor.watch)
    thread.start()
    try:
        assert failed.wait(2)
        write(tmp_path / "state/upgrade-hint.json", {"batchId": str(uuid4()), "sessionId": str(uuid4())})
        monitor.observe(None)
        assert resumed.wait(4)
        assert times[1] - times[0] >= 1
    finally:
        monitor.stop()
        thread.join(2)
    assert not thread.is_alive()


@pytest.mark.parametrize("persistent", [False, True])
def test_supervisor_reauthenticates_only_once_on_discovery_401(tmp_path, persistent):
    from threading import Event, Thread
    from uuid import uuid4
    from sau_worker.state import write

    tokens, requests = [], []
    retried, unexpected = Event(), Event()

    def gateway(request):
        if request.url.path == "/session":
            tokens.append(str(uuid4()))
            return httpx.Response(201, json={"token": tokens[-1]})
        requests.append(request.headers.get("x-session-token"))
        if len(requests) == 1:
            return httpx.Response(401)
        retried.set()
        if len(requests) > 2:
            unexpected.set()
        if persistent:
            return httpx.Response(401)
        return httpx.Response(200, json={"assignment": None, "approved": None})

    monitor = monitor_with_gateway(tmp_path, gateway)
    thread = Thread(target=monitor.watch)
    thread.start()
    try:
        assert retried.wait(2)
        if persistent:
            write(tmp_path / "state/upgrade-hint.json", {"batchId": str(uuid4()), "sessionId": str(uuid4())})
            monitor.observe(None)
            assert not unexpected.wait(.2)
        assert len(tokens) == 2 and requests == tokens
    finally:
        monitor.stop()
        thread.join(2)
    assert not thread.is_alive()
