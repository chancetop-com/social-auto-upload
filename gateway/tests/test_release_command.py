"""Exercise the operator's release CLI against a restarted local Gateway."""
import json
import os
from pathlib import Path
import subprocess
import sys

from gateway_fixture import live_gateway

ROOT = Path(__file__).resolve().parents[2]
CLI = [sys.executable, ROOT / "desktop/release.py"]


def test_retired_environment_flag_is_rejected():
    attempt = subprocess.run(
        [*CLI, "worker", "--env", "dev"], capture_output=True, text=True, env={"PATH": os.defpath}
    )
    assert attempt.returncode
    assert "unrecognized arguments: --env dev" in attempt.stderr


def run(env, *args):
    return subprocess.run([*CLI, *args], env=env, text=True, capture_output=True, timeout=20)


def test_selected_commit_registration_and_status_after_terminal_exit(gateway_env):
    revision = subprocess.check_output(["git", "-C", ROOT, "rev-parse", "HEAD"], text=True).strip()
    env = {"PATH": os.environ["PATH"]}
    command = ["worker", "--ref", revision]
    with live_gateway() as gateway:
        env["SAU_RELEASE_GATEWAY_URL"] = str(gateway.internal.base_url)
        completed = run(env, *command)
        assert completed.returncode == 0, completed.stderr
        summary = json.loads(completed.stdout)
        assert summary["revision"] == revision
        assert "packages" not in summary
    with live_gateway() as gateway:
        env["SAU_RELEASE_GATEWAY_URL"] = str(gateway.internal.base_url)
        again = run(env, "status", "--release-id", summary["releaseId"])
        assert again.returncode == 0, again.stderr
        assert json.loads(again.stdout)["revision"] == summary["revision"]


def test_registration_checks_the_peer_before_superseding_either_environment(
        gateway_env, another_gateway_database, monkeypatch, tmp_path):
    from test_releases import manifest

    script = ROOT / "desktop/register-desktop-release.sh"
    evidence = tmp_path / "archive"

    def register(api, expected, *flags, ref="HEAD"):
        return subprocess.run([
            "/bin/bash", script, "--ref", ref, "--allow-unpushed",
            "--context", "local-" + expected, "--namespace", expected, *flags,
            "--port", str(api.internal.base_url.port), "--evidence", evidence,
        ], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
            text=True, capture_output=True, timeout=15)

    monkeypatch.setenv("GATEWAY_RELEASE_NAMESPACE", "dev")
    with live_gateway() as dev, monkeypatch.context() as other:
        other.setenv("GATEWAY_RELEASE_NAMESPACE", "uat")
        with another_gateway_database(other), live_gateway() as uat:
            for name, api in (("dev", dev), ("uat", uat)):
                result = register(api, name)
                assert result.returncode == 0, result.stderr
            archive = evidence / "registrations.jsonl"
            before = archive.read_text()
            dev_id, uat_id = [json.loads(line)["releaseId"] for line in before.splitlines()]
            assert dev_id != uat_id
            for own, name, api, own_id, other_id in (
                ("dev", "uat", dev, dev_id, uat_id), ("uat", "dev", uat, uat_id, dev_id),
            ):
                for flags in ([], ["--reuse-forward"]):
                    result = register(api, name, *flags, ref="HEAD~1")
                    assert result.returncode != 0 and "namespace does not match" in result.stderr
                # A socket could now reach the wrong Gateway even after the preflight.
                for path in ("/internal/releases", f"/internal/namespaces/{name}/releases"):
                    assert api.internal.post(path, json=manifest()).status_code == 409
                    assert api.internal.get(f"{path}/{own_id}").status_code == 409
                path = f"/internal/namespaces/{own}/releases"
                assert api.internal.get(f"{path}/{other_id}").status_code == 404
                status = api.internal.get(f"{path}/{own_id}").raise_for_status().json()
                assert status["namespace"] == own and not status["superseded"]
            assert register(dev, "uatt").returncode != 0
            assert archive.read_text() == before


def test_unknown_gateway_namespace_cannot_fall_back_to_standalone(gateway_env, monkeypatch):
    from test_releases import manifest

    with live_gateway() as standalone:
        release = standalone.internal.post("/internal/releases", json=manifest()).raise_for_status().json()
        release_id = release["releaseId"]
    monkeypatch.setenv("GATEWAY_RELEASE_NAMESPACE", "unknown")
    with live_gateway() as gateway:
        assert gateway.internal.get(f"/internal/releases/{release_id}").status_code == 409
        assert gateway.internal.get(f"/internal/namespaces/dev/releases/{release_id}").status_code == 503
