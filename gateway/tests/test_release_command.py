"""Exercise the operator's release CLI against a restarted local Gateway."""
import json
import os
from pathlib import Path
import subprocess
import sys

from gateway_fixture import live_gateway

ROOT = Path(__file__).resolve().parents[2]
CLI = [sys.executable, ROOT / "desktop/release.py"]


def test_environment_is_checked_before_contacting_gateway():
    for args, reason in (
        ([], "--env"),
        (["--env", "uat"], "disabled"),
        (["--env", "prod"], "disabled"),
        (["--env", "qa"], "invalid choice"),
    ):
        attempt = subprocess.run([*CLI, "worker", *args], capture_output=True, text=True, env={"PATH": os.defpath})
        assert attempt.returncode and reason in attempt.stderr


def run(env, *args):
    return subprocess.run([*CLI, *args], env=env, text=True, capture_output=True, timeout=20)


def test_selected_commit_registration_and_status_after_terminal_exit(gateway_env):
    revision = subprocess.check_output(["git", "-C", ROOT, "rev-parse", "HEAD"], text=True).strip()
    env = {"PATH": os.environ["PATH"]}
    command = ["worker", "--env", "dev", "--ref", revision]
    with live_gateway() as gateway:
        env["SAU_RELEASE_GATEWAY_URL"] = str(gateway.internal.base_url)
        completed = run(env, *command)
        assert completed.returncode == 0, completed.stderr
        summary = json.loads(completed.stdout)
        assert summary["revision"] == revision
        assert "packages" not in summary
    with live_gateway() as gateway:
        env["SAU_RELEASE_GATEWAY_URL"] = str(gateway.internal.base_url)
        again = run(env, "status", "--env", "dev", "--release-id", summary["releaseId"])
        assert again.returncode == 0, again.stderr
        assert json.loads(again.stdout)["revision"] == summary["revision"]
