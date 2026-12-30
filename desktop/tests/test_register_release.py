"""Test desktop/register-desktop-release.sh tunnel ownership and CLI behavior."""
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from desktop.tests.registration_gateway import gateway_server

ROOT = Path(__file__).resolve().parents[2]
# Run the same public contract through the operator's Home entry point too.
SCRIPT = Path(os.environ.get("REGISTER_RELEASE_SCRIPT", ROOT / "desktop/register-desktop-release.sh"))
RELEASE_ID = "11111111-2222-4333-8444-555555555555"

pytestmark = pytest.mark.skipif(
    platform.system() == "Windows" or not all(shutil.which(tool) for tool in ("bash", "git", "jq", "curl")),
    reason="POSIX bash, git, jq and curl are required for register-desktop-release.sh",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _head_sha() -> str:
    return subprocess.check_output(["git", "-C", ROOT, "rev-parse", "HEAD"], text=True).strip()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _make_bin(tmp_path: Path, *, kubectl_body: str | None = None) -> Path:
    """Create a hermetic PATH without real kubectl unless a stub is provided."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "cat", "curl", "dirname", "env", "git", "grep", "jq", "mkdir", "rm", "sed", "sleep"):
        resolved = shutil.which(tool)
        assert resolved, f"required tool missing: {tool}"
        (bin_dir / tool).symlink_to(resolved)
    (bin_dir / "python3").symlink_to(sys.executable)
    if kubectl_body is not None:
        lsof = shutil.which("lsof")
        if not lsof:
            pytest.skip("Opening a tunnel requires lsof")
        (bin_dir / "lsof").symlink_to(lsof)
        stub = bin_dir / "kubectl"
        stub.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(kubectl_body), encoding="utf-8")
        stub.chmod(0o755)
    return bin_dir


def _start_gateway(*, namespace="dev", conflict=False):
    requests_log = []
    server = gateway_server(0, RELEASE_ID, lambda method, path: requests_log.append((method, path)),
                            namespace=namespace, conflict=conflict)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, requests_log


def _fake_kubectl_server(pid_file, log_file, *, ready_status=True, release_id=RELEASE_ID):
    """The tunnel subprocess must own the listening socket."""
    script = Path(__file__).with_name("registration_gateway.py")
    args = shlex.join([release_id, str(log_file), "1" if ready_status else "0"])
    return f"""
        echo "$$" > {shlex.quote(str(pid_file))}
        port_arg="${{@: -1}}"
        local_port="${{port_arg%%:*}}"
        exec python3 {shlex.quote(str(script))} "$local_port" {args} "$4"
    """


TARGET = ("--context", "fixture-dev", "--namespace", "dev")


def _run(bin_dir: Path, evidence: Path, *args: str, target=TARGET) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(evidence.parent),
        "PATH": str(bin_dir),
    }
    return subprocess.run(
        [str(bin_dir / "bash"), str(SCRIPT), "--sau", str(ROOT), "--ref", "HEAD", "--allow-unpushed", "--evidence", str(evidence), *target, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("target", [(), ("--context", "fixture-uat"), ("--namespace", "uat")])
def test_registration_never_infers_a_target(tmp_path, target):
    called = tmp_path / "kubectl-called"
    bin_dir = _make_bin(tmp_path, kubectl_body=f": > {shlex.quote(str(called))}\nexit 1\n")
    result = _run(bin_dir, tmp_path / "evidence", "--watch", target=target)
    assert result.returncode != 0 and not called.exists()
    assert "--context" in result.stderr and "--namespace" in result.stderr


@pytest.mark.parametrize("namespace", ["development", "uatt", "prod"])
def test_unknown_namespace_never_opens_a_tunnel(tmp_path, namespace):
    called = tmp_path / "kubectl-called"
    bin_dir = _make_bin(tmp_path, kubectl_body=f": > {shlex.quote(str(called))}\nexit 1\n")
    result = _run(bin_dir, tmp_path / "evidence", "--close-forward",
                  target=("--context", "local", "--namespace", namespace))
    assert result.returncode != 0 and not called.exists()
    assert "--namespace" in result.stderr


@pytest.mark.parametrize("namespace", ["dev", None])
def test_mismatched_or_unidentified_listener_receives_no_registration(tmp_path, namespace):
    gateway, requests = _start_gateway(namespace=namespace)
    try:
        result = _run(_make_bin(tmp_path), tmp_path / "evidence", "--port", str(gateway.server_port),
                      target=("--context", "fixture-uat", "--namespace", "uat"))
        assert result.returncode != 0
        assert not any(method == "POST" for method, _ in requests)
    finally:
        gateway.shutdown()
        gateway.server_close()


def test_registration_retains_both_environment_receipts_even_for_the_same_revision(tmp_path):
    evidence = tmp_path / "shared operator archive"
    sha = _head_sha()
    expected = []
    for namespace, release_id in (("dev", RELEASE_ID), ("uat", "22222222-2222-4333-8444-555555555555")):
        case = tmp_path / namespace
        case.mkdir()
        port, context = _free_port(), "fixture-" + namespace
        # This simulated cluster routes only to its own private listener.
        tunnel = _fake_kubectl_server(case / "pid", case / "requests", release_id=release_id)
        bin_dir = _make_bin(case, kubectl_body=f"""
            [[ $2 == {context} && $4 == {namespace} && ${{@: -1}} == {port}:8081 ]] || exit 1
            {tunnel}
        """)
        result = _run(bin_dir, evidence, "--port", str(port), "--close-forward",
                      target=("--context", context, "--namespace", namespace))
        assert result.returncode == 0, result.stderr
        assert release_id in result.stdout and sha in result.stdout
        expected.append({"context": context, "namespace": namespace, "releaseId": release_id,
                         "revision": sha})
    records = [json.loads(line) for line in (evidence / "registrations.jsonl").read_text().splitlines()]
    versions = {record.pop("version").strip() for record in records}
    assert len(versions) == 1 and "" not in versions
    assert records == expected


def test_rejected_registration_keeps_the_last_successful_receipt(tmp_path):
    evidence = tmp_path / "archive"
    bin_dir = _make_bin(tmp_path)
    for namespace in ("dev", "uat"):
        gateway, _ = _start_gateway(namespace=namespace, conflict=namespace == "uat")
        try:
            result = _run(bin_dir, evidence, "--reuse-forward", "--port", str(gateway.server_port),
                          target=("--context", "fixture-" + namespace, "--namespace", namespace))
            if namespace == "dev":
                assert result.returncode == 0, result.stderr
            else:
                assert result.returncode != 0 and "HTTP 409" in result.stderr
        finally:
            gateway.shutdown()
            gateway.server_close()
    only = json.loads((evidence / "registrations.jsonl").read_text())
    assert only["namespace"] == "dev"
    assert json.loads((evidence / "worker-release.json").read_text())["releaseId"] == only["releaseId"]


@pytest.mark.parametrize("flag", ["--sau", "--ref", "--context", "--namespace", "--port", "--evidence", "--timeout"])
def test_rejects_missing_values_before_opening_a_tunnel(tmp_path, flag):
    called = tmp_path / "kubectl-called"
    bin_dir = _make_bin(tmp_path, kubectl_body=f": > {shlex.quote(str(called))}\nexit 1\n")
    for suffix in ([], [""], ["--close-forward"]):
        res = _run(bin_dir, tmp_path / "evidence", "--watch", flag, *suffix)
        assert res.returncode != 0
        assert f"{flag} needs a value" in res.stderr
        assert not called.exists()


def test_registration_refuses_a_listener_owned_by_another_process(tmp_path):
    # The forwarding process is alive and the listener can answer health checks.
    # Only a check on the registration connection reveals the different owner.
    requests = tmp_path / "requests.log"
    server = _fake_kubectl_server(tmp_path / "kubectl.pid", requests)
    bin_dir = _make_bin(tmp_path, kubectl_body=f"""
        (
            {server}
        ) &
        listener=$!
        trap 'kill "$listener" && wait "$listener"' EXIT
        trap 'exit 1' TERM
        wait "$listener"
    """)
    res = _run(bin_dir, tmp_path / "evidence", "--port", str(_free_port()), "--close-forward",
               target=("--namespace", "uat", "--context", "fixture-uat"))
    assert res.returncode != 0
    assert "does not own the registration connection" in res.stderr
    assert "GET /health-check" in requests.read_text()
    assert "POST " not in requests.read_text()


def test_rejects_conflicting_flags_and_invalid_ports(tmp_path):
    bin_dir = _make_bin(tmp_path)
    evidence = tmp_path / "evidence"

    for flag in ("--watch", "--reuse-forward"):
        res = _run(bin_dir, evidence, "--close-forward", flag)
        assert res.returncode != 0
        assert "--close-forward" in res.stderr and flag in res.stderr

    for bad_port in ("0", "08", "70000", "abc"):
        res = _run(bin_dir, evidence, "--port", bad_port)
        assert res.returncode != 0
        assert "--port" in res.stderr and "65535" in res.stderr


def test_plain_run_without_tunnel_fails_without_kubectl_and_preserves_legacy_pid(tmp_path):
    bin_dir = _make_bin(tmp_path)  # no kubectl on PATH
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    legacy_pid = evidence / "gateway-forward.pid"
    legacy_pid.write_text("999999\n", encoding="utf-8")

    port = _free_port()
    res = _run(bin_dir, evidence, "--port", str(port), "--timeout", "0")
    assert res.returncode != 0
    assert f"{port}:8081" in res.stderr
    assert "--watch" in res.stderr and "--close-forward" in res.stderr
    assert legacy_pid.exists()


def test_plain_run_and_watch_reuse_forward_work_without_kubectl(tmp_path):
    server, reqs = _start_gateway()
    try:
        port = server.server_address[1]
        bin_dir = _make_bin(tmp_path)  # no kubectl on PATH
        evidence = tmp_path / "evidence"
        evidence.mkdir()
        legacy_pid = evidence / "gateway-forward.pid"
        legacy_pid.write_text("999999\n", encoding="utf-8")

        plain = _run(bin_dir, evidence, "--port", str(port))
        assert plain.returncode == 0, plain.stderr
        assert ("POST", "/internal/namespaces/dev/releases") in reqs
        assert all(path != f"/internal/namespaces/dev/releases/{RELEASE_ID}" for _, path in reqs)
        assert legacy_pid.exists()

        reqs.clear()
        reused = _run(bin_dir, evidence, "--port", str(port), "--watch", "--reuse-forward")
        assert reused.returncode == 0, reused.stderr
        assert ("POST", "/internal/namespaces/dev/releases") in reqs
        assert ("GET", f"/internal/namespaces/dev/releases/{RELEASE_ID}") in reqs
        assert legacy_pid.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_watch_and_close_forward_refuse_occupied_port_without_contacting_existing_gateway(tmp_path):
    server, reqs = _start_gateway()
    try:
        port = server.server_address[1]
        called = tmp_path / "kubectl-called"
        bin_dir = _make_bin(tmp_path, kubectl_body=f": > {shlex.quote(str(called))}\nexit 0\n")
        evidence = tmp_path / "evidence"

        for flag, hint in (("--watch", "--reuse-forward"), ("--close-forward", "--close-forward")):
            res = _run(bin_dir, evidence, "--port", str(port), flag)
            assert res.returncode != 0
            assert f"127.0.0.1:{port}" in res.stderr and hint in res.stderr
            assert not called.exists()
            assert reqs == []
    finally:
        server.shutdown()
        server.server_close()


def test_watch_fails_fast_when_kubectl_exits_early(tmp_path):
    bin_dir = _make_bin(
        tmp_path,
        kubectl_body='echo "Error from server (Forbidden): pods/portforward denied" >&2\nexit 1\n',
    )
    evidence = tmp_path / "evidence"
    port = _free_port()

    start = time.monotonic()
    res = _run(bin_dir, evidence, "--port", str(port), "--watch", "--timeout", "20")
    elapsed = time.monotonic() - start

    assert res.returncode != 0
    assert elapsed < 5
    assert "pods/portforward denied" in res.stderr
    assert "--watch" not in res.stderr


def test_watch_timeout_does_not_suggest_rerunning_with_watch_and_stops_tunnel(tmp_path):
    pid_file = tmp_path / "kubectl.pid"
    bin_dir = _make_bin(
        tmp_path,
        kubectl_body=f'echo "$$" > {shlex.quote(str(pid_file))}\nexec sleep 60\n',
    )
    evidence = tmp_path / "evidence"
    port = _free_port()

    res = _run(bin_dir, evidence, "--port", str(port), "--watch", "--timeout", "1")
    assert res.returncode != 0
    assert "1s" in res.stderr and str(port) in res.stderr
    assert "--watch" not in res.stderr
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert not _pid_alive(pid)


def test_watch_and_close_forward_open_use_and_close_tunnel(tmp_path):
    for mode, expect_status_get in (("--watch", True), ("--close-forward", False)):
        case_dir = tmp_path / mode.lstrip("-")
        case_dir.mkdir()
        pid_file = case_dir / "kubectl.pid"
        req_log = case_dir / "requests.log"
        bin_dir = _make_bin(case_dir, kubectl_body=_fake_kubectl_server(pid_file, req_log))
        evidence = case_dir / "evidence"
        evidence.mkdir()
        legacy_pid = evidence / "gateway-forward.pid"
        legacy_pid.write_text("999999\n", encoding="utf-8")

        port = _free_port()
        res = _run(bin_dir, evidence, "--port", str(port), mode, "--timeout", "10")
        assert res.returncode == 0, f"{mode} failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        assert (evidence / "release.env").exists()
        assert not legacy_pid.exists()

        pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert not _pid_alive(pid)

        logged = req_log.read_text(encoding="utf-8").splitlines()
        assert "POST /internal/namespaces/dev/releases" in logged
        has_status = f"GET /internal/namespaces/dev/releases/{RELEASE_ID}" in logged
        assert has_status is expect_status_get


def test_watch_closes_owned_tunnel_on_sigint(tmp_path):
    pid_file = tmp_path / "kubectl.pid"
    req_log = tmp_path / "requests.log"
    bin_dir = _make_bin(
        tmp_path,
        kubectl_body=_fake_kubectl_server(pid_file, req_log, ready_status=False),
    )
    evidence = tmp_path / "evidence"
    port = _free_port()
    env = {"HOME": str(tmp_path), "PATH": str(bin_dir)}

    proc = subprocess.Popen(
        [
            str(bin_dir / "bash"),
            str(SCRIPT),
            "--sau",
            str(ROOT),
            "--ref",
            "HEAD",
            "--allow-unpushed",
            *TARGET,
            "--evidence",
            str(evidence),
            "--port",
            str(port),
            "--watch",
            "--timeout",
            "10",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if req_log.exists() and f"GET /internal/namespaces/dev/releases/{RELEASE_ID}" in req_log.read_text(encoding="utf-8"):
                break
            assert proc.poll() is None, proc.stderr.read()
            time.sleep(0.05)
        else:
            pytest.fail("watch never polled release status")

        os.killpg(proc.pid, signal.SIGINT)
        proc.communicate(timeout=5)
        assert proc.returncode != 0
        tunnel_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert not _pid_alive(tunnel_pid)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=5)
