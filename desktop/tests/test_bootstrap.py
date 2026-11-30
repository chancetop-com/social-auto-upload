import os
from pathlib import Path
import platform
import subprocess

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
    import shutil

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
