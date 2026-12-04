"""Tests for the `order=` override of ProviderPool.chat."""

from __future__ import annotations

import asyncio

import pytest

from hive.core.errors import PrivacyBlocked, ProviderUnavailable
from hive.models.chat import (ChatMessage, ChatProvider, ChatRequest, ChatResult,
                              ProviderStatus)
from hive.models.cooldown import CooldownStore
from hive.models.pool import ProviderPool


class Fake(ChatProvider):
    kind = "fake"
    supports_tools = True

    def __init__(self, name: str, *script: ChatResult | Exception) -> None:
        self.name = name
        self.script = list(script)
        self.calls = 0

    async def chat(self, request: ChatRequest) -> ChatResult:
        self.calls += 1
        item = self.script.pop(0) if self.script else ChatResult(text=self.name, provider=self.name)
        if isinstance(item, Exception):
            raise item
        return item

    async def check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, kind=self.kind, ok=True, detail="ok")


def request(private: bool = False) -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content="hi")], private=private)


def test_order_override_changes_try_order_and_shares_state() -> None:
    a = Fake("a")
    b = Fake("b", ProviderUnavailable("b", "rate_limit", "slow down"))
    pool = ProviderPool({"a": a, "b": b}, order=["a", "b"], allowed_private=["a", "b"],
                        cooldowns=CooldownStore(None))
    result = asyncio.run(pool.chat(request(), order=["b", "a"]))
    assert b.calls == 1 and result.provider == "a"
    result = asyncio.run(pool.chat(request()))
    assert result.provider == "a" and b.calls == 1        # b cools down for normal calls too


def test_order_override_respects_privacy() -> None:
    pool = ProviderPool({"a": Fake("a"), "b": Fake("b")}, order=["a", "b"],
                        allowed_private=["a"], cooldowns=CooldownStore(None))
    with pytest.raises(PrivacyBlocked):
        asyncio.run(pool.chat(request(private=True), order=["b"]))
