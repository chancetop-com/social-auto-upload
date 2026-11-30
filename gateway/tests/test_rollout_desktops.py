"""Two temporary macOS installations, PostgreSQL and the operator CLI, with a no-browser check fixture."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import time

import pytest

from desktop.tests.native_login_fixture import stub_commands
from gateway_fixture import MACHINES, credentials, live_gateway
from test_release_command import ROOT, run

_FIXTURE_LOCK_PACKAGES = frozenset(
    {"anyio", "certifi", "h11", "httpcore", "httpx", "idna", "typing-extensions"}
)


def _extract_fixture_lock(lockfile: Path) -> str:
    selected = []
    keep = False
    for line in lockfile.read_text(encoding="utf-8").splitlines(keepends=True):
        if line and not line[0].isspace():
            pkg = line.split("==", 1)[0].strip().lower()
            keep = pkg in _FIXTURE_LOCK_PACKAGES
        if keep:
            selected.append(line)
    assert selected, "Expected httpx dependency pins in desktop/requirements.lock"
    return "".join(selected)


def _build_fixture_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    repo = tmp_path / "fixture-repo"
    repo.mkdir()
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "tests")
    shutil.copytree(ROOT / "cli-service", repo / "cli-service", ignore=ignore)
    shutil.copytree(ROOT / "desktop", repo / "desktop", ignore=ignore)
    (repo / "desktop/requirements.lock").write_text(
        _extract_fixture_lock(ROOT / "desktop/requirements.lock"),
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = ["setuptools>=69"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        '[project]\n'
        'name = "social-auto-upload"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.10,<3.13"\n'
        'dependencies = []\n\n'
        '[project.scripts]\n'
        'sau = "sau_cli:main"\n\n'
        '[tool.setuptools]\n'
        'package-dir = {"" = "cli"}\n'
        'py-modules = ["sau_cli"]\n',
        encoding="utf-8",
    )
    (repo / "cli").mkdir()
    cli_py = repo / "cli/sau_cli.py"
    good_cli = (
        "import os\n"
        "from pathlib import Path\n"
        "import sys\n"
        "import time\n\n"
        "def main():\n"
        "    if sys.argv[1:] == ['--version']:\n"
        "        print('sau 0.1.0')\n"
        "        return 0\n"
        "    state = Path(os.environ['SAU_INSTALL_ROOT']) / 'state'\n"
        "    (state / 'fixture-check').touch()\n"
        "    while (state / 'hold').exists():\n"
        "        time.sleep(0.05)\n"
        "    if marker := os.environ.get('SAU_WINDOW_CLOSED_FILE'):\n"
        "        Path(marker).touch()\n"
        "    print('valid')\n"
        "    return 0\n\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n"
    )
    cli_py.write_text(good_cli, encoding="utf-8")

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    git("init")
    git("config", "user.name", "Fixture Operator")
    git("config", "user.email", "fixture@example.test")
    git("remote", "add", "origin", "https://github.com/chancetop-com/social-auto-upload.git")
    git("add", "-A")
    git("commit", "-m", "fixture good v1")
    rev1 = git("rev-parse", "HEAD")

    (repo / "RELEASE_MARKER").write_text("v2\n", encoding="utf-8")
    git("add", "RELEASE_MARKER")
    git("commit", "-m", "fixture good v2")
    rev2 = git("rev-parse", "HEAD")

    cli_py.write_text(
        "import sys\n"
        "def main():\n"
        "    print('sau broken', file=sys.stderr)\n"
        "    return 1\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    git("add", "cli/sau_cli.py")
    git("commit", "-m", "fixture defective v3")
    rev3 = git("rev-parse", "HEAD")
    return repo, [rev1, rev2, rev3]


def until(check, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError(f"timed out waiting for {check.__name__}")


@pytest.mark.skipif(
    platform.system() != "Darwin"
    or os.environ.get("SAU_TEST_SOURCE_ROLLOUT") != "1",
    reason="set SAU_TEST_SOURCE_ROLLOUT=1 to run the full uv source-pull rollout fixture",
)
def test_two_installed_workers_drain_report_validate_and_pause(tmp_path, gateway_env):
    uv_bin = shutil.which("uv")
    assert uv_bin, "uv must be installed to run the source-pull rollout fixture"
    python_bin = shutil.which("python3.11") or "3.11"
    uv_cache = os.environ.get("UV_CACHE_DIR") or subprocess.check_output(
        [uv_bin, "cache", "dir"], text=True
    ).strip()
    fixture_repo, revisions = _build_fixture_repo(tmp_path)
    with live_gateway() as gateway, ExitStack() as cleanup:
        operator = {
            "PATH": os.environ["PATH"],
            "SAU_RELEASE_GATEWAY_URL": str(gateway.internal.base_url),
        }

        def release(revision):
            result = subprocess.run(
                [os.sys.executable, fixture_repo / "desktop/release.py", "worker", "--env", "dev", "--ref", revision],
                env=operator,
                text=True,
                capture_output=True,
                timeout=20,
            )
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)["releaseId"]

        def status(release_id):
            return gateway.internal.get("/internal/releases/" + release_id).json()

        first = release(revisions[0])
        roots = []
        machine_roots = {}
        for name, machine in zip(("A", "B"), MACHINES):
            home = tmp_path / ("User " + name)
            root = tmp_path / ("Worker " + name)
            home.mkdir()
            env = {
                "HOME": str(home),
                "PATH": stub_commands(home / "commands-bin"),
                "SAU_REPO_URL": str(fixture_repo),
                "SAU_UV_BIN": uv_bin,
                "SAU_PYTHON_VERSION": python_bin,
                "UV_CACHE_DIR": uv_cache,
                "SAU_GATEWAY_URL": str(gateway.public.base_url),
                **credentials(machine),
                "SAU_DEV_CHROME_ALIASES": name,
                "SAU_RELEASE_CHECK_PROVIDER": "local-chrome",
                "SAU_RELEASE_CHECK_PROFILE": name,
                "SAU_RELEASE_CHECK_PLATFORM": "tiktok",
            }
            result = subprocess.run(
                [ROOT / "desktop/bootstrap.sh", "--approved", root],
                capture_output=True,
                timeout=180,
                check=False,
                text=True,
                env=env,
            )
            if (root / "cli-service").exists():
                cleanup.callback(subprocess.run, [root / "cli-service", "stop"], env=env, timeout=35)
            assert result.returncode == 0, result.stderr
            cleanup.callback((root / "state/hold").unlink, missing_ok=True)
            roots.append(root)
            machine_roots[(root / "state/machine-id").read_text().strip()] = root

            def validated(root=root):
                current = status(first)
                return (
                    len(current["nodes"]) == len(roots)
                    and current["onlineReady"]
                    and not (root / "state/upgrade.json").exists()
                )

            until(validated)
            (root / "state/fixture-check").unlink()
        for name, root in zip(("A", "B"), roots):
            (root / "state/hold").touch()
            record = {
                "workflowId": "fixture-old-" + name,
                "provider": "local-chrome",
                "profileId": name,
                "platform": "tiktok",
                "action": "check",
                "release": "0.1.0",
                "contractVersion": 1,
                "requiredCapability": "tiktok.check",
            }
            response = gateway.internal.post("/internal/occurrences", json=record)
            response.raise_for_status()
            until((root / "state/fixture-check").exists)
        second = release(revisions[1])
        for index in range(2):

            def draining(index=index):
                history = status(second)["batches"]
                return len(history) == index + 1 and history[-1]["phase"] == "draining" and history[-1]

            batch = until(draining)
            root = machine_roots[batch["machineId"]]
            assert json.loads((root / "program/release.json").read_text())["revision"] == revisions[0]
            old_session = json.loads((root / "state/worker.json").read_text())["sessionId"]
            (root / "state/hold").unlink()

            def complete(index=index, root=root):
                history = status(second)["batches"]
                return history[index]["phase"] == "ready" and not (root / ".versions").exists()

            until(complete)
            assert json.loads((root / "state/worker.json").read_text())["sessionId"] != old_session
            assert json.loads((root / "program/release.json").read_text())["revision"] == revisions[1]
            assert (
                gateway.internal.get(
                    "/internal/occurrences/fixture-old-" + root.name[-1],
                ).json()["state"]
                == "succeeded"
            )
        status_cli = run(operator, "status", "--env", "dev", "--release-id", second)
        completed = json.loads(status_cli.stdout)
        assert completed["onlineReady"] and all(b["checkWorkflowId"] for b in completed["batches"])
        defective = release(revisions[-1])
        until(lambda: status(defective)["pauseReason"])
        assert len(status(defective)["batches"]) == 1
        for root in roots:
            assert json.loads((root / "program/release.json").read_text())["revision"] == revisions[1]
