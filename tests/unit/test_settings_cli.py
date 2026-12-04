"""Tests for `hive settings` through main()."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

from hive.cli.app import main


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HIVE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HIVE_SECRET_BACKEND", "file")
    return tmp_path / "config"


def test_cli_settings_set_get_unset(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["settings", "set", "awareness.daily_brief_time", "07:30"]) == 0
    assert "awareness.daily_brief_time = 07:30" in capsys.readouterr().out
    assert main(["settings", "get", "awareness.daily_brief_time"]) == 0
    assert capsys.readouterr().out.strip() == "07:30"
    assert main(["settings", "unset", "awareness.daily_brief_time"]) == 0
    assert "reset to default: 08:00" in capsys.readouterr().out
    assert main(["settings", "get", "awareness.daily_brief_time"]) == 0
    assert capsys.readouterr().out.strip() == "08:00"
    assert main(["settings", "unset", "awareness.daily_brief_time"]) == 0
    assert "was not set; default: 08:00" in capsys.readouterr().out


def test_cli_settings_get_list_prints_exact_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["settings", "get", "awareness.notify_channels"]) == 0
    assert capsys.readouterr().out.strip() == '["desktop", "chat"]'
    assert main(["settings", "show", "awareness"]) == 0
    assert "daily_brief_time" in capsys.readouterr().out


def test_cli_settings_show_keys_lists_new_keys(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["settings", "show", "--keys"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "manager.provider_order" in lines
    assert "awareness.daily_brief_time" in lines


def test_cli_settings_invalid_value_exit_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["settings", "set", "multi_agent.max_active_agents", "0"]) == 1
    assert "Invalid value for multi_agent.max_active_agents" in capsys.readouterr().err


def test_cli_settings_works_when_config_invalid(isolated: Path) -> None:
    isolated.mkdir(parents=True)
    (isolated / "config.yaml").write_text("retry:\n  max_retries: 3\n")
    assert main(["config-check"]) == 1
    assert main(["settings", "set", "retry.max_retries", "1"]) == 0
    assert main(["config-check"]) == 0


def test_cli_secret_set_from_stdin_is_never_printed(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    secret = "topsecretvalue123"
    monkeypatch.setattr(sys, "stdin", io.StringIO(secret + "\n"))
    assert main(["settings", "secret", "set", "gemini.api_key", "--stdin"]) == 0
    outputs = [capsys.readouterr()]
    assert "Stored secret gemini.api_key in file: ********" in outputs[0].out
    assert main(["settings", "secret", "list-names"]) == 0
    listing = capsys.readouterr()
    outputs.append(listing)
    assert "gemini.api_key" in listing.out
    assert main(["settings", "show"]) == 0
    outputs.append(capsys.readouterr())
    assert "Secrets (file): gemini.api_key" in outputs[-1].out
    for captured in outputs:
        assert secret not in captured.out + captured.err
    config_file = isolated / "config.yaml"
    assert not config_file.exists() or secret not in config_file.read_text()


def test_cli_secret_delete_missing_exit_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["settings", "secret", "delete", "nope.key"]) == 1
    assert "No secret named nope.key" in capsys.readouterr().err


def test_cli_settings_test_ok_with_file_backend_warning(
        capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["settings", "test"]) == 0
    out = capsys.readouterr().out
    assert "OK   config" in out
    assert "OK   secrets" in out
    assert "WARN" in out


def test_cli_settings_test_fails_on_invalid_config(
        isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    isolated.mkdir(parents=True)
    (isolated / "config.yaml").write_text("retry:\n  max_retries: 3\n")
    assert main(["settings", "test"]) == 1
    assert "FAIL config" in capsys.readouterr().out
