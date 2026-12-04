"""Tests for ProviderPool and CooldownStore with fake providers."""

from __future__ import annotations

import asyncio
import logging
import stat
from pathlib import Path

import pytest

from hive.core.errors import AllProvidersFailed, PrivacyBlocked, ProviderError, ProviderUnavailable
from hive.models.chat import (ChatMessage, ChatProvider, ChatRequest, ChatResult, ProviderStatus,
                              ToolSpec)
from hive.models.cooldown import CooldownStore
from hive.models.pool import MAX_COOLDOWN_SECONDS, ProviderPool


class FakeChatProvider(ChatProvider):
    kind = "fake"

    def __init__(self, name: str, *queue: ChatResult | BaseException,
                 supports_tools: bool = True) -> None:
        self.name = name
        self.supports_tools = supports_tools
        self.queue = list(queue)
        self.calls = 0

    async def chat(self, request: ChatRequest) -> ChatResult:
        self.calls += 1
        item = self.queue.pop(0) if self.queue else ChatResult(text=f"from {self.name}",
                                                               provider=self.name)
        if isinstance(item, BaseException):
            raise item
        return item

    async def check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, kind=self.kind, ok=True, detail="ok")


def req(text: str = "hi", **kwargs: object) -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content=text)], **kwargs)  # type: ignore[arg-type]


def unavailable(name: str, reason: str, retry: float | None = None) -> ProviderUnavailable:
    return ProviderUnavailable(name, reason, "fixed", retry_after=retry)


def run(pool: ProviderPool, request: ChatRequest, **kwargs: object) -> ChatResult:
    return asyncio.run(pool.chat(request, **kwargs))  # type: ignore[arg-type]


def make(providers: list[ChatProvider], now: list[float] | None = None, **kwargs: object
         ) -> ProviderPool:
    clock = now if now is not None else [1000.0]
    kwargs.setdefault("order", [p.name for p in providers])
    kwargs.setdefault("allowed_private", [])
    return ProviderPool({p.name: p for p in providers}, clock=lambda: clock[0],
                        **kwargs)  # type: ignore[arg-type]


def test_pool_uses_first_ready_provider() -> None:
    a, b = FakeChatProvider("a"), FakeChatProvider("b")
    assert run(make([a, b]), req()).text == "from a"
    assert (a.calls, b.calls) == (1, 0)


def test_pool_falls_back_and_cools_down_on_rate_limit() -> None:
    now = [1000.0]
    a = FakeChatProvider("a", unavailable("a", "rate_limit"))
    b = FakeChatProvider("b")
    pool = make([a, b], now)
    assert run(pool, req()).provider == "b"
    assert run(pool, req()).provider == "b"
    assert a.calls == 1
    assert [s.state for s in pool.states()] == ["cooldown", "ready"]
    now[0] += 61
    assert run(pool, req()).provider == "a"
    assert a.calls == 2


def test_pool_cooldown_uses_retry_after_and_clamps() -> None:
    now = [1000.0]
    a = FakeChatProvider("a", unavailable("a", "usage_limit", 600))
    pool = make([a, FakeChatProvider("b")], now)
    run(pool, req())
    assert pool.states()[0].cooldown_until == 1600.0
    pool2 = make([FakeChatProvider("a", unavailable("a", "usage_limit", 10**9)),
                  FakeChatProvider("b")], now)
    run(pool2, req())
    assert pool2.states()[0].cooldown_until == 1000.0 + MAX_COOLDOWN_SECONDS


def test_pool_auth_error_marks_broken_until_connect() -> None:
    a = FakeChatProvider("a", unavailable("a", "auth"))
    pool = make([a, FakeChatProvider("b")])
    run(pool, req())
    run(pool, req())
    assert a.calls == 1
    state = pool.states()[0]
    assert (state.state, state.reason) == ("broken", "auth")
    pool.connect(a)
    assert run(pool, req()).provider == "a"


def test_private_request_never_reaches_non_allowed_provider() -> None:
    gemini = FakeChatProvider("gemini")
    claude = FakeChatProvider("claude", unavailable("claude", "usage_limit"))
    pool = make([gemini, claude], order=["gemini", "claude"], allowed_private=["claude"])
    with pytest.raises(AllProvidersFailed) as info:
        run(pool, req(private=True))
    assert gemini.calls == 0
    assert ("gemini", "private_blocked") in info.value.attempts
    assert ("claude", "usage_limit") in info.value.attempts


def test_private_request_without_allowed_provider_raises_privacy_blocked() -> None:
    a = FakeChatProvider("a")
    pool = make([a], allowed_private=["other"])
    with pytest.raises(PrivacyBlocked) as info:
        run(pool, req(private=True))
    assert info.value.reason == "private_blocked" and a.calls == 0
    with pytest.raises(PrivacyBlocked):
        run(pool, req(private=True), only="a")
    assert a.calls == 0


def test_pool_skips_providers_without_tools_for_tool_requests() -> None:
    a = FakeChatProvider("a", supports_tools=False)
    b = FakeChatProvider("b")
    pool = make([a, b])
    assert run(pool, req(tools=[ToolSpec(name="t")])).provider == "b"
    assert a.calls == 0
    assert run(pool, req()).provider == "a"


def test_pool_runtime_disconnect_and_connect() -> None:
    a, b = FakeChatProvider("a"), FakeChatProvider("b")
    pool = make([a, b])
    assert pool.disconnect("a") is True and pool.disconnect("zzz") is False
    assert run(pool, req()).provider == "b"
    assert pool.states()[0].state == "disconnected"
    pool.connect(a)
    assert pool.order == ["a", "b"]
    assert run(pool, req()).provider == "a"


def test_pool_all_failed_lists_attempts_in_order() -> None:
    b = FakeChatProvider("b", ProviderUnavailable("b", "server_error", "HTTP 500"))
    pool = make([b], order=["a", "b"])
    with pytest.raises(AllProvidersFailed) as info:
        run(pool, req())
    assert "a=missing" in str(info.value) and "b=server_error" in str(info.value)
    assert info.value.attempts == [("a", "missing"), ("b", "server_error")]
    with pytest.raises(ProviderError):
        run(make([], order=[]), req())


def test_pool_only_with_ignore_cooldown_clears_state_on_success() -> None:
    now = [1000.0]
    a = FakeChatProvider("a", unavailable("a", "rate_limit"))
    pool = make([a, FakeChatProvider("b")], now)
    run(pool, req())
    assert pool.states()[0].state == "cooldown"
    with pytest.raises(AllProvidersFailed):
        run(pool, req(), only="a")
    assert a.calls == 1
    assert run(pool, req(), only="a", ignore_cooldown=True).provider == "a"
    assert pool.states()[0].state == "ready"
    assert "a" not in pool.last_errors


def test_pool_result_provider_is_pool_name() -> None:
    y = FakeChatProvider("y", ChatResult(text="t", provider="x"))
    assert run(make([y]), req()).provider == "y"


def test_pool_logs_metadata_not_content(caplog: pytest.LogCaptureFixture) -> None:
    a = FakeChatProvider("a", ChatResult(text="secret words reply", provider="a", model="m"))
    pool = make([a])
    with caplog.at_level(logging.INFO, logger="hive.providers"):
        run(pool, req("secret words"))
    messages = [r.getMessage() for r in caplog.records]
    assert "provider_call" in messages
    for record in caplog.records:
        assert "secret words" not in record.getMessage()
        assert "secret words" not in str(getattr(record, "details", ""))
    details = next(r.details for r in caplog.records if r.getMessage() == "provider_call")
    assert details["provider"] == "a" and details["private"] is False


def test_cooldown_store_persists_with_private_mode(tmp_path: Path,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "state" / "provider_cooldowns.json"
    first = CooldownStore(path)
    first.set("a", 2000.0, "rate_limit")
    second = CooldownStore(path)
    assert second.get("a", now=1500.0).reason == "rate_limit"  # type: ignore[union-attr]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert second.get("a", now=2000.0) is None
    assert second.active(now=1500.0).keys() == {"a"}
    second.clear("a")
    assert CooldownStore(path).active(now=0) == {}
    path.write_text("{corrupt")
    with caplog.at_level(logging.WARNING, logger="hive.providers"):
        assert CooldownStore(path).active(now=0) == {}
    assert caplog.records
