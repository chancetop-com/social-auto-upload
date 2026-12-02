from functools import partial
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4
from urllib.parse import unquote, urlparse

import pytest

from sau_worker import login, volume_login
from sau_worker.host import write_host
from sau_worker.supervisor import drain
from desktop.tests.test_lifecycle import installation
from desktop.tests.test_supervision import wait_for


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS volume login")


def test_launchd_opens_the_installed_app_without_touching_worker_files(tmp_path, monkeypatch):
    root = tmp_path / "volume/QA root"
    (root / "state").mkdir(parents=True)
    (root / "state/machine-id").write_text(str(uuid4()))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert volume_login.on_volume(Path("/Volumes/disk/qa"))
    for alias in (Path("/volumes"), Path("/System/Volumes/Data/Volumes")):
        if alias.exists() and alias.samefile("/Volumes"):
            assert volume_login.on_volume(alias / "disk/qa")
    assert not volume_login.on_volume(root)
    spec = plistlib.loads(login.registration(root, windows=False, user=None))
    directory = volume_login.launcher_directory(root)
    app = Path(unquote(urlparse(spec["ProgramArguments"][4]).path))
    assert spec["WorkingDirectory"] == "/"
    assert "StandardOutPath" not in spec and "StandardErrorPath" not in spec
    assert not (Path.home() / "Library/Application Support").exists()
    assert app.is_relative_to(directory)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert spec["AssociatedBundleIdentifiers"] == [info["CFBundleIdentifier"]]
    assert info["LSUIElement"] and info["NSRemovableVolumesUsageDescription"]
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", app], check=True)
    signature = subprocess.run(["/usr/bin/codesign", "-dv", "--verbose=2", app],
                               check=True, capture_output=True, text=True)
    assert f"Identifier={info['CFBundleIdentifier']}" in signature.stderr
    volume_login.save_plist(volume_login.login_plist(login.label(root)), spec)
    with monkeypatch.context() as second:
        def unexpected_build(*args, **kwargs):
            pytest.fail("Same-root re-registration rebuilt the signed app")
        second.setattr(subprocess, "run", unexpected_build)
        assert plistlib.loads(login.registration(root, windows=False, user=None)) == spec


def test_uninstall_preserves_unidentifiable_bundle_and_removes_owned_app(tmp_path, monkeypatch):
    root = tmp_path / "worker"
    (root / "state").mkdir(parents=True)
    (root / "state/machine-id").write_text(str(uuid4()))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    name = login.label(root)
    spec = volume_login.prepare(root, name)
    app = Path(unquote(urlparse(spec["ProgramArguments"][4]).path))
    corrupt = root / "launcher/0123456789abcdef" / app.name / "Contents/Info.plist"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text('<?xml version="1.0"?><plist><dict>')
    volume_login.remove_bundles(root, name)
    assert corrupt.exists() and not app.exists()


def test_control_script_reports_inaccessible_interpreter_without_python(tmp_path):
    from sau_worker.desktop import launcher_script

    root = tmp_path / "worker"
    (root / "program/runtime/bin").mkdir(parents=True)
    state = root / "state"
    state.mkdir()
    interpreter = state / "managed-python"
    interpreter.symlink_to(sys.executable)
    (root / "program/runtime/bin/python").symlink_to(interpreter)
    cli = root / "cli-service"
    cli.write_text(launcher_script(windows=False))
    cli.chmod(0o700)
    state.chmod(0)
    try:
        snapshot = json.loads(subprocess.check_output([cli, "status"], text=True))
        assert snapshot["running"] is None and "ACL" in snapshot["launcherError"]
    finally:
        state.chmod(0o700)


def test_replaces_loaded_legacy_agent_before_bootstrapping_new_one(tmp_path, monkeypatch):
    root = tmp_path / "disk/worker"
    (root / "state").mkdir(parents=True)
    home = tmp_path / "home"
    name = login.label(root)
    plist = home / "Library/LaunchAgents" / (name + ".plist")
    plist.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    plist.write_bytes(plistlib.dumps({"Label": name, "WorkingDirectory": str(root),
                                     "ProgramArguments": [str(root / "release-host.sh")]}))
    monkeypatch.setattr(volume_login, "prepare", lambda path, name: {"WorkingDirectory": str(home)})
    neighbor = plist.parent / "net.connexup.social-auto-upload.other.plist"
    neighbor.write_text('<?xml version="1.0"?><plist><date>not-a-date</date></plist>')
    actions = []
    def launchctl(args, *, check=True):
        actions.append((args[1], args[-1]))
        if args[1] == "print":
            return subprocess.CompletedProcess(args, 0 if args[-1].endswith("/" + name) else 1)
        if args[1] == "bootstrap":
            assert plistlib.loads(plist.read_bytes())["WorkingDirectory"] == str(home)
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(login, "native", launchctl)
    login.native_login(root, start=True)
    domain = f"gui/{os.getuid()}/{name}"
    assert actions == [("print", domain + ".app"), ("print", domain), ("bootout", domain),
                       ("bootstrap", str(plist))]



def test_launch_wrapper_opens_only_the_persisted_generation(tmp_path):
    plist = tmp_path / "job.plist"
    spec = {}
    volume_login.renew(spec)
    volume_login.save_plist(plist, spec)
    stub = tmp_path / "fake-open"
    stub.write_text('#!/bin/sh\ntouch "$TEST_DIRECTORY/opened"\n')
    stub.chmod(0o700)
    launchctl = tmp_path / "fake-launchctl"
    launchctl.write_text('#!/bin/sh\n[ "$1" != getenv ] || echo "$SAU_VOLUME_LOGIN_GENERATION:stopped"\n')
    launchctl.chmod(0o700)
    wrapper = volume_login.OPEN_APP.replace("/usr/bin/open", shlex.quote(str(stub)))
    wrapper = wrapper.replace("/bin/launchctl", shlex.quote(str(launchctl)))
    args = ["/bin/sh", "-c", wrapper, "job", "file:///volume/Worker.app", "key", plist]
    env = {**os.environ, **spec["EnvironmentVariables"], "TEST_DIRECTORY": str(tmp_path)}
    subprocess.run(args, check=True, env=env)
    assert (tmp_path / "opened").exists()
    (tmp_path / "opened").unlink()
    volume_login.renew(spec)
    volume_login.save_plist(plist, spec)
    subprocess.run(args, check=True, env=env)
    assert not (tmp_path / "opened").exists()


@pytest.fixture
def volume_installation(installation, monkeypatch, request):
    root, gateway, control = installation
    target = os.getenv("SAU_TEST_VOLUME_DIRECTORY")
    if not target:
        return root, gateway, control
    assert volume_login.on_volume(Path(target).resolve())
    scratch = TemporaryDirectory(dir=target, prefix="sau-login-test-")
    request.addfinalizer(scratch.cleanup)
    mounted = Path(scratch.name) / "QA worker"
    shutil.copytree(root, mounted, symlinks=True)
    return mounted, gateway, partial(control, install_root=mounted)


@pytest.mark.skipif(os.getenv("SAU_TEST_NATIVE_VOLUME_LOGIN") != "1",
                    reason="requires a logged-in macOS GUI session")
def test_native_app_login_claims_without_terminal_and_detects_access_errors(volume_installation, tmp_path, monkeypatch):
    root, gateway, cli = volume_installation
    fake = tmp_path / "native/launchctl"
    fake.unlink()
    fake.symlink_to("/bin/launchctl")
    state = root / "state"
    identity = str(uuid4())
    (state / "machine-id").write_text(identity)
    # Mirror a wheel install. LaunchServices must never read the developer's
    # checkout (which may itself live on a TCC-protected Desktop).
    site = next((root / "program/runtime/lib").glob("python*/site-packages"))
    shutil.copytree(Path(login.__file__).parent, site / "sau_worker",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (site / "worker.pth").write_text(str(Path(pytest.__file__).resolve().parents[1]) + "\n")
    # Keep the paired CLI, browser launches and Gateway entirely in the fixture.
    write_host(root, windows=False)
    host = root / "release-host.sh"
    stub_path = str(tmp_path / "native") + ":/usr/bin:/bin:/usr/sbin"
    environment = f"export HOME={shlex.quote(str(tmp_path / 'home'))} PATH={shlex.quote(stub_path)}"
    pause = tmp_path / "defer-host"
    waiting = tmp_path / "host-waiting"
    gate = (f"if [ -f {shlex.quote(str(pause))} ]; then touch {shlex.quote(str(waiting))}; "
            f"while [ -f {shlex.quote(str(pause))} ]; do sleep 0.1; done; fi")
    host.write_text(host.read_text().replace("set -eu", "set -eu\n" + environment + "\n" + gate))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    name = login.label(root)
    directory = volume_login.launcher_directory(root)
    plist = volume_login.login_plist(name)
    service = f"gui/{os.getuid()}/{name}.app"
    result_file = root / "state/launcher-result"
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    gateway.ready = True
    gateway.ack.set()
    (root / "finish").touch()
    identity_file = state / "machine-id"

    def launch(spec):
        return subprocess.run(spec["ProgramArguments"], env={**env, **spec["EnvironmentVariables"]}, timeout=15)

    def boot():
        subprocess.run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", plist], check=True)

    def wait_state(phase):
        def matches():
            stored = subprocess.run(["/bin/launchctl", "getenv", volume_login.status_key(name)],
                                    capture_output=True, text=True).stdout.strip()
            return stored.split(":")[:2] == [volume_login.generation(volume_login.read_plist(plist)), phase]
        wait_for(matches, timeout=30)

    alias = Path("/System/Volumes/Data/Volumes") / root.relative_to("/Volumes") if volume_login.on_volume(root) else root
    if not alias.exists():
        alias = root
    assert login.label(alias) == name
    foreground = subprocess.Popen([host], cwd=root, env=env)
    try:
        wait_for(lambda: cli("status")["running"] and plist.is_file())
        old_pid = cli("status")["pid"]
        zip_plists = []
        for spelling, executable in ((alias, "python3.11"), (Path("/volumes") / root.relative_to("/Volumes"), "python")) if volume_login.on_volume(root) else ():
            if spelling == root or not spelling.exists():
                continue
            old_name = login.path_label(spelling)
            old_path = volume_login.login_plist(old_name)
            zip_plists.append(old_path)
            volume_login.save_plist(old_path, {
                "Label": old_name, "WorkingDirectory": str(spelling),
                "ProgramArguments": [str(spelling / "program/runtime/bin" / executable), "-IB", "-m",
                                     "sau_worker.desktop", "_supervise"]})

        managed_pid = cli("start")["pid"]
        assert managed_pid != old_pid and foreground.wait(timeout=10) == 0
        assert (state / "launcher.log").is_file()
        assert not any(path.exists() for path in zip_plists)
        assert cli("start", install_root=alias)["pid"] == managed_pid
        gateway.pending = True
        wait_for(lambda: gateway.results, timeout=30)
        assert gateway.results[0]["receipt"]["outcome"] == "published"

        # A legacy host re-enters _supervise after its draining supervisor has
        # exited 75. Transfer the new runtime to the GUI without a manual start.
        drain(root)
        alias_service = None
        if alias != root:
            alias_name = login.path_label(alias)
            alias_path = volume_login.login_plist(alias_name)
            alias_service = f"gui/{os.getuid()}/{alias_name}"
            volume_login.save_plist(alias_path, {
                "Label": alias_name, "WorkingDirectory": str(alias),
                "ProgramArguments": [str(alias / "program/runtime/bin/python"), "-IB", "-m",
                                     "sau_worker.desktop", "_supervise"]})
            subprocess.run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", alias_path], check=True)
            assert subprocess.run(["/bin/launchctl", "print", alias_service], capture_output=True).returncode == 0
        revision = "b" * 40
        (root / ".versions").mkdir(exist_ok=True)
        (root / ".versions/switch").write_text(revision)
        (root / "program/release.revision").write_text(revision)
        gateway.pending = True
        cli("_supervise")
        wait_for(lambda: len(gateway.results) == 2, timeout=30)
        if alias_service:
            assert not alias_path.exists()
            assert subprocess.run(["/bin/launchctl", "print", alias_service], capture_output=True).returncode
        cli("stop")
        assert not cli("status")["running"]
        assert subprocess.run(["/bin/launchctl", "print", service], capture_output=True).returncode
        spec = volume_login.read_plist(plist)

        identity_file.unlink()
        assert launch(spec).returncode
        wait_state("unavailable")
        identity_file.write_text(str(uuid4()))
        assert launch(spec).returncode
        wait_state("wrong-installation")
        identity_file.chmod(0)
        try:
            assert launch(spec).returncode == 0
            message = volume_login.failure(root, name, volume_login.generation(spec))
            assert str(identity_file) in message and "ACL" in message
            assert cli("status")["launcherError"] == message
        finally:
            identity_file.chmod(0o600)

        state.chmod(0)
        try:
            assert launch(spec).returncode == 0
            wait_state("permissions")
            snapshot = cli("status")
            assert snapshot["running"] is None and "ACL" in snapshot["launcherError"]
        finally:
            state.chmod(0o700)

        # Stop during a late mount. Neither a queued retry, an app returning
        # from consent, nor a host already spawned with the old ID may claim.
        identity_file.unlink()
        result_file.unlink(missing_ok=True)
        boot()
        wait_state("unavailable")
        cli("stop", install_root=alias)
        new_spec = volume_login.read_plist(plist)
        assert volume_login.generation(new_spec) != volume_login.generation(spec)
        identity_file.write_text(identity)
        gateway.pending = True
        assert launch(spec).returncode == 0
        subprocess.run(["/usr/bin/open", "-n", "-W", "-g", "-u", spec["ProgramArguments"][4], "--args",
                        "--sau-volume-login", volume_login.generation(spec)], check=True, timeout=15)
        subprocess.run([host], env={**env, **spec["EnvironmentVariables"]}, check=True, timeout=15)
        assert not cli("status")["running"] and len(gateway.results) == 2
        assert subprocess.run(["/bin/launchctl", "print", service], capture_output=True).returncode

        # Next GUI login reads the saved generation. A late mount resumes by
        # itself through launchd KeepAlive without an operator start.
        result_file.unlink(missing_ok=True)
        app_source = site / "sau_worker/volume-login.js"
        with app_source.open("a") as source:
            source.write("\n// Updated test release.\n")
        offline = root.with_name("temporarily offline")
        root.rename(offline)
        try:
            boot()
            wait_state("open-failed")
        finally:
            offline.rename(root)
        wait_for(lambda: len(gateway.results) == 3, timeout=75)
        refreshed = volume_login.read_plist(plist)
        assert volume_login.generation(refreshed) == volume_login.generation(new_spec)
        assert refreshed["ProgramArguments"][4] != new_spec["ProgramArguments"][4]
        assert cli("status")["running"]
        cli("stop")

        # A public start waiting for the app can be cancelled through the
        # public stop command. Keep the installation readable to the CLI.
        pause.touch()
        pending = cli("start", wait=False)
        try:
            wait_for(waiting.exists, timeout=15)
            cli("stop", install_root=alias)
            _, error = pending.communicate(timeout=10)
            assert pending.returncode and "cancelled" in error
        finally:
            if pending.poll() is None:
                pending.kill()
                pending.wait()
            pause.unlink(missing_ok=True)
        assert not cli("status")["running"]

        # Stop also fences a legacy host paused inside its upgrade probe:
        # drop the gate only after stop has completed. The host has no app ID.
        pause.touch()
        waiting.unlink(missing_ok=True)
        old_host = subprocess.Popen([host], cwd=root, env=env)
        try:
            wait_for(waiting.exists)
            cli("stop")
            gateway.pending = True
            pause.unlink()
            assert old_host.wait(timeout=15) == 0
            assert not cli("status")["running"] and len(gateway.results) == 3
            assert subprocess.run(["/bin/launchctl", "print", service], capture_output=True).returncode
        finally:
            pause.unlink(missing_ok=True)
            if old_host.poll() is None:
                old_host.kill()
                old_host.wait()
    finally:
        cli("stop")
        login.native_login(root, remove=True)
        if foreground.poll() is None:
            foreground.terminate()
            foreground.wait(timeout=10)
