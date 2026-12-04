"""Validated edits of `providers.entries` in config.yaml."""

from __future__ import annotations

import copy
import re
from typing import Any, Mapping

from pydantic import ValidationError

from hive.config.schema import HiveConfig, ManagerConfig, ProviderEntryConfig, ProvidersConfig
from hive.core.errors import SettingsError
from hive.settings.keys import set_path
from hive.settings.store import SettingsFile, format_validation_error

NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def set_provider_entry(settings: SettingsFile, name: str, updates: Mapping[str, Any], *,
                       add_to_order: bool = True) -> ProviderEntryConfig:
    if not NAME_PATTERN.match(name):
        raise SettingsError(f"Invalid provider name '{name}'")
    data = settings.read_raw()
    candidate = copy.deepcopy(data)
    providers = candidate.setdefault("providers", {})
    manager = candidate.setdefault("manager", {})
    if not isinstance(providers, dict) or not isinstance(manager, dict):
        raise SettingsError("Invalid providers or manager section in config")
    if "entries" not in providers:
        providers["entries"] = ProvidersConfig().model_dump(
            mode="json", exclude_none=True)["entries"]
    if "provider_order" not in manager:
        manager["provider_order"] = list(ManagerConfig().provider_order)
    entries = providers["entries"]
    order = manager["provider_order"]
    if not isinstance(entries, dict) or not isinstance(order, list):
        raise SettingsError("Invalid providers.entries or manager.provider_order in config")
    entry = dict(entries.get(name) or {})
    for key, value in updates.items():
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value
    entries[name] = entry
    if add_to_order and name not in order:
        order.append(name)
    try:
        validated = HiveConfig.model_validate(candidate)
    except ValidationError as exc:
        raise SettingsError(f"Invalid provider {name}: {format_validation_error(exc)}") from exc
    had_entries = isinstance(data.get("providers"), dict) and "entries" in data["providers"]
    dumped = {n: e.model_dump(mode="json", exclude_none=True)
              for n, e in validated.providers.entries.items()}
    if had_entries:
        set_path(data, ("providers", "entries", name), dumped[name])
    else:
        set_path(data, ("providers", "entries"), dumped)
    set_path(data, ("manager", "provider_order"), list(validated.manager.provider_order))
    settings.write_raw(data)
    return validated.providers.entries[name]


def set_provider_enabled(settings: SettingsFile, name: str, enabled: bool) -> ProviderEntryConfig:
    known = settings.effective().providers.entries
    if name not in known:
        raise SettingsError(f"Unknown provider '{name}'. Known: {', '.join(sorted(known))}")
    return set_provider_entry(settings, name, {"enabled": enabled}, add_to_order=enabled)
