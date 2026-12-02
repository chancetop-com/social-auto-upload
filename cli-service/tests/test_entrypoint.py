"""The standalone entry point loads the operator .env without overriding process values."""
import os

from sau_worker import __main__ as entry


def test_standalone_main_loads_cwd_env_and_keeps_process_values(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SAU_STANDALONE_FILE=file\nSAU_STANDALONE_BOTH=file\n")
    env = {"SAU_STANDALONE_BOTH": "process"}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(entry, "main", lambda: 0)

    assert entry.standalone_main() == 0
    assert env["SAU_STANDALONE_FILE"] == "file"
    assert env["SAU_STANDALONE_BOTH"] == "process"


def test_standalone_main_skips_dotenv_for_a_paired_cli(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SAU_STANDALONE_FILE=file\n")
    env = {"PYTHON_DOTENV_DISABLED": "1"}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(entry, "main", lambda: 0)

    assert entry.standalone_main() == 0
    assert "SAU_STANDALONE_FILE" not in env
