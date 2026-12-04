"""Persistent provider cooldowns (a hint, not critical state)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from hive.settings.secrets import _write_private_json

logger = logging.getLogger("hive.providers")


@dataclass(frozen=True)
class Cooldown:
    until: float          # epoch seconds
    reason: str


class CooldownStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._data: dict[str, Cooldown] | None = None

    def _load(self) -> dict[str, Cooldown]:
        if self._data is not None:
            return self._data
        data: dict[str, Cooldown] = {}
        if self._path is not None and self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("wrong shape")
                for name, item in raw.items():
                    until, reason = item["until"], item["reason"]
                    if isinstance(until, bool) or not isinstance(until, (int, float)) \
                            or not isinstance(reason, str):
                        raise ValueError("wrong shape")
                    data[str(name)] = Cooldown(float(until), reason)
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("cooldown_file_unreadable")
                data = {}
        self._data = data
        return data

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {name: {"until": c.until, "reason": c.reason}
                   for name, c in self._load().items()}
        _write_private_json(self._path, payload)

    def get(self, name: str, *, now: float) -> Cooldown | None:
        cooldown = self._load().get(name)
        if cooldown is None or cooldown.until <= now:
            return None
        return cooldown

    def set(self, name: str, until: float, reason: str) -> None:
        self._load()[name] = Cooldown(until, reason)
        self._save()

    def clear(self, name: str) -> None:
        if self._load().pop(name, None) is not None:
            self._save()

    def active(self, *, now: float) -> dict[str, Cooldown]:
        return {n: c for n, c in self._load().items() if c.until > now}
