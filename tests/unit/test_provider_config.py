"""Tests for provider config, presets, the factory and provider_settings."""

from __future__ import annotations

import dataclasses
import stat
import typing
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from hive.config import load_config
from hive.config.schema import HiveConfig, PresetName, ProviderEntryConfig, ProvidersConfig
from hive.core.errors import SettingsError
from hive.models.factory import build_pool
from hive.models.openai_compatible_provider import OpenAICompatibleProvider
from hive.models.presets import PRESETS, ProviderPreset
from hive.models.provider_settings import set_provider_entry
from hive.paths import HivePaths
from hive.settings.secrets import FileSecretStore
from hive.settings.store import SettingsFile


def test_providers_config_defaults() -> None:
    config = ProvidersConfig()
    assert set(config.entries) == {"claude_cli", "gemini_free"}
    assert config.entries["claude_cli"].kind == "claude_cli"
    assert config.entries["gemini_free"].preset == "gemini"
    assert config.rate_limit_cooldown_seconds == 60
    assert config.usage_limit_cooldown_seconds == 3600


def test_provider_entry_validation() -> None:
    with pytest.raises(ValidationError):
        ProviderEntryConfig(kind="claude_cli", base_url="https://x.example")
    with pytest.raises(ValidationError):
        ProviderEntryConfig(kind="openai_compatible")
    with pytest.raises(ValidationError):
        ProviderEntryConfig(kind="openai_compatible", preset="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ProvidersConfig.model_validate({"entries": {"Bad Name": {"kind": "claude_cli"}}})


def test_preset_names_match_schema() -> None:
    assert set(typing.get_args(PresetName)) == set(PRESETS)


def test_presets_are_https_data_without_limits() -> None:
    assert all(p.base_url.startswith("https://") for p in PRESETS.values())
    assert {f.name for f in dataclasses.fields(ProviderPreset)} == {
        "name", "base_url", "default_model", "example_models", "free_tier", "key_url", "notes",
        "extra_headers"}


def test_build_pool_resolves_preset_secret_model_and_disabled(tmp_path: Path) -> None:
    config = HiveConfig.model_validate({"providers": {"entries": {
        "gemini_free": {"kind": "openai_compatible", "preset": "gemini"},
        "claude_cli": {"kind": "claude_cli", "enabled": False}}}})
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    pool = build_pool(config, paths, secret_store=FileSecretStore(paths.config_dir))
    provider = pool.provider("gemini_free")
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.base_url == PRESETS["gemini"].base_url
    assert provider.model == "gemini-2.5-flash"
    assert provider.secret_name == "gemini.api_key"
    states = {s.name: s.state for s in pool.states()}
    assert states == {"claude_cli": "disconnected", "gemini_free": "ready"}
    assert not paths.state_dir.exists()


def test_config_example_has_providers_section() -> None:
    config = load_config(Path("config.example.yaml"))
    assert set(config.providers.entries) == {"claude_cli", "gemini_free"}


def test_set_provider_entry_seeds_defaults_and_validates(tmp_path: Path) -> None:
    settings = SettingsFile(tmp_path / "cfg" / "config.yaml")
    settings.write_raw({})
    entry = set_provider_entry(settings, "groq", {"kind": "openai_compatible", "preset": "groq"})
    assert entry.preset == "groq"
    data = yaml.safe_load(settings.path.read_text())
    assert set(data["providers"]["entries"]) == {"claude_cli", "gemini_free", "groq"}
    assert data["manager"]["provider_order"] == ["claude_cli", "gemini_free", "groq"]
    assert stat.S_IMODE(settings.path.stat().st_mode) == 0o600
    before = settings.path.read_bytes()
    with pytest.raises(SettingsError):
        set_provider_entry(settings, "claude_cli", {"base_url": "https://x.example"})
    assert settings.path.read_bytes() == before
    with pytest.raises(SettingsError):
        set_provider_entry(settings, "Bad Name", {"kind": "claude_cli"})
