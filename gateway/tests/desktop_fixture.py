"""Exercise the released bootstrap using fake user homes, then isolate the OS account lookup."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess

from gateway_fixture import credentials
from desktop.tests.native_login_fixture import stub_commands


def uv_cache_dir(uv):
    """Reuse the host uv cache even though the bootstrap runs under a fake HOME."""
    if os.environ.get("UV_CACHE_DIR"):
        return os.environ["UV_CACHE_DIR"]
    if not uv:
        return None
    try:
        return subprocess.run(
            [uv, "cache", "dir"], check=True, capture_output=True, text=True, timeout=30
        ).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def write_login_settings(root, env):
    """A GUI login receives the per-install settings, independent of the test shell."""
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / ".env").write_text("".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}\n" for key, value in env.items()
        if key not in {"HOME", "PATH"}
    ), encoding="utf-8")


@contextmanager
def bootstrapped_worker(root, build, revision):
    with ExitStack() as cleanup:
        for custom_root in (False, True):
            home = build / ("Custom home" if custom_root else "Default home")
            home.mkdir()
            selected = build / "Installed worker" if custom_root else home / "Library/Application Support/social-auto-upload"
            command = [root / "desktop/bootstrap.sh", revision]
            if custom_root:
                command.append(selected)
            uv = os.environ.get("SAU_UV_BIN") or shutil.which("uv")
            path = stub_commands(home / "native")
            if uv:
                path = f"{Path(uv).parent}:{path}"
            env = {
                "HOME": str(home),
                "PATH": path,
                "SAU_REPO_URL": str(root),
                "SAU_GATEWAY_URL": "http://127.0.0.1:1",
                "BITBROWSER_API_BASE": "http://127.0.0.1:1",
                **credentials(),
                "BITBROWSER_API_KEY": "fixture-only",
                "WORKER_MAX_CONCURRENCY": "3",
                "SAU_CLI_PATH": "/unrelated/sau",
            }
            if uv:
                env["SAU_UV_BIN"] = uv
            if os.environ.get("SAU_PYTHON_VERSION"):
                env["SAU_PYTHON_VERSION"] = os.environ["SAU_PYTHON_VERSION"]
            cache_dir = uv_cache_dir(uv)
            if cache_dir:
                env["UV_CACHE_DIR"] = cache_dir

            def bootstrap(environment):
                completed = subprocess.run(command, env=environment, cwd=build, text=True, capture_output=True, timeout=180)
                assert completed.returncode == 0, completed.stderr
                return json.loads(completed.stdout)

            write_login_settings(selected, env)
            first = bootstrap(env)
            cleanup.callback(subprocess.run, [selected / "cli-service", "stop"], env=env, check=True, timeout=60, stdout=subprocess.DEVNULL)
            assert Path(first["root"]).samefile(selected)
            retry = {"HOME": str(home), "PATH": env["PATH"]}
            for key in ("SAU_UV_BIN", "SAU_PYTHON_VERSION", "UV_CACHE_DIR"):
                if env.get(key):
                    retry[key] = env[key]
            assert bootstrap(retry) == first
            assert not list(selected.glob(".bootstrap.*"))
            assert json.loads((selected / "program/release.json").read_text())["revision"] == revision
            assert (selected / "program/release.revision").read_text() == revision
            python = selected / "program/runtime/bin/python"
            probe = subprocess.check_output(
                [
                    python,
                    "-IB",
                    "-c",
                    "import sys, cv2, patchright, sau_cli, sau_worker; "
                    "print(sys.prefix, cv2.__file__, patchright.__file__, sau_cli.__file__, sau_worker.__file__, sep='\\n')",
                ],
                env={"HOME": str(home), "PATH": "/usr/bin:/bin", "SAU_HOME": str(selected / "state/cli")},
                cwd=build,
                text=True,
            )
            assert all(Path(p).resolve().is_relative_to(selected.resolve()) for p in probe.splitlines())
        # The CLI's OS-account lock lives in the real account home by design. This test-only
        # hook maps pwd.getpwuid to the synthetic user's fixture, as in the wheel smoke.
        packages = next((selected / "program/runtime/lib").glob("python*/site-packages"))
        shutil.copyfile(root / "tests/fixtures/offline_account.py", packages / "offline_account.py")
        (packages / "offline_account.pth").write_text(
            "import os; os.environ.get('OFFLINE_OS_PROFILE') and __import__('offline_account')\n"
        )
        yield selected / "cli-service"
