"""Control the paired runtime inside a user-level desktop install."""
import csv
from getpass import getpass
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from dotenv import dotenv_values, load_dotenv, set_key

from . import __version__
from .state import atomic_write, lock, read, write
from .host import write_host
from .rollout import assignment_for, ensure_machine_id, verify_image
from .login import native_login
from .supervisor import claimed_worker, drain, interpreter, local_status, start, supervise
from .__main__ import main as worker_main
from .providers import DEFAULT_BASES
from .worker import Settings


CONFIG_KEYS = {
    "SAU_RELEASE_CHECK_PROVIDER", "SAU_RELEASE_CHECK_PROFILE", "SAU_RELEASE_CHECK_PLATFORM",
    "SAU_GATEWAY_URL", "SAU_GATEWAY_CA_FILE", "SAU_CLIENT_ID", "SAU_CLIENT_SECRET",
    "WORKER_MAX_CONCURRENCY", "SAU_PROVIDERS", "SAU_DEV_CHROME_ALIASES",
    "BITBROWSER_APP_PATH", "ADSPOWER_APP_PATH", "BITBROWSER_API_BASE", "BITBROWSER_API_KEY",
    "ADSPOWER_API_BASE", "ADSPOWER_API_KEY",
    "SAU_REPO_URL", "SAU_GIT_SSH_KEY", "SAU_GITHUB_TOKEN", "SAU_PIP_INDEX_URL",
    "SAU_UV_BIN", "SAU_PYTHON_VERSION",
    "LOCAL_BROWSER", "LOCAL_CHROME_PATH", "LOCAL_CHROME_HEADLESS", "YT_PROXY",
}


def update_env_file(path, changes):
    """Preserve operator comments and unrelated keys; publish all changes together."""
    with TemporaryDirectory(dir=path.parent) as work:
        staged = Path(work) / ".env"
        if path.exists():
            staged.write_text(path.read_text(encoding="utf-8-sig"), encoding="utf-8")
        for key, value in sorted(changes.items()):
            set_key(staged, key, value)
        atomic_write(path, staged.read_text(encoding="utf-8") if changes else "")


def desktop_env_file(state):
    path = state / ".env"
    legacy = state / "settings.json"
    if not path.exists() and legacy.is_file():
        # An existing .env is authoritative. Keep the old file intact for rollback.
        with lock(state / "config-migration.lock") as acquired:
            if not acquired:
                raise ValueError("Desktop configuration migration in progress; retry")
            if not path.exists():
                values = read(legacy)
                update_env_file(path, {key: values[key] for key in CONFIG_KEYS if key in values})
    return path


def configure(state, env, prompt=getpass):
    path = desktop_env_file(state)
    saved = dotenv_values(path, encoding="utf-8-sig", interpolate=False)
    values = {key: value for key, value in (saved | dict(env)).items()
              if key in CONFIG_KEYS and value is not None}
    paired = Settings.from_env(values)
    if "SAU_PROVIDERS" not in values:
        if paired.providers or paired.dev_aliases:
            values["SAU_PROVIDERS"] = ",".join(paired.providers)
        else:
            values["SAU_PROVIDERS"] = "bitbrowser"
    selected = Settings.from_env(values)
    if not selected.providers and not selected.dev_aliases:
        raise ValueError("Select a managed provider or an explicit development Chrome alias")
    for provider in selected.providers:
        key = provider.upper() + "_API_KEY"
        if not values.get(key, "").strip():
            if prompt is getpass and not sys.stdin.isatty():
                raise ValueError(f"Set {key} or run bootstrap from an interactive terminal")
            values[key] = prompt(f"{key}: ").strip()
            if not values[key]:
                raise ValueError(f"Missing {key}")
    ensure_machine_id(state, preferred=env.get("SAU_BOOTSTRAP_MACHINE_ID"))
    bootstrap_token = (env.get("SAU_BOOTSTRAP_SESSION_TOKEN") or "").strip()
    if bootstrap_token and not (state / "session-token").exists():
        atomic_write(state / "session-token", bootstrap_token)
    changes = {key: value for key, value in values.items() if saved.get(key) != value}
    if changes:
        update_env_file(path, changes)
    return values


def apply_settings(root):
    load_dotenv(desktop_env_file(root / "state"), encoding="utf-8-sig", interpolate=False)
    os.environ.pop("SAU_CLI_PATH", None)
    os.environ.update(SAU_CLI_PYTHON=str(interpreter(root)), SAU_INSTALL_ROOT=str(root),
                      SAU_HOME=str(root / "state/cli"))


def private_state(root):
    state = root / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    if os.name == "nt":
        # A custom writable parent may grant access to other local accounts.
        who = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"], text=True)
        sid = next(csv.reader([who.strip()]))[-1]
        subprocess.run(["icacls.exe", state, "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                       stdout=subprocess.DEVNULL, check=True)
    else:
        state.chmod(0o700)
    return state


def launcher_script(*, windows):
    # The calling shell outlives the private interpreter. In particular Windows
    # can only remove its executable/DLLs after the uninstall command exits.
    if windows:
        return r"""@echo off
setlocal
if /i "%~1"=="run" if "%~2"=="" if exist "%~dp0release-host.ps1" goto managed_run
"%~dp0program\runtime\Scripts\python.exe" -IB -m sau_worker.desktop %*
if errorlevel 1 exit /b %errorlevel%
if /i not "%~1"=="uninstall" exit /b 0
rd /s /q "%~dp0program"
if exist "%~dp0program" exit /b 1
del "%~f0" & exit /b 0
:managed_run
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0release-host.ps1"
exit /b %errorlevel%
""".replace("\n", "\r\n")
    return """#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
if [ "$#" = 1 ] && [ "$1" = run ] && [ -x "$root/release-host.sh" ]; then
    exec "$root/release-host.sh"
fi
if [ "${1:-}" = uninstall ]; then
    "$root/program/runtime/bin/python" -IB -m sau_worker.desktop "$@"
    /bin/rm -rf -- "$root/program"
    /bin/rm -f -- "$root/cli-service"
else
    exec "$root/program/runtime/bin/python" -IB -m sau_worker.desktop "$@"
fi
"""


def installed_python(program):
    candidates = (
        program / "runtime" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
        program / "runtime" / ("python.exe" if os.name == "nt" else "bin/python3.11"),
    )
    return next((path for path in candidates if path.is_file()), None)


def installed_revision(program):
    marker = program / "release.revision"
    if marker.is_file():
        return marker.read_text(encoding="ascii").strip()
    manifest = read(program / "release.json")
    revision = manifest.get("revision") if isinstance(manifest, dict) else None
    return revision if isinstance(revision, str) else None


def recover_interrupted_install(root, program, launcher):
    """Restore a program moved aside by a killed switch, then let the install retry.

    Callers must hold state/install.lock: while an installer is live the backup
    is mid-switch and must not be moved back.
    """
    if program.exists() or not launcher.exists():
        return
    backups = [root / ".install-backup", *sorted(root.glob(".install-*/previous-program"))]
    for backup in backups:
        if backup.is_dir() and not backup.is_symlink() and (backup / "release.json").is_file():
            backup.rename(program)
            return
    raise ValueError("Install root already contains another cli-service")


def remove_backup(backup):
    """Best-effort removal of the superseded program; a live child may hold it."""
    try:
        shutil.rmtree(backup)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def install(root, revision, target):
    root = Path(root).resolve()
    image = Path(sys.prefix).resolve().parent
    manifest = json.loads((image / "release.json").read_text(encoding="utf-8"))
    system = ("windows" if os.name == "nt" else "macos")
    machine = {"amd64": "x86_64"}.get(platform.machine().lower(), platform.machine().lower())
    expected = dict(schema=1, revision=revision, target=target, version=__version__)
    if (manifest != expected or target != system + "-" + machine or
            version("social-auto-upload") != __version__ or version("social-media-worker") != __version__):
        raise ValueError("Release revision, target or paired CLI version mismatch")
    launcher = root / ("cli-service.cmd" if os.name == "nt" else "cli-service")
    program = root / "program"
    if any(p.is_symlink() for p in (program, root / "state", launcher)):
        raise ValueError("Install paths must be local directories and files")
    state = private_state(root)
    migrating = os.environ.get("SAU_BOOTSTRAP_MIGRATE") == "1"
    with lock(state / "control.lock") as ctrl_acquired, lock(state / "install.lock") as acquired:
        if not ctrl_acquired:
            raise ValueError("Another desktop maintenance operation is active")
        if not acquired:
            raise ValueError("Another installer is active")
        # Only the lock holder may be mid-switch, so restore a killed switch's
        # backup here rather than before the locks.
        recover_interrupted_install(root, program, launcher)
        if any(p.is_symlink() for p in (program, root / "state", launcher)):
            raise ValueError("Install paths must be local directories and files")
        if (state / "uninstalled").exists() and program.exists():
            raise ValueError("Uninstall is still pending; finish cli-service uninstall before reinstalling")
        marker = program / "release.revision"
        legacy_marker = program / "package.sha256"
        backup = root / ".install-backup"
        if program.exists() and backup.exists():
            # A previous switch could not clean up (a live child or antivirus
            # held the old runtime); retry here, before deciding to switch.
            remove_backup(backup)
        assignment_path = os.environ.get("SAU_BOOTSTRAP_ASSIGNMENT")
        batch = assignment_for(read(Path(assignment_path)), target) if assignment_path else None
        if batch and batch["revision"] != revision:
            raise ValueError("Installer pin differs from the Gateway assignment")
        needs_replace = False
        if program.exists():
            if (
                (not marker.is_file() and not legacy_marker.is_file())
                or installed_python(program) is None
                or not (program / "release.json").is_file()
            ):
                raise ValueError("Expected an existing paired desktop installation")
            if installed_revision(program) != revision:
                if not migrating:
                    raise ValueError("Another release occupies this root; use the managed upgrade")
                needs_replace = True
            elif not marker.is_file():
                # Accept a 31c0f1b ZIP install and convert it to the source-pull layout.
                if not migrating:
                    raise ValueError("Another release occupies this root; use the managed upgrade")
                needs_replace = True
        configure(state, os.environ)
        if needs_replace:
            drain(root)
            for name in (".versions", ".retired-release"):
                if (root / name).is_dir():
                    shutil.rmtree(root / name)
            for name in ("upgrade.json", "release-check-result.json"):
                (state / name).unlink(missing_ok=True)
        if batch and not read(state / "upgrade.json"):
            write(state / "upgrade.json", {**batch, "step": "draining"})
        if needs_replace or not program.exists():
            # Copy out of the running staged interpreter on Windows before the atomic rename.
            with TemporaryDirectory(dir=root, prefix=".install-") as scratch:
                installing = Path(scratch) / "program"
                shutil.copytree(image, installing, symlinks=True)
                (installing / "release.revision").write_text(revision, encoding="ascii")
                if needs_replace and program.exists():
                    if backup.exists():
                        raise ValueError(
                            "A previous program backup is still in use; close programs using it and retry"
                        )
                    program.rename(backup)
                try:
                    installing.rename(program)
                except BaseException:
                    if not program.exists() and backup.exists():
                        backup.rename(program)
                    raise
        write_host(root, windows=os.name == "nt")
        atomic_write(launcher, launcher_script(windows=os.name == "nt"), executable=True)
        if backup.exists():
            # The new program, host and launcher are already in place; a delayed
            # cleanup must not leave the host pointing at the old runtime.
            if not remove_backup(backup):
                print(f"Previous program backup could not be removed yet: {backup}", file=sys.stderr, flush=True)
        (state / "uninstalled").unlink(missing_ok=True)
    # Always start through the installed copy; the bootstrap stage is disposable.
    return subprocess.call([interpreter(root), "-IB", "-m", "sau_worker.desktop", "start"], cwd=root)


def main():
    args = sys.argv[1:]
    if len(args) == 3 and args[0] == "_verify":
        verify_image(Path(sys.prefix).resolve().parent, {"revision": args[1], "target": args[2]})
        return 0
    if len(args) == 4 and args[0] == "install":
        return install(*args[1:])
    root = Path(sys.prefix).resolve().parents[1]
    if not (root / "program/release.json").is_file():
        raise ValueError("Run the installed cli-service launcher")
    apply_settings(root)
    state = root / "state"
    if args == ["_probe-install"]:
        verify_image(root / "program", read(state / "upgrade.json"))
        return 0
    if args in (["_supervise"], ["run"]):
        return supervise(root)
    if len(args) == 2 and args[0] == "_worker":
        return claimed_worker(root, args[1])
    if args == ["status"]:
        print(json.dumps(local_status(root)))
        return 0
    controls = (["start"], ["stop"], ["disable"], ["enable"], ["restart"], ["restart", "--force"], ["uninstall"])
    if args in controls:
        force = args == ["restart", "--force"]
        if force:
            drain(root, force=True)
        with lock(state / "control.lock") as acquired:
            if not acquired:
                raise ValueError("Another desktop maintenance operation is active")
            if args == ["uninstall"]:
                with lock(state / "install.lock") as can_remove:
                    if not can_remove:
                        raise ValueError("Another installer is active")
                    (state / "uninstalled").touch()
                    drain(root)
                    native_login(root, remove=True)
                    for name in ("release-host.sh", "release-host.ps1", "verify-install.py"):
                        (root / name).unlink(missing_ok=True)
                    for name in (".versions", ".retired-release"):
                        if (root / name).is_dir():
                            shutil.rmtree(root / name)
                    for name in ("upgrade.json", "release-check-result.json"):
                        (state / name).unlink(missing_ok=True)
                return 0
            if args == ["disable"]:
                (state / "disabled").touch()
            if args[0] in {"enable", "restart"}:
                configure(state, os.environ)
            if args[0] in {"stop", "disable", "restart"}:
                drain(root)
            if args == ["disable"]:
                native_login(root, remove=True)
            if args == ["enable"]:
                (state / "disabled").unlink(missing_ok=True)
            if args[0] in {"start", "enable", "restart"}:
                print(json.dumps(start(root)))
            return 0
    result = worker_main()
    if args and args[0] == "check" and result == 0:
        import argparse
        options = argparse.ArgumentParser()
        for option in ("provider", "profile-id", "platform"):
            options.add_argument("--" + option, required=True)
        chosen = options.parse_args(args[1:])
        write(state / "release-check-target.json", {"provider": chosen.provider, "profile": chosen.profile_id,
                                                   "platform": chosen.platform})
    return result


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (EOFError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc))
