import os
from pathlib import Path

import pytest
from sau_worker.desktop import CONFIG_KEYS, apply_settings, configure

from desktop.tests.signing_fixture import CREDENTIALS


def test_configure_reads_the_operator_env_file_and_never_writes_it(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    path = state / ".env"
    path.write_text("# operator setting\nSAU_GATEWAY_URL=https://example.test/gateway\n"
     "WORKER_MAX_CONCURRENCY=3\n", encoding="utf-8")
    before = (path.read_text(encoding="utf-8"), path.stat().st_mtime_ns)

    values = configure(state, {**CREDENTIALS, "BITBROWSER_API_KEY": "local-bit-key"})

    assert values["SAU_GATEWAY_URL"] == "https://example.test/gateway"
    assert values["WORKER_MAX_CONCURRENCY"] == "3"
    assert values["SAU_PROVIDERS"] == "bitbrowser"
    assert (path.read_text(encoding="utf-8"), path.stat().st_mtime_ns) == before


def test_configure_keeps_polling_overrides_and_prefers_process_settings(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    timers = {
        "WORKER_CLAIM_WAIT_SECONDS": "20",
        "WORKER_HEARTBEAT_INTERVAL_SECONDS": "25",
        "WORKER_PROFILE_SYNC_INTERVAL_SECONDS": "90",
        "WORKER_RETRY_INITIAL_SECONDS": "3",
        "WORKER_RETRY_MAX_SECONDS": "45",
        "WORKER_PROVIDER_RETRY_MAX_SECONDS": "15",
    }
    (state / ".env").write_text("".join(f"{k}={v}\n" for k, v in timers.items()))
    values = configure(state, {**CREDENTIALS, "BITBROWSER_API_KEY": "local-bit-key",
                               "WORKER_CLAIM_WAIT_SECONDS": "10"})
    assert {key: values[key] for key in timers} == {**timers, "WORKER_CLAIM_WAIT_SECONDS": "10"}


def test_configure_asks_an_unconfigured_install_to_select_a_provider(tmp_path):
    state = tmp_path / "state"
    state.mkdir()

    with pytest.raises(ValueError) as caught:
        configure(state, {**CREDENTIALS})

    assert "Select a managed provider" in str(caught.value)
    assert not (state / ".env").exists()


def test_configure_fails_instead_of_prompting_for_a_missing_provider_key(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    path = state / ".env"
    path.write_text("SAU_PROVIDERS=bitbrowser,adspower\nBITBROWSER_API_KEY=local-bit-key\n",
     encoding="utf-8")
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ValueError) as caught:
        configure(state, {**CREDENTIALS})

    assert "ADSPOWER_API_KEY" in str(caught.value)
    assert str(path) in str(caught.value)
    assert path.read_text(encoding="utf-8") == before


def test_configure_accepts_an_explicit_dev_alias_without_a_provider_key(tmp_path):
    from sau_worker.worker import Settings

    state = tmp_path / "state"
    state.mkdir()
    (state / ".env").write_text("SAU_DEV_CHROME_ALIASES=field-tiktok\n", encoding="utf-8")

    values = configure(state, {**CREDENTIALS})

    assert values["SAU_PROVIDERS"] == ""
    assert list(Settings.from_env(values).dev_aliases) == ["field-tiktok"]


def test_apply_settings_prefers_the_process_environment_and_never_writes(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    path = state / ".env"
    path.write_text("SAU_CLIENT_SECRET=from-file\nSAU_GIT_SSH_KEY=only-file\n",
     encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(os, "environ", {"SAU_CLIENT_SECRET": "injected"})

    apply_settings(tmp_path)

    assert os.environ["SAU_CLIENT_SECRET"] == "injected"
    assert os.environ["SAU_GIT_SSH_KEY"] == "only-file"
    assert path.read_text(encoding="utf-8") == before


def test_env_example_lists_every_desktop_config_key():
    example = Path(__file__).resolve().parents[2] / ".env.example"
    keys = set()
    for line in example.read_text(encoding="utf-8").splitlines():
        line = line.strip().lstrip("#").strip()
        if "=" in line:
            keys.add(line.split("=",1)[0].strip())

    assert CONFIG_KEYS <= keys
    assert keys - CONFIG_KEYS == {"SAU_HOME"}
