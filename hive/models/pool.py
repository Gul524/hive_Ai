"""`ProviderPool`: ordered fallback over chat providers with cooldowns and privacy checks."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Callable, Collection, Literal, Mapping, Sequence

from hive.core.errors import (AllProvidersFailed, PrivacyBlocked, ProviderError,
                              ProviderUnavailable)
from hive.models.chat import ChatProvider, ChatRequest, ChatResult
from hive.models.cooldown import CooldownStore

CooldownReason = ("rate_limit", "usage_limit")
BrokenReason = ("auth", "not_installed", "not_configured")
MAX_COOLDOWN_SECONDS = 86400

StateName = Literal["ready", "cooldown", "broken", "disconnected", "missing", "unused"]

logger = logging.getLogger("hive.providers")


@dataclass(frozen=True)
class ProviderState:
    name: str
    kind: str | None
    state: StateName
    reason: str | None
    cooldown_until: float | None
    private_allowed: bool
    supports_tools: bool | None


class ProviderPool:
    def __init__(self, providers: Mapping[str, ChatProvider], *, order: Sequence[str],
                 allowed_private: Collection[str], disconnected: Collection[str] = (),
                 cooldowns: CooldownStore | None = None,
                 rate_limit_cooldown: float = 60, usage_limit_cooldown: float = 3600,
                 max_concurrent: int = 2, clock: Callable[[], float] = time.time) -> None:
        self._providers: dict[str, ChatProvider] = dict(providers)
        self._order: list[str] = list(order)
        self._allowed_private: frozenset[str] = frozenset(allowed_private)
        self._disconnected: set[str] = set(disconnected)
        self._broken: dict[str, str] = {}
        self._cooldowns = cooldowns if cooldowns is not None else CooldownStore(None)
        self._rate_limit_cooldown = rate_limit_cooldown
        self._usage_limit_cooldown = usage_limit_cooldown
        self._max_concurrent = max_concurrent
        self._slots: asyncio.Semaphore | None = None
        self._clock = clock
        self.last_errors: dict[str, ProviderError] = {}

    @property
    def order(self) -> list[str]:
        return list(self._order)

    def provider(self, name: str) -> ChatProvider | None:
        return self._providers.get(name)

    def connect(self, provider: ChatProvider) -> None:
        name = provider.name
        self._providers[name] = provider
        self._disconnected.discard(name)
        self._broken.pop(name, None)
        self._cooldowns.clear(name)
        if name not in self._order:
            self._order.append(name)

    def disconnect(self, name: str) -> bool:
        if name not in self._providers:
            return False
        del self._providers[name]
        self._disconnected.add(name)
        return True

    def set_order(self, order: Sequence[str]) -> None:
        if len(set(order)) != len(order):
            raise ValueError("duplicate provider")
        self._order = list(order)

    def set_allowed_private(self, names: Collection[str]) -> None:
        self._allowed_private = frozenset(names)

    def states(self) -> list[ProviderState]:
        now = self._clock()
        result: list[ProviderState] = []

        def build(name: str, in_order: bool) -> ProviderState:
            provider = self._providers.get(name)
            allowed = name in self._allowed_private
            kind = provider.kind if provider else None
            tools = provider.supports_tools if provider else None
            until: float | None = None
            reason: str | None = None
            if provider is None:
                state: StateName = "disconnected" if name in self._disconnected else "missing"
            elif not in_order:
                state = "unused"
            elif name in self._broken:
                state, reason = "broken", self._broken[name]
            else:
                cooldown = self._cooldowns.get(name, now=now)
                if cooldown is not None:
                    state, reason, until = "cooldown", cooldown.reason, cooldown.until
                else:
                    state = "ready"
            return ProviderState(name, kind, state, reason, until, allowed, tools)

        for name in self._order:
            result.append(build(name, True))
        for name in sorted(n for n in self._providers if n not in self._order):
            result.append(build(name, False))
        return result

    def _semaphore(self) -> asyncio.Semaphore:
        if self._slots is None:
            self._slots = asyncio.Semaphore(self._max_concurrent)
        return self._slots

    def _skip_reason(self, name: str, request: ChatRequest, ignore_cooldown: bool) -> str | None:
        provider = self._providers.get(name)
        if provider is None:
            return "disconnected" if name in self._disconnected else "missing"
        if request.private and name not in self._allowed_private:
            return "private_blocked"
        if request.tools and not provider.supports_tools:
            return "tools_unsupported"
        if not ignore_cooldown:
            if name in self._broken:
                return self._broken[name]
            if self._cooldowns.get(name, now=self._clock()) is not None:
                return "cooldown"
        return None

    async def chat(self, request: ChatRequest, *, only: str | None = None,
                   ignore_cooldown: bool = False,
                   order: Sequence[str] | None = None) -> ChatResult:
        names = [only] if only else list(order if order is not None else self._order)
        if request.private and not any(n in self._allowed_private for n in names):
            raise PrivacyBlocked(
                "pool", "private_blocked",
                "Private request blocked: no provider in the order is allowed in "
                "privacy.allowed_private_providers")
        attempts: list[tuple[str, str]] = []
        for name in names:
            skip = self._skip_reason(name, request, ignore_cooldown)
            if skip is not None:
                attempts.append((name, skip))
                continue
            provider = self._providers[name]
            started = self._clock()
            try:
                async with self._semaphore():
                    result = await provider.chat(request)
            except ProviderUnavailable as exc:
                self.last_errors[name] = exc
                logger.warning("provider_failed",
                               extra={"details": {"provider": name, "reason": exc.reason}})
                if exc.reason in CooldownReason:
                    default = (self._usage_limit_cooldown if exc.reason == "usage_limit"
                               else self._rate_limit_cooldown)
                    seconds = exc.retry_after or default
                    seconds = min(max(seconds, 1), MAX_COOLDOWN_SECONDS)
                    self._cooldowns.set(name, self._clock() + seconds, exc.reason)
                elif exc.reason in BrokenReason:
                    self._broken[name] = exc.reason
                attempts.append((name, exc.reason))
                continue
            except ProviderError as exc:
                self.last_errors[name] = exc
                logger.warning("provider_failed",
                               extra={"details": {"provider": name, "reason": exc.reason}})
                attempts.append((name, exc.reason))
                continue
            self._broken.pop(name, None)
            self.last_errors.pop(name, None)
            if ignore_cooldown:
                self._cooldowns.clear(name)
            logger.info("provider_call", extra={"details": {
                "provider": name, "model": result.model,
                "duration_ms": int((self._clock() - started) * 1000),
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens, "private": request.private}})
            return result.model_copy(update={"provider": name})
        raise AllProvidersFailed(attempts)
