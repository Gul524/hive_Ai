"""Tests for the manager loop with fake providers."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import pytest

from hive.agents.jobs import JobLauncher, SubagentDispatcher, SubagentJobStore
from hive.config.schema import HiveConfig
from hive.core.errors import (AllProvidersFailed, ManagerError, PrivacyBlocked,
                              ProviderRequestError, ProviderUnavailable, StateError)
from hive.manager.loop import Manager
from hive.manager.registry import ToolContext
from hive.manager.store import ConversationStore
from hive.manager.tools import build_registry
from hive.models.chat import (ChatMessage, ChatProvider, ChatRequest, ChatResult,
                              ProviderStatus, ToolCall)
from hive.models.cooldown import CooldownStore
from hive.models.pool import ProviderPool
from hive.observability.audit import AuditLog
from hive.paths import HivePaths
from hive.register.service import RegisterService
from hive.register.store import RegisterStore

from hive.manager.loop import STOPPED_TEXT
from hive.manager.prompt import SUMMARY_PREFIX, SUMMARY_SYSTEM_PROMPT
from hive.register.models import ItemFilter


UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)
SNAP = "Now: Sat 2026-12-05 14:30 Asia/Karachi (UTC+05:00)"


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeProvider(ChatProvider):
    def __init__(self, name: str, script: list[ChatResult | Exception], *,
                 kind: str = "openai_compatible", supports_tools: bool = True) -> None:
        self.name, self.kind, self.supports_tools = name, kind, supports_tools
        self.script = list(script)
        self.requests: list[ChatRequest] = []

    async def chat(self, request: ChatRequest) -> ChatResult:
        self.requests.append(request)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, kind=self.kind, ok=True, detail="fake")


def reply(text: str = "", *, calls: Sequence[tuple[str, dict]] = (),
          session_id: str | None = None, provider: str = "x") -> ChatResult:
    return ChatResult(text=text, provider=provider, session_id=session_id,
                      tool_calls=[ToolCall(id=f"c{i}", name=n, arguments=a)
                                  for i, (n, a) in enumerate(calls)])


def make_pool(*providers: FakeProvider, order: Sequence[str] | None = None,
              allowed_private: Sequence[str] = ("cli", "api", "cheap")) -> ProviderPool:
    return ProviderPool({p.name: p for p in providers},
                        order=list(order or [p.name for p in providers]),
                        allowed_private=allowed_private, cooldowns=CooldownStore(None))


class FakeLauncher(JobLauncher):
    def __init__(self, fail: bool = False) -> None:
        self.ids: list[str] = []
        self.fail = fail

    def launch(self, job_id: str) -> None:
        if self.fail:
            raise OSError("boom")
        self.ids.append(job_id)


def make_ctx(tmp_path: Path, *, config: HiveConfig | None = None, snapshot=lambda: SNAP,
             distro=lambda: "fedora", launcher: JobLauncher | None = None) -> ToolContext:
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    db = paths.database_file
    register = RegisterService(RegisterStore(db), tz=KHI, clock=FakeClock(T0))
    jobs = SubagentDispatcher(SubagentJobStore(db), launcher or FakeLauncher(), max_pending=10,
                              stale_after_seconds=1020, clock=FakeClock(T0))
    return ToolContext(config=config or HiveConfig(), paths=paths, register=register, jobs=jobs,
                       snapshot=snapshot, distro=distro, audit=AuditLog(tmp_path / "audit.jsonl"))


def make_manager(tmp_path: Path, pool: ProviderPool, *,
                 subagent_order: Sequence[str] | None = None, snapshot=lambda: SNAP,
                 **manager_cfg: object) -> Manager:
    config = HiveConfig(manager={"provider_order": pool.order, **manager_cfg},
                        subagents={"provider_order": list(subagent_order or pool.order)})
    ctx = make_ctx(tmp_path, config=config, snapshot=snapshot)
    return Manager(pool=pool, registry=build_registry(), ctx=ctx,
                   store=ConversationStore(ctx.paths.database_file, clock=FakeClock(T0)),
                   config=config, system_prompt="SYSTEM")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def cli(script: list[ChatResult | Exception]) -> FakeProvider:
    return FakeProvider("cli", script, kind="claude_cli")


def api(script: list[ChatResult | Exception]) -> FakeProvider:
    return FakeProvider("api", script)


def test_plain_reply_sends_context_and_persists(tmp_path: Path) -> None:
    provider = api([reply("Salam!")])
    mgr = make_manager(tmp_path, make_pool(provider))
    out = run(mgr.ask("mujhe batao aaj kya hai"))
    request = provider.requests[0]
    assert len(request.tools) == 15 and request.private is True and request.session_id is None
    last = request.messages[-1].content
    assert last.startswith("[Hive context") and SNAP in last
    assert "Reply language: Roman Urdu" in last
    turns = mgr.store.turns_after("main", 0)
    assert turns[0].content == "mujhe batao aaj kya hai" and turns[1].content == "Salam!"
    assert out.finish_reason == "reply" and out.steps == 1 and out.text == "Salam!"
    assert out.provider == "api" and out.conversation == "main"


def test_tool_call_loop_executes_tools_and_feeds_untrusted_results(tmp_path: Path) -> None:
    provider = api([reply(calls=[("register_add", {"kind": "todo", "title": "Buy milk"})]),
                    reply("Done, saved.")])
    mgr = make_manager(tmp_path, make_pool(provider))
    out = run(mgr.ask("add milk"))
    second = provider.requests[1].messages
    assistant = [m for m in second if m.role == "assistant"]
    assert assistant and assistant[0].tool_calls[0].name == "register_add"
    tool = [m for m in second if m.role == "tool"]
    assert tool[0].content.startswith('<hive_tool_result tool="register_add" '
                                      'trust="untrusted_data">')
    items = mgr.ctx.register.list(ItemFilter())
    assert [i.title for i in items] == ["Buy milk"]
    assert out.tools_used == ["register_add"] and out.steps == 2
    assert len(mgr.store.turns_after("main", 0)) == 2


def test_max_steps_cap(tmp_path: Path) -> None:
    provider = api([reply(calls=[("get_snapshot", {})]) for _ in range(5)])
    mgr = make_manager(tmp_path, make_pool(provider), max_tool_steps=3)
    out = run(mgr.ask("loop"))
    assert len(provider.requests) == 3
    assert out.finish_reason == "max_steps" and out.text == STOPPED_TEXT.format(n=3)


def test_ask_user_ends_turn(tmp_path: Path) -> None:
    provider = api([reply("Hmm.", calls=[("ask_user", {"question": "Kab?",
                                                       "options": ["Aaj", "Kal"]})])])
    mgr = make_manager(tmp_path, make_pool(provider))
    out = run(mgr.ask("remind me"))
    assert len(provider.requests) == 1
    assert out.text == "Hmm.\n\nKab?\n1. Aaj\n2. Kal"
    assert out.asked_user is True and out.finish_reason == "ask_user"


def test_too_many_calls_in_one_step(tmp_path: Path) -> None:
    provider = api([reply(calls=[("get_snapshot", {})] * 9), reply("ok")])
    mgr = make_manager(tmp_path, make_pool(provider))
    out = run(mgr.ask("many"))
    tools = [m for m in provider.requests[1].messages if m.role == "tool"]
    assert len(tools) == 9 and "too_many_calls" in tools[8].content
    assert len(out.tools_used) == 8


def test_provider_is_sticky_within_a_turn(tmp_path: Path) -> None:
    first = api([reply(calls=[("get_snapshot", {})]),
                 ProviderUnavailable("api", "rate_limit", "x")])
    second = FakeProvider("cheap", [])
    mgr = make_manager(tmp_path, make_pool(first, second))
    with pytest.raises(AllProvidersFailed):
        run(mgr.ask("hi"))
    assert second.requests == []
    assert mgr.store.turns_after("main", 0) == []


def test_cli_session_saved_and_resumed(tmp_path: Path) -> None:
    provider = cli([reply("ok", session_id="s1"), reply("ok", session_id="s1")])
    mgr = make_manager(tmp_path, make_pool(provider))
    run(mgr.ask("one"))
    run(mgr.ask("two"))
    assert provider.requests[0].session_id is None and provider.requests[1].session_id == "s1"
    conv = mgr.store.get("main")
    assert (conv.cli_session_id, conv.session_provider) == ("s1", "cli")


def test_session_dropped_after_api_fallback(tmp_path: Path) -> None:
    first = cli([reply("one", session_id="s1")])
    run(make_manager(tmp_path, make_pool(first)).ask("a"))
    down = cli([ProviderUnavailable("cli", "usage_limit", "x")])
    fallback = api([reply("from api")])
    mgr = make_manager(tmp_path, make_pool(down, fallback))
    run(mgr.ask("b"))
    assert down.requests[0].session_id == "s1"
    assert mgr.store.get("main").cli_session_id is None
    again = cli([reply("back", session_id="s2")])
    run(make_manager(tmp_path, make_pool(again)).ask("c"))
    assert again.requests[0].session_id is None


def test_session_not_found_retries_once_without_session(tmp_path: Path) -> None:
    provider = cli([ProviderRequestError("cli", "session_not_found", "x"),
                    reply("hi", session_id="s2")])
    mgr = make_manager(tmp_path, make_pool(provider))
    mgr.store.add_exchange("main", "u", "a", "cli")
    mgr.store.set_session("main", "s1", "cli")
    out = run(mgr.ask("hello"))
    assert [r.session_id for r in provider.requests] == ["s1", None]
    assert out.text == "hi" and mgr.store.get("main").cli_session_id == "s2"


def test_private_flag_reaches_pool(tmp_path: Path) -> None:
    provider = api([reply("ok")])
    mgr = make_manager(tmp_path, make_pool(provider), private=False)
    run(mgr.ask("hi"))
    assert provider.requests[0].private is False
    blocked = make_manager(tmp_path / "b", make_pool(api([]), allowed_private=()), private=True)
    with pytest.raises(PrivacyBlocked):
        run(blocked.ask("hi"))


def test_rolling_summary_is_made_cheap_first(tmp_path: Path) -> None:
    main = api([reply(f"r{i}") for i in range(5)])
    cheap = FakeProvider("cheap", [reply("SUMMARY")])
    mgr = make_manager(tmp_path, make_pool(main, cheap, order=["api", "cheap"]),
                       subagent_order=["cheap", "api"], history_max_turns=6,
                       history_keep_turns=2)
    for i in range(4):
        run(mgr.ask(f"q{i}"))
    assert cheap.requests[0].messages[0].content == SUMMARY_SYSTEM_PROMPT
    conv = mgr.store.get("main")
    assert conv.summary == "SUMMARY"
    run(mgr.ask("q4"))
    messages = main.requests[4].messages
    assert messages[1].content == SUMMARY_PREFIX + "SUMMARY"
    kept = [m.content for m in messages[2:-1]]
    assert kept == ["q3", "r3"]
    remaining = mgr.store.turns_after("main", conv.summary_upto)
    assert [t.content for t in remaining][:2] == ["q3", "r3"]


def test_summary_failure_does_not_fail_turn(tmp_path: Path) -> None:
    main = api([reply(f"r{i}") for i in range(4)])
    cheap = FakeProvider("cheap", [ProviderUnavailable("cheap", "rate_limit", "x")])
    mgr = make_manager(tmp_path, make_pool(main, cheap, order=["api"]),
                       subagent_order=["cheap"], history_max_turns=6, history_keep_turns=2)
    for i in range(4):
        out = run(mgr.ask(f"q{i}"))
    assert out.text == "r3" and mgr.store.get("main").summary == ""


def test_history_resumes_after_restart(tmp_path: Path) -> None:
    first = api([reply("a1"), reply("a2")])
    mgr_a = make_manager(tmp_path, make_pool(first))
    run(mgr_a.ask("q1"))
    run(mgr_a.ask("q2"))
    second = api([reply("a3")])
    run(make_manager(tmp_path, make_pool(second)).ask("q3"))
    contents = [m.content for m in second.requests[0].messages[1:-1]]
    assert contents == ["q1", "a1", "q2", "a2"]


def test_snapshot_failure_uses_unavailable(tmp_path: Path) -> None:
    def broken() -> str:
        raise StateError("x")

    provider = api([reply("ok")])
    mgr = make_manager(tmp_path, make_pool(provider), snapshot=broken)
    out = run(mgr.ask("hi"))
    assert "Situation: unavailable" in provider.requests[0].messages[-1].content
    assert out.text == "ok"


def test_rejects_empty_and_too_long_message(tmp_path: Path) -> None:
    provider = api([])
    mgr = make_manager(tmp_path, make_pool(provider))
    for text in ("   ", "x" * 8001):
        with pytest.raises(ManagerError):
            run(mgr.ask(text))
    assert provider.requests == []
