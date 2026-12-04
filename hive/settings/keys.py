"""Dotted setting keys and value parsing/formatting (pure functions, no I/O)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import yaml
from pydantic import BaseModel

from hive.config.schema import HiveConfig
from hive.core.errors import SettingsError


@dataclass(frozen=True)
class SettingKey:
    parts: tuple[str, ...]
    is_section: bool

    @property
    def dotted(self) -> str:
        return ".".join(self.parts)


def _section_model(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def resolve_key(key: str, model: type[BaseModel] = HiveConfig) -> SettingKey:
    text = key.strip()
    segments = text.split(".")
    if not text or any(not segment for segment in segments):
        raise SettingsError(f"Invalid setting key: '{key}'")
    current: type[BaseModel] | None = model
    parent = "(top level)"
    walked: list[str] = []
    is_section = True
    for segment in segments:
        if current is None:
            raise SettingsError(f"'{'.'.join(walked)}' is a value, not a section")
        fields = current.model_fields
        if segment not in fields:
            valid = ", ".join(sorted(fields))
            raise SettingsError(
                f"Unknown setting '{'.'.join([*walked, segment])}'. "
                f"Valid keys under '{parent}': {valid}")
        walked.append(segment)
        parent = ".".join(walked)
        current = _section_model(fields[segment].annotation)
        is_section = current is not None
    return SettingKey(parts=tuple(walked), is_section=is_section)


def leaf_keys(model: type[BaseModel] = HiveConfig, prefix: str = "") -> list[str]:
    keys: list[str] = []
    for name, field in model.model_fields.items():
        dotted = f"{prefix}{name}"
        section = _section_model(field.annotation)
        if section is None:
            keys.append(dotted)
        else:
            keys.extend(leaf_keys(section, f"{dotted}."))
    return keys


def get_path(data: Mapping[str, Any], parts: Sequence[str]) -> Any:
    current: Any = data
    for part in parts:
        if not isinstance(current, Mapping) or part not in current:
            raise KeyError(".".join(parts))
        current = current[part]
    return current


def set_path(data: dict[str, Any], parts: Sequence[str], value: Any) -> None:
    current = data
    for index, part in enumerate(parts[:-1]):
        child = current.get(part)
        if child is None:
            child = current[part] = {}
        elif not isinstance(child, dict):
            prefix = ".".join(parts[: index + 1])
            raise SettingsError(
                f"Cannot set '{'.'.join(parts)}': '{prefix}' is not a mapping in config.yaml")
        current = child
    current[parts[-1]] = value


def remove_path(data: dict[str, Any], parts: Sequence[str]) -> bool:
    chain: list[dict[str, Any]] = [data]
    for part in parts[:-1]:
        child = chain[-1].get(part)
        if not isinstance(child, dict):
            return False
        chain.append(child)
    if parts[-1] not in chain[-1]:
        return False
    del chain[-1][parts[-1]]
    for index in range(len(parts) - 1, 0, -1):
        if chain[index]:
            break
        del chain[index - 1][parts[index - 1]]
    return True


def parse_value(raw: str) -> Any:
    text = raw.strip()
    if text.startswith(("[", "{")):
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError:
            raise SettingsError(f"Cannot parse value: {raw}") from None
        if not isinstance(parsed, (list, dict)):
            raise SettingsError(f"Cannot parse value: {raw}")
        return parsed
    if text.lower() in {"null", "none", "~"}:
        return None
    return raw


def format_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return json.dumps(value)
    if isinstance(value, dict):
        return yaml.safe_dump(value, sort_keys=False, default_flow_style=False).rstrip()
    return str(value)
