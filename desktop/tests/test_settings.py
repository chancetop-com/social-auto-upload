import json
import os
from pathlib import Path

from dotenv import dotenv_values
from sau_worker.desktop import CONFIG_KEYS, apply_settings, configure

from desktop.tests.signing_fixture import CREDENTIALS


def test_reinstall_reuses_settings_and_only_prompts_for_a_new_selected_provider(tmp_path):
    state = tmp_path / "Worker Data"
    state.mkdir()
    initial = dict(SAU_GATEWAY_URL="https://example.test/gateway", **CREDENTIALS,
                   BITBROWSER_API_KEY="local-bit-key", BITBROWSER_API_BASE="http://127.0.0.1:4444",
                   WORKER_MAX_CONCURRENCY="3")
    asked = []
    def prompt(name):
        asked.append(name)
        return "local-ads-key"
    first = configure(state, initial, prompt)
    assert first["SAU_PROVIDERS"] == "bitbrowser"
    assert not asked
    second = configure(state, {"SAU_PROVIDERS": "bitbrowser,adspower"}, prompt)
    assert second["ADSPOWER_API_KEY"] == "local-ads-key"
    assert len(asked) == 1 and "ADSPOWER_API_KEY" in asked[0]
    assert second["SAU_GATEWAY_URL"] == "https://example.test/gateway"
    assert second["WORKER_MAX_CONCURRENCY"] == "3"
    assert second["BITBROWSER_API_BASE"] == "http://127.0.0.1:4444"


def test_explicit_dev_alias_survives_restart_without_a_managed_provider_key(tmp_path):
    from sau_worker.worker import Settings

    env = {**CREDENTIALS, "SAU_DEV_CHROME_ALIASES": "field-tiktok"}
    def unexpected_prompt(name):
        raise AssertionError(f"An explicit Chrome-only test target asked for {name}")

    configure(tmp_path, env, unexpected_prompt)
    restarted = Settings.from_env(dotenv_values(tmp_path / ".env"))
    assert list(restarted.dev_aliases) == ["field-tiktok"]
    assert restarted.providers == {}


def test_login_migrates_legacy_once_and_prefers_environment(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    path = state / ".env"
    legacy = state / "settings.json"
    special = r"c:\path\it's #${literal}"
    legacy.write_text(json.dumps({"SAU_CLIENT_SECRET": "old", "SAU_GIT_SSH_KEY": special}))
    with monkeypatch.context() as env:
        env.setattr(os, "environ", {"SAU_CLIENT_SECRET": "injected"})
        apply_settings(tmp_path)
        assert os.environ["SAU_CLIENT_SECRET"] == "injected"
        assert os.environ["SAU_GIT_SSH_KEY"] == special
    assert dotenv_values(path, interpolate=False)["SAU_CLIENT_SECRET"] == "old"
    path.write_text("# operator setting\nSAU_CLIENT_SECRET=from-file\n")
    with monkeypatch.context() as env:
        env.setattr(os, "environ", {})
        apply_settings(tmp_path)
        assert os.environ["SAU_CLIENT_SECRET"] == "from-file"
        assert "SAU_GIT_SSH_KEY" not in os.environ


def test_env_example_lists_every_desktop_config_key():
    example = Path(__file__).resolve().parents[2] / ".env.example"
    keys = set()
    for line in example.read_text(encoding="utf-8").splitlines():
        line = line.strip().lstrip("#").strip()
        if "=" in line:
            keys.add(line.split("=", 1)[0].strip())

    assert CONFIG_KEYS <= keys
    assert keys - CONFIG_KEYS == {"SAU_HOME"}
