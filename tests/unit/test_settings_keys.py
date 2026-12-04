"""Tests for dotted setting keys and the new config sections."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hive.config.schema import AwarenessConfig, HiveConfig, ManagerConfig, PrivacyConfig
from hive.core.errors import SettingsError
from hive.settings.keys import (format_value, parse_value, remove_path, resolve_key,
                                set_path)


def test_resolve_key_leaf_and_section() -> None:
    leaf = resolve_key("awareness.daily_brief_time")
    assert leaf.parts == ("awareness", "daily_brief_time")
    assert not leaf.is_section
    assert leaf.dotted == "awareness.daily_brief_time"
    assert resolve_key("awareness").is_section


def test_resolve_key_unknown_segment_lists_valid_children() -> None:
    with pytest.raises(SettingsError) as info:
        resolve_key("awareness.nope")
    assert "daily_brief_time" in str(info.value)
    assert "notify_channels" in str(info.value)


def test_resolve_key_rejects_empty_segments() -> None:
    for key in ("", "a..b", ".core"):
        with pytest.raises(SettingsError):
            resolve_key(key)


def test_resolve_key_rejects_path_below_leaf() -> None:
    with pytest.raises(SettingsError, match="is a value, not a section"):
        resolve_key("core.language.x")


def test_parse_value_variants() -> None:
    assert parse_value("5") == "5"
    assert parse_value("true") == "true"
    assert parse_value("null") is None
    assert parse_value("10:30") == "10:30"
    assert parse_value("[desktop, chat]") == ["desktop", "chat"]
    assert parse_value('{"a": 1}') == {"a": 1}
    with pytest.raises(SettingsError):
        parse_value("[unclosed")


def test_format_value_variants() -> None:
    assert format_value(None) == "null"
    assert format_value(True) == "true"
    assert format_value(False) == "false"
    assert format_value(["desktop", "chat"]) == '["desktop", "chat"]'
    assert format_value({"a": 1, "b": 2}) == "a: 1\nb: 2"
    assert format_value(5) == "5"


def test_set_path_and_remove_path_prune_empty_parents() -> None:
    data: dict = {"keep": 1}
    set_path(data, ("a", "b", "c"), 7)
    assert data == {"keep": 1, "a": {"b": {"c": 7}}}
    assert remove_path(data, ("a", "b", "c")) is True
    assert data == {"keep": 1}
    assert remove_path(data, ("a", "b", "c")) is False
    data["x"] = 3
    with pytest.raises(SettingsError, match="not a mapping"):
        set_path(data, ("x", "y"), 1)


def test_new_section_defaults() -> None:
    config = HiveConfig()
    assert config.awareness.daily_brief_time == "08:00"
    assert config.awareness.notify_channels == ["desktop", "chat"]
    assert config.manager.provider_order == ["claude_cli", "gemini_free"]
    assert config.privacy.allowed_private_providers == ["claude_cli"]


def test_daily_brief_time_validation() -> None:
    assert AwarenessConfig(daily_brief_time="00:00").daily_brief_time == "00:00"
    assert AwarenessConfig(daily_brief_time="23:59").daily_brief_time == "23:59"
    for bad in ("24:00", "8:00", "ab:cd"):
        with pytest.raises(ValidationError):
            AwarenessConfig(daily_brief_time=bad)
    assert AwarenessConfig(daily_brief_time=630).daily_brief_time == "10:30"


def test_notify_channels_rejects_unknown_and_duplicates() -> None:
    with pytest.raises(ValidationError):
        AwarenessConfig(notify_channels=["pager"])
    with pytest.raises(ValidationError, match="duplicate channel"):
        AwarenessConfig(notify_channels=["desktop", "desktop"])
    assert AwarenessConfig(notify_channels=[]).notify_channels == []


def test_provider_lists_validate_names_and_duplicates() -> None:
    with pytest.raises(ValidationError):
        ManagerConfig(provider_order=["Bad Name"])
    with pytest.raises(ValidationError, match="duplicate provider"):
        ManagerConfig(provider_order=["a", "a"])
    with pytest.raises(ValidationError):
        ManagerConfig(provider_order=[])
    with pytest.raises(ValidationError):
        PrivacyConfig(allowed_private_providers=["Bad Name"])
    with pytest.raises(ValidationError, match="duplicate provider"):
        PrivacyConfig(allowed_private_providers=["a", "a"])
    assert PrivacyConfig(allowed_private_providers=[]).allowed_private_providers == []
