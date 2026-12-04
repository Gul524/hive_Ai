"""Tests for the manager and subagents configuration sections."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from hive.config import load_config
from hive.config.schema import HiveConfig


def test_manager_config_defaults() -> None:
    config = HiveConfig()
    assert config.manager.max_tool_steps == 8
    assert config.manager.private is True
    assert (config.manager.history_max_turns, config.manager.history_keep_turns,
            config.manager.history_max_chars) == (40, 12, 30000)
    assert config.manager.max_reply_tokens == 1500
    assert config.subagents.provider_order == ["gemini_free", "claude_cli"]
    assert config.subagents.timeout_seconds == 300
    assert config.subagents.queue_wait_seconds == 600
    assert config.subagents.max_pending_jobs == 10


def test_manager_config_rejects_bad_values() -> None:
    with pytest.raises(ValidationError, match="history_keep_turns must be smaller"):
        HiveConfig(manager={"history_keep_turns": 40, "history_max_turns": 40})
    for steps in (0, 31):
        with pytest.raises(ValidationError):
            HiveConfig(manager={"max_tool_steps": steps})
    with pytest.raises(ValidationError):
        HiveConfig(subagents={"provider_order": ["a", "a"]})
    with pytest.raises(ValidationError):
        HiveConfig(subagents={"nope": 1})


def test_config_example_has_new_sections() -> None:
    config = load_config(Path("config.example.yaml"))
    defaults = HiveConfig()
    assert config.manager == defaults.manager
    assert config.subagents == defaults.subagents
