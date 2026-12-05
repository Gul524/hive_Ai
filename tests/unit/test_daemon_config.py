"""Tests for the daemon and awareness config fields (M12)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from hive.config.loader import load_config
from hive.config.schema import HiveConfig
from hive.core.errors import SettingsError
from hive.settings.store import SettingsFile


def test_daemon_config_defaults() -> None:
    d = HiveConfig().daemon
    assert (d.tick_seconds, d.restart_seconds, d.backoff_max_seconds, d.cleanup_minutes,
            d.model_timeout_seconds, d.max_reminders_per_tick) == (30, 10, 900, 10, 90, 20)
    a = HiveConfig().awareness
    assert a.daily_brief_enabled is True and a.brief_use_model is True
    assert a.quiet_hours is None and a.approval_nag_minutes == 60


def test_quiet_hours_validation() -> None:
    for ok in ("22:30-07:00", "09:00-17:00"):
        assert HiveConfig(awareness={"quiet_hours": ok}).awareness.quiet_hours == ok
    for bad in ("22:30-22:30", "24:00-07:00", "22:30", "9:00-17:00"):
        with pytest.raises(ValidationError):
            HiveConfig(awareness={"quiet_hours": bad})
    for ticks in (4, 301):
        with pytest.raises(ValidationError):
            HiveConfig(daemon={"tick_seconds": ticks})
    with pytest.raises(ValidationError):
        HiveConfig(daemon={"unknown_key": 1})


def test_config_example_has_daemon_sections() -> None:
    config = load_config(Path("config.example.yaml"))
    assert config.daemon == HiveConfig().daemon
    assert config.awareness == HiveConfig().awareness


def test_daemon_settings_keys_settable(tmp_path: Path) -> None:
    store = SettingsFile(tmp_path / "config.yaml")
    assert store.set("daemon.tick_seconds", "60") == 60
    assert store.set("awareness.quiet_hours", "22:00-07:00") == "22:00-07:00"
    assert store.set("awareness.quiet_hours", "null") is None
    with pytest.raises(SettingsError):
        store.set("daemon.tick_seconds", "1")
