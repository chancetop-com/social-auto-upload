import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

import pytest

DESKTOP = Path(__file__).resolve().parents[1]
SHA = "1" * 40


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_bootstrap_sh_rejects_invalid_revision_and_keeps_root_clean(tmp_path):
    root = tmp_path / "Selected Install"
    installer = tmp_path / "bootstrap.sh"
    installer.write_bytes((DESKTOP / "bootstrap.sh").read_bytes())
    for bad in ("not-a-sha", "abc123", "A" * 40):
        res = subprocess.run(
            ["/bin/sh", installer, bad, str(root)],
            capture_output=True,
            text=True,
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        )
        assert res.returncode == 2
    assert not (root / "program").exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_bootstrap_sh_cleans_stage_when_git_fetch_fails(tmp_path):
    root = tmp_path / "Selected Install"
    installer = tmp_path / "bootstrap.sh"
    installer.write_bytes((DESKTOP / "bootstrap.sh").read_bytes())
    res = subprocess.run(
        ["/bin/sh", installer, SHA, str(root)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": os.environ["PATH"],
            "SAU_REPO_URL": str(tmp_path / "missing-repo.git"),
        },
    )
    assert res.returncode != 0
    assert not list(root.glob(".bootstrap.*"))
    assert not (root / "program").exists()


def test_windows_bootstrap_rejects_invalid_revision(tmp_path):
    pwsh = os.environ.get("SAU_TEST_PWSH") or shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is required for the Windows bootstrap fixture")
    root = tmp_path / "User's chosen root"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "LOCALAPPDATA": str(tmp_path / "Local App Data"),
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "PROCESSOR_ARCHITEW6432": "",
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
    }
    res = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", DESKTOP / "bootstrap.ps1", "-Revision", "bad", "-InstallRoot", str(root)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert not (root / "program").exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_bootstrap_sh_reports_a_lock_hash_mismatch_as_exit_65(tmp_path):
    repo = tmp_path / "fixture-repo"
    (repo / "desktop").mkdir(parents=True)
    (repo / "cli-service").mkdir()
    (repo / "desktop/requirements.lock").write_text("idna==3.11 --hash=sha256:" + "0" * 64 + "\n")
    (repo / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0.1.0'\n")
    (repo / "cli-service/pyproject.toml").write_text("[project]\nname='fixture-worker'\nversion='0.1.0'\n")
    subprocess.run(["git", "-C", repo, "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "-m", "fixture"],
        check=True,
        capture_output=True,
    )
    revision = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    uv_stub = fake_bin / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = venv ]; then\n"
        "  for last do :; done\n"
        "  mkdir -p \"$last/bin\" \"$UV_PYTHON_INSTALL_DIR\"\n"
        "  printf '#!/bin/sh\\nexit 1\\n' > \"$UV_PYTHON_INSTALL_DIR/python\"\n"
        "  chmod +x \"$UV_PYTHON_INSTALL_DIR/python\"\n"
        "  ln -s \"$UV_PYTHON_INSTALL_DIR/python\" \"$last/bin/python\"\n"
        "  exit 0\n"
        "fi\n"
        "echo '  × Failed to download `idna==3.11`' >&2\n"
        "echo '  ╰─▶ Hash mismatch for `idna==3.11`' >&2\n"
        "exit 1\n"
    )
    uv_stub.chmod(0o755)
    root = tmp_path / "Install Root"
    res = subprocess.run(
        ["/bin/sh", DESKTOP / "bootstrap.sh", revision, str(root)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "SAU_REPO_URL": str(repo),
            "SAU_UV_BIN": str(uv_stub),
        },
    )
    assert res.returncode == 65, (res.stdout, res.stderr)
    assert "Hash mismatch" in res.stderr
    assert not (root / "program").exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_approved_sh_restores_program_left_by_an_interrupted_switch(tmp_path):
    import json

    root = tmp_path / "Interrupted Root"
    (root / "state").mkdir(parents=True)
    (root / "cli-service").write_text("#!/bin/sh\nexit 0\n")
    (root / "release-host.sh").write_text("#!/bin/sh\nexit 0\n")
    backup = root / ".install-backup"
    (backup / "runtime/bin").mkdir(parents=True)
    (backup / "release.revision").write_text("a" * 40)
    (backup / "release.json").write_text(
        json.dumps({"schema": 1, "revision": "a" * 40, "target": "macos-arm64", "version": "0.1.0"})
    )
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    env.pop("SAU_CLIENT_SECRET", None)
    res = subprocess.run(
        ["/bin/sh", DESKTOP / "bootstrap.sh", "--approved", str(root)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode != 0
    assert "Set SAU_CLIENT_SECRET" in res.stderr
    assert (root / "program/release.revision").read_text() == "a" * 40
    assert not backup.exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_approved_sh_leaves_backup_alone_while_another_installer_holds_the_lock(tmp_path):
    import fcntl
    import json

    root = tmp_path / "Interrupted Root"
    state = root / "state"
    state.mkdir(parents=True)
    (root / "cli-service").write_text("#!/bin/sh\nexit 0\n")
    (root / "release-host.sh").write_text("#!/bin/sh\nexit 0\n")
    backup = root / ".install-backup"
    (backup / "runtime/bin").mkdir(parents=True)
    (backup / "release.revision").write_text("a" * 40)
    (backup / "release.json").write_text(
        json.dumps({"schema": 1, "revision": "a" * 40, "target": "macos-arm64", "version": "0.1.0"})
    )
    lock_path = state / "install.lock"
    lock_path.touch()
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    env.pop("SAU_CLIENT_SECRET", None)
    with lock_path.open("r+") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = subprocess.run(
                ["/bin/sh", DESKTOP / "bootstrap.sh", "--approved", str(root)],
                capture_output=True,
                text=True,
                env=env,
            )
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
    assert res.returncode != 0
    assert "Another installer is active" in res.stderr
    assert backup.exists()
    assert not (root / "program").exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "  × No solution found when resolving dependencies\n"
            "  ╰─▶ Because there is no version of idna==3.11, your project's\n"
            "      requirements are unsatisfiable. The network was disabled and\n"
            "      idna==3.11 was not found in the cache.\n",
            1,
        ),
        (
            "  × No solution found when resolving dependencies\n"
            "  ╰─▶ Because there is no version of idna==3.11, your project's\n"
            "      requirements are unsatisfiable.\n",
            65,
        ),
    ],
)
def test_bootstrap_sh_retries_offline_solver_failures_but_reports_stale_locks_as_defects(tmp_path, stderr, expected):
    repo = tmp_path / "fixture-repo"
    (repo / "desktop").mkdir(parents=True)
    (repo / "cli-service").mkdir()
    (repo / "desktop/requirements.lock").write_text("idna==3.11 --hash=sha256:" + "0" * 64 + "\n")
    (repo / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0.1.0'\n")
    (repo / "cli-service/pyproject.toml").write_text("[project]\nname='fixture-worker'\nversion='0.1.0'\n")
    subprocess.run(["git", "-C", repo, "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "-m", "fixture"],
        check=True,
        capture_output=True,
    )
    revision = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    uv_stub = fake_bin / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = venv ]; then\n"
        "  for last do :; done\n"
        "  mkdir -p \"$last/bin\" \"$UV_PYTHON_INSTALL_DIR\"\n"
        "  printf '#!/bin/sh\\nexit 1\\n' > \"$UV_PYTHON_INSTALL_DIR/python\"\n"
        "  chmod +x \"$UV_PYTHON_INSTALL_DIR/python\"\n"
        "  ln -s \"$UV_PYTHON_INSTALL_DIR/python\" \"$last/bin/python\"\n"
        "  exit 0\n"
        "fi\n"
        "cat >&2 <<'EOF'\n"
        f"{stderr}"
        "EOF\n"
        "exit 1\n"
    )
    uv_stub.chmod(0o755)
    root = tmp_path / "Install Root"
    res = subprocess.run(
        ["/bin/sh", DESKTOP / "bootstrap.sh", revision, str(root)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "SAU_REPO_URL": str(repo),
            "SAU_UV_BIN": str(uv_stub),
        },
    )
    assert res.returncode == expected, (res.stdout, res.stderr)
    assert "No solution found" in res.stderr
    assert not (root / "program").exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_bootstrap_sh_defaults_to_https_when_only_github_token_is_set(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    uv_stub = fake_bin / "uv"
    uv_stub.write_text("#!/bin/sh\nexit 0\n")
    uv_stub.chmod(0o755)
    seen_url = tmp_path / "seen-git-url"
    git_stub = fake_bin / "git"
    git_stub.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = --git-dir ] && [ \"$3\" = cat-file ]; then exit 1; fi\n"
        f"if [ \"$1\" = --git-dir ] && [ \"$3\" = fetch ] && [ \"$4\" = --depth=1 ]; then printf '%s' \"$5\" > {str(seen_url)!r}; exit 1; fi\n"
        f"exec /usr/bin/git \"$@\"\n"
    )
    git_stub.chmod(0o755)
    root = tmp_path / "Install Root"
    res = subprocess.run(
        ["/bin/sh", DESKTOP / "bootstrap.sh", SHA, str(root)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "SAU_GITHUB_TOKEN": "ghp_test_token",
        },
    )
    assert res.returncode != 0
    assert seen_url.read_text() == "https://github.com/chancetop-com/social-auto-upload.git"


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
@pytest.mark.parametrize("zip_layout", [False, True])
def test_approved_sh_migrates_legacy_pre_session_token_install_and_preserves_state(tmp_path, zip_layout):
    import json
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from uuid import uuid4

    from desktop.tests.signing_fixture import CREDENTIALS, assert_signed

    root = tmp_path / "Legacy Root"
    state = root / "state"
    program = root / "program"
    (state / "cli").mkdir(parents=True)
    (program / "runtime/bin").mkdir(parents=True)
    old_rev = "a" * 40
    new_rev = "b" * 40
    machine_id = "11111111-1111-4111-8111-111111111111"
    (state / "machine-id").write_text(machine_id)
    (state / "cli/cookies.db").write_text("preserved")
    (root / "cli-service").write_text("#!/bin/sh\necho unexpected-old-start >&2\nexit 99\n")
    (root / "cli-service").chmod(0o755)
    (root / "release-host.sh").write_text("#!/bin/sh\nexit 0\n")
    if zip_layout:
        (program / "package.sha256").write_text("f" * 64)
        (program / "release.json").write_text(
            json.dumps({"schema": 1, "revision": old_rev, "target": "macos-arm64", "version": "0.1.0"})
        )
        legacy_py = program / "runtime/bin/python3.11"
    else:
        (program / "release.revision").write_text(old_rev)
        legacy_py = program / "runtime/bin/python"
    # Simulate 3b089e5 GatewayAuth lacking session_token.
    legacy_py.write_text("#!/bin/sh\nexit 1\n")
    legacy_py.chmod(0o755)

    seen_requests = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            assert_signed(self.headers, "POST", "127.0.0.1", self.path, raw)
            body = json.loads(raw)
            seen_requests.append((self.path, body))
            if self.path == "/session":
                payload = {"token": str(uuid4())}
            else:
                payload = {
                    "approved": {
                        "releaseId": str(uuid4()),
                        "revision": new_rev,
                        "target": "wrong-target",
                        "version": "0.1.0",
                    }
                }
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
        thread = Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        try:
            res = subprocess.run(
                ["/bin/sh", DESKTOP / "bootstrap.sh", "--approved", str(root)],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "HOME": str(tmp_path),
                    **{k: v for k, v in CREDENTIALS.items() if k != "SAU_SESSION_TOKEN"},
                    "SAU_GATEWAY_URL": f"http://127.0.0.1:{peer.server_port}",
                },
            )
        finally:
            peer.shutdown()

    assert res.returncode != 0
    assert "unexpected-old-start" not in res.stderr
    assert "release revision or target" in res.stderr.lower()
    assert [p for p, _ in seen_requests] == ["/session", "/session/release/discover"]
    assert seen_requests[0][1]["device_id"] == machine_id
    assert seen_requests[0][1]["version"] == "bootstrap"
    assert seen_requests[1][1]["revision"] == old_rev
    assert (state / "cli/cookies.db").read_text() == "preserved"
    assert (state / "session-token").is_file()


def test_bootstrap_env_loads_state_file_for_the_child_and_process_env_wins(tmp_path):
    env_file = tmp_path / "state/.env"
    env_file.parent.mkdir()
    env_file.write_text("SAU_TEST_FROM_FILE=file\nSAU_TEST_BOTH=file\n")
    code = (
        "import os\n"
        "print(os.environ.get('SAU_TEST_FROM_FILE', ''))\n"
        "print(os.environ.get('SAU_TEST_BOTH', ''))\n"
        "print(os.environ.get('SAU_BOOTSTRAP_ENV_LOADED', ''))\n"
        "raise SystemExit(7)\n"
    )
    env = {**os.environ, "SAU_TEST_BOTH": "process"}
    env.pop("SAU_TEST_FROM_FILE", None)
    env.pop("SAU_BOOTSTRAP_ENV_LOADED", None)
    env.pop("PYTHON_DOTENV_DISABLED", None)
    res = subprocess.run(
        [sys.executable, "-I", str(DESKTOP / "bootstrap_env.py"), str(env_file),
         sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 7, res.stderr
    assert res.stdout.splitlines() == ["file", "process", "1"]


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native configuration loader")
def test_native_loader_matches_dotenv_with_quotes_and_duplicate_keys(tmp_path):
    from dotenv import dotenv_values

    settings = tmp_path / "fixture.conf"
    settings.write_text("""ACTIVE=foo#bar
ACTIVE='final path' # note
WITHHELD=old
export 'WITHHELD' # bare declaration
MULTILINE="first
UV_CACHE_DIR=inside a quoted value
last"
ESCAPE="a\\tb"
EMPTY=
LITERAL=${ACTIVE}
""", newline="\r\n")
    expected = dotenv_values(settings, interpolate=False)
    keys = list(expected)
    res = subprocess.run(["/usr/bin/perl", DESKTOP / "bootstrap_env.pl", settings,
                          sys.executable, "-I", "-c",
                          "import json,os,sys; print(json.dumps({k:os.getenv(k) for k in sys.argv[1:]}))", *keys],
                         check=True, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    import json
    assert json.loads(res.stdout) == expected


def _preload_uv_stub(tmp_path, exit_code):
    log = tmp_path / "uv-args"
    uv = tmp_path / "fake-bin/uv"
    uv.parent.mkdir()
    uv.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {str(log)!r}\n"
        f"exit {exit_code}\n"
    )
    uv.chmod(0o755)
    return uv, log


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_bootstrap_sh_preloads_state_env_before_installing(tmp_path):
    root = tmp_path / "Install Root"
    (root / "state").mkdir(parents=True)
    (root / "state/.env").write_text(
        "\ufeffexport UV_CACHE_DIR='offline cache' # selected by operator\n"
        "UV_PYTHON_INSTALL_DIR=/from-file\n"
        'MULTILINE="one\nUV_CACHE_DIR=fake\nthree"\n'
        'LITERAL=${HOME}/unchanged # comment\n')
    # Use the normal --approved reuse path so the settings travel through the
    # shell entry point before any Python, uv, network or external cache access.
    (root / "program/runtime/bin").mkdir(parents=True)
    python = root / "program/runtime/bin/python"
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    (root / "program/release.revision").touch()
    (root / "release-host.sh").touch()
    launcher = root / "cli-service"
    launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$UV_CACHE_DIR" "$UV_PYTHON_INSTALL_DIR" "$LITERAL" "$MULTILINE"\n')
    launcher.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "UV_PYTHON_INSTALL_DIR": "/from-process"}
    res = subprocess.run(["/bin/sh", DESKTOP / "bootstrap.sh", "--approved", str(root)],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == ["offline cache", "/from-process", "${HOME}/unchanged",
                                      "one", "UV_CACHE_DIR=fake", "three"]


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS native bootstrap")
def test_bootstrap_sh_skips_preload_without_state_env(tmp_path):
    installer = tmp_path / "bootstrap.sh"
    installer.write_bytes((DESKTOP / "bootstrap.sh").read_bytes())
    uv, log = _preload_uv_stub(tmp_path, 42)
    res = subprocess.run(
        ["/bin/sh", str(installer), "bad", str(tmp_path / "Install Root")],
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "SAU_UV_BIN": str(uv)},
    )
    assert res.returncode == 2, (res.stdout, res.stderr)
    assert not log.exists()


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX uv stub for the PowerShell fixture")
def test_windows_bootstrap_preloads_state_env_before_installing(tmp_path):
    pwsh = os.environ.get("SAU_TEST_PWSH") or shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is required for the Windows bootstrap fixture")
    root = tmp_path / "User's chosen root"
    (root / "state").mkdir(parents=True)
    (root / "state/.env").write_text("SAU_TEST_PRELOAD=1\n")
    uv, log = _preload_uv_stub(tmp_path, 42)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "LOCALAPPDATA": str(tmp_path / "Local App Data"),
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "PROCESSOR_ARCHITEW6432": "",
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
        "SAU_UV_BIN": str(uv),
    }
    res = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(DESKTOP / "bootstrap.ps1"),
         "-Revision", SHA, "-InstallRoot", str(root)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 42, (res.stdout, res.stderr)
    args = log.read_text().splitlines()
    assert args[:3] == ["run", "--no-project", "--script"]
    assert Path(args[3]).name == "bootstrap_env.py"
    assert args[4] == str(root / "state/.env")
    assert "-File" in args and str(DESKTOP / "bootstrap.ps1") in args
    assert "-Revision" in args and SHA in args
    assert not (root / "program").exists()


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX uv stub for the PowerShell fixture")
def test_windows_bootstrap_skips_preload_without_state_env(tmp_path):
    pwsh = os.environ.get("SAU_TEST_PWSH") or shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is required for the Windows bootstrap fixture")
    root = tmp_path / "User's chosen root"
    uv, log = _preload_uv_stub(tmp_path, 42)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "LOCALAPPDATA": str(tmp_path / "Local App Data"),
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "PROCESSOR_ARCHITEW6432": "",
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
        "SAU_UV_BIN": str(uv),
    }
    res = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(DESKTOP / "bootstrap.ps1"),
         "-Revision", SHA, "-InstallRoot", str(root)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    if log.exists():
        assert "bootstrap_env.py" not in log.read_text()
