"""Installed Gateway, installed worker and CLI, PostgreSQL, offline Local API and platform page."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import venv

import httpx
import pytest

from gateway_fixture import credentials, tls_ingress

if sys.platform == "win32" or os.environ.get("SAU_TEST_PAIRED_CHECK") != "1":
    pytest.skip("set SAU_TEST_PAIRED_CHECK=1 to run the installed desktop/browser fixture", allow_module_level=True)

from tests.cli_distribution import install_cli
from tests.test_bitbrowser_platform_checks import KEY, WINDOW_ID, browser_harness, harness
from tests.test_shared_adspower_process import installations


ROOT = Path(__file__).resolve().parents[2]


def install_service(name, python, destination):
    subprocess.run(["uv", "build", "--wheel", "--out-dir", destination, ROOT / name], check=True,
                   stdout=subprocess.DEVNULL)
    wheel, = destination.glob("*.whl")
    subprocess.run(["uv", "pip", "install", "--no-deps", "--python", python, wheel], check=True)


@pytest.fixture(scope="module")
def installed_services(tmp_path_factory, installations):
    build = tmp_path_factory.mktemp("independent-packages")
    private_bin = installations[0].parent
    install_service("cli-service", private_bin / "python", build / "worker-wheel")
    cloud = build / "Gateway installation"
    venv.EnvBuilder(with_pip=False).create(cloud)
    cloud_python = cloud / "bin/python"
    cloud_packages = Path(subprocess.check_output(
        [cloud_python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
    dependencies = [p for p in sys.path if Path(p).name in {"site-packages", "dist-packages"}]
    (cloud_packages / "fixture_dependencies.pth").write_text("\n".join(dependencies) + "\n")
    install_service("gateway", cloud_python, build / "gateway-wheel")
    artifact = os.environ.get("SAU_TEST_DESKTOP_ARTIFACT")
    if artifact:
        from desktop_fixture import bootstrapped_worker
        with bootstrapped_worker(ROOT, build, Path(artifact)) as launcher:
            yield launcher, cloud_python
    else:
        yield private_bin / "cli-service", cloud_python


@pytest.fixture
def installed_gateway(gateway_env, installed_services, tmp_path):
    _, python = installed_services
    env = {k: os.environ[k] for k in ("PATH", "GATEWAY_AUTH_CLIENT_ID", "GATEWAY_AUTH_SECRET_KEY", "GATEWAY_DATABASE_URL")}
    gateway_cli = python.parent / "publish-task-gateway-web-api"
    subprocess.run([gateway_cli, "migrate"], env=env, cwd=tmp_path, check=True)
    with socket.socket() as public_sock, socket.socket() as internal_sock:
        public_sock.bind(("127.0.0.1", 0))
        internal_sock.bind(("127.0.0.1", 0))
        public_port, internal_port = public_sock.getsockname()[1], internal_sock.getsockname()[1]
    proc = subprocess.Popen([gateway_cli, "serve", "--host", "127.0.0.1", "--port", str(public_port),
                             "--internal-port", str(internal_port)], env=env, cwd=tmp_path)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{internal_port}", trust_env=False) as internal:
            deadline = time.monotonic() + 10
            while True:
                try:
                    if httpx.get(f"http://127.0.0.1:{public_port}/health-check", trust_env=False).is_success:
                        break
                except httpx.TransportError:
                    pass
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            with tls_ingress(public_port, tmp_path) as (public, cert):
                yield str(public.base_url), cert, internal
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.parametrize(("outcome", "state", "login"), [
    ("valid", "succeeded", "valid"), ("login", "failed", "login-or-verification-required"), ("missing", "failed", "unknown"),
    ("offline", "failed", "unknown"), ("verification", "failed", "verification-required")])
def test_installed_self_check_reports_only_offline_login_evidence(
        installed_gateway, installed_services, harness, tmp_path, outcome, state, login):
    url, cert, client = installed_gateway
    worker, _ = installed_services
    profile_id = WINDOW_ID if outcome != "missing" else "absent"
    platform = "rednote" if outcome == "verification" else "tiktok"
    harness.site.outcome[platform] = outcome
    harness.api.queue("/browser/list", status=503 if outcome == "offline" else 200, payload={"success": True, "data": {"list": [{"id": WINDOW_ID, "name": "Shop"}]}})
    env = {"PATH": os.environ["PATH"], "HOME": str(harness.profile.home), "OFFLINE_OS_PROFILE": str(harness.profile.home),
           "SAU_HOME": str(tmp_path / "private CLI data"), "SAU_GATEWAY_URL": url, "SAU_GATEWAY_CA_FILE": str(cert),
           **credentials(), "BITBROWSER_API_BASE": f"http://127.0.0.1:{harness.api_port}",
           "BITBROWSER_API_KEY": KEY}
    result = subprocess.run([worker, "check", "--provider", "bitbrowser", "--platform", platform, "--profile-id", profile_id],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45)
    assert result.returncode == (0 if state == "succeeded" else 1), (result.stdout, result.stderr)
    if outcome == "offline":
        assert "Provider unavailable: bitbrowser" in result.stderr
    record = json.loads(result.stdout)
    assert KEY not in result.stdout
    assert record["task"]["action"] == "check"
    assert record["state"] == state
    receipt = record["receipt"]
    assert receipt["cloudConnected"]
    assert receipt["profileVisible"] == receipt["cliInvoked"] == (outcome not in ("missing", "offline"))
    assert receipt["platformLogin"] == login
    assert client.get("/internal/occurrences/" + record["workflowId"]).json() == record
    report = client.get("/internal/sessions/" + record["sessionId"]).json()
    assert report["release"] == report["cliRelease"] == "0.1.0"
    expected = 3 if os.environ.get("SAU_TEST_DESKTOP_ARTIFACT") else 1
    assert (report["capacity"], report["freeSlots"]) == (expected, expected)
    assert {"platform": "tiktok", "action": "check"} in report["capabilities"]
    assert harness.site.documents == ([] if outcome in ("missing", "offline") else [(platform, "/publish/publish" if platform == "rednote" else "/tiktokstudio/upload")])
