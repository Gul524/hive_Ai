"""Read, validate and atomically write config.yaml for `hive settings`."""

from __future__ import annotations

import copy
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from hive.config.schema import HiveConfig
from hive.core.errors import SettingsError
from hive.observability.logger import redact
from hive.settings.keys import (get_path, leaf_keys, parse_value, remove_path, resolve_key,
                               set_path)


def format_validation_error(exc: ValidationError) -> str:
    text = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
    return redact(text)


class SettingsFile:
    def __init__(self, path: Path) -> None:
        self.path = path

    def read_raw(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as stream:
                data = yaml.safe_load(stream)
        except (OSError, yaml.YAMLError) as exc:
            raise SettingsError(f"Cannot read {self.path}: {exc}") from exc
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise SettingsError(f"Config must be a YAML mapping: {self.path}")
        return data

    def write_raw(self, data: dict[str, Any]) -> None:
        temp_name: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False,
                                  allow_unicode=True)
            with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent, prefix=".config-",
                    suffix=".tmp", delete=False) as handle:
                temp_name = handle.name
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_name, 0o600)
            os.replace(temp_name, self.path)
        except OSError as exc:
            if temp_name is not None and os.path.exists(temp_name):
                try:
                    os.remove(temp_name)
                except OSError:
                    pass
            raise SettingsError(f"Cannot write {self.path}: {exc}") from exc

    def effective(self) -> HiveConfig:
        try:
            return HiveConfig.model_validate(self.read_raw())
        except ValidationError as exc:
            raise SettingsError(format_validation_error(exc)) from exc

    def get(self, key: str) -> Any:
        resolved = resolve_key(key)
        return get_path(self.effective().model_dump(mode="json"), resolved.parts)

    def set(self, key: str, raw_value: str) -> Any:
        resolved = resolve_key(key)
        if resolved.is_section:
            prefix = f"{resolved.dotted}."
            first = next((k for k in leaf_keys() if k.startswith(prefix)), resolved.dotted)
            raise SettingsError(
                f"'{key}' is a section; set its fields one by one, e.g. {first}")
        if redact(raw_value) != raw_value:
            raise SettingsError(
                "Value looks like a secret. Store it with: hive settings secret set NAME")
        data = self.read_raw()
        candidate = copy.deepcopy(data)
        set_path(candidate, resolved.parts, parse_value(raw_value))
        try:
            validated = HiveConfig.model_validate(candidate)
        except ValidationError as exc:
            raise SettingsError(
                f"Invalid value for {resolved.dotted}: {format_validation_error(exc)}") from exc
        normalized = get_path(validated.model_dump(mode="json"), resolved.parts)
        set_path(data, resolved.parts, normalized)
        self.write_raw(data)
        return normalized

    def unset(self, key: str) -> bool:
        resolved = resolve_key(key)
        data = self.read_raw()
        if remove_path(data, resolved.parts):
            self.write_raw(data)
            return True
        return False
