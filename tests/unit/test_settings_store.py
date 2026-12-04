"""Tests for SettingsFile: validated, atomic config.yaml edits."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
import yaml

from hive.config import load_config
from hive.core.errors import SettingsError
from hive.settings.store import SettingsFile


def _file(tmp_path: Path) -> SettingsFile:
    return SettingsFile(tmp_path / "cfg" / "config.yaml")


def test_set_creates_file_with_normalized_value(tmp_path: Path) -> None:
    store = _file(tmp_path)
    assert store.set("multi_agent.max_active_agents", "5") == 5
    data = yaml.safe_load(store.path.read_text())
    assert data == {"multi_agent": {"max_active_agents": 5}}
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_set_preserves_other_keys(tmp_path: Path) -> None:
    store = _file(tmp_path)
    store.write_raw({"core": {"language": "en"}, "voice": {"enabled": True}})
    store.set("awareness.daily_brief_time", "07:30")
    data = store.read_raw()
    assert data["core"] == {"language": "en"}
    assert data["voice"] == {"enabled": True}
    assert data["awareness"] == {"daily_brief_time": "07:30"}


def test_set_invalid_value_leaves_file_unchanged(tmp_path: Path) -> None:
    store = _file(tmp_path)
    store.write_raw({"core": {"language": "en"}})
    before = store.path.read_bytes()
    with pytest.raises(SettingsError) as info:
        store.set("multi_agent.max_active_agents", "0")
    assert "multi_agent.max_active_agents" in str(info.value)
    assert "Invalid value for" in str(info.value)
    assert store.path.read_bytes() == before


def test_set_section_rejected(tmp_path: Path) -> None:
    store = _file(tmp_path)
    with pytest.raises(SettingsError, match="is a section"):
        store.set("awareness", "x")
    assert not store.path.exists()


def test_set_rejects_secret_looking_value(tmp_path: Path) -> None:
    store = _file(tmp_path)
    with pytest.raises(SettingsError, match="hive settings secret set"):
        store.set("core.language", "sk-" + "a" * 24)
    assert not store.path.exists()


def test_set_list_and_time_round_trip_through_load_config(tmp_path: Path) -> None:
    store = _file(tmp_path)
    store.set("awareness.notify_channels", "[desktop]")
    store.set("awareness.daily_brief_time", "10:30")
    config = load_config(store.path)
    assert config.awareness.notify_channels == ["desktop"]
    assert config.awareness.daily_brief_time == "10:30"


def test_unset_reverts_to_default_and_prunes_section(tmp_path: Path) -> None:
    store = _file(tmp_path)
    store.set("awareness.daily_brief_time", "07:30")
    assert store.unset("awareness.daily_brief_time") is True
    assert store.read_raw() == {}
    assert store.get("awareness.daily_brief_time") == "08:00"


def test_unset_missing_key_returns_false_without_writing(tmp_path: Path) -> None:
    store = _file(tmp_path)
    assert store.unset("awareness.daily_brief_time") is False
    assert not store.path.exists()
    store.write_raw({"core": {"language": "en"}})
    before = store.path.read_bytes()
    mtime = store.path.stat().st_mtime_ns
    assert store.unset("awareness.daily_brief_time") is False
    assert store.path.read_bytes() == before
    assert store.path.stat().st_mtime_ns == mtime


def test_read_raw_rejects_non_mapping_and_bad_yaml(tmp_path: Path) -> None:
    store = _file(tmp_path)
    store.path.parent.mkdir(parents=True)
    store.path.write_text("- a\n- b\n")
    with pytest.raises(SettingsError, match="must be a YAML mapping"):
        store.read_raw()
    store.path.write_text("a: [unclosed\n")
    with pytest.raises(SettingsError, match=str(store.path)):
        store.read_raw()


def test_set_repairs_previously_invalid_file(tmp_path: Path) -> None:
    store = _file(tmp_path)
    store.write_raw({"retry": {"max_retries": 3}})
    with pytest.raises(SettingsError):
        store.effective()
    assert store.set("retry.max_retries", "1") == 1
    assert store.effective().retry.max_retries == 1


def test_write_failure_keeps_original_and_removes_temp(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _file(tmp_path)
    store.write_raw({"core": {"language": "en"}})
    before = store.path.read_bytes()

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(SettingsError, match="Cannot write"):
        store.set("core.language", "ur")
    assert store.path.read_bytes() == before
    assert list(store.path.parent.glob(".config-*.tmp")) == []
