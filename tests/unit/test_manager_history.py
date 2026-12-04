"""Tests for the pure history helpers."""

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

from hive.manager.history import (build_messages, needs_summary, render_summary_input,
                                  resumable_session, select_window, split_for_summary)
from hive.manager.prompt import SUMMARY_PREFIX
from hive.manager.store import Conversation, Turn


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


def turn(i: int, role: str, content: str = "x", provider: str | None = None) -> Turn:
    return Turn(turn_id=i, role=role, content=content, provider=provider, created_at=T0)  # type: ignore[arg-type]


def ten_turns() -> list[Turn]:
    return [turn(i + 1, "user" if i % 2 == 0 else "assistant") for i in range(10)]


def test_select_window_limits_and_starts_with_user() -> None:
    window = select_window(ten_turns(), max_turns=5, max_chars=1000)
    assert [t.turn_id for t in window] == [7, 8, 9, 10]
    assert window[0].role == "user"
    small = select_window(ten_turns(), max_turns=10, max_chars=3)
    assert len(small) < 3 and all(t.turn_id > 7 for t in small)


def test_needs_summary_thresholds() -> None:
    turns = ten_turns()
    assert needs_summary(turns, max_turns=9, max_chars=1000) is True
    assert needs_summary(turns, max_turns=10, max_chars=1000) is False
    assert needs_summary(turns, max_turns=10, max_chars=9) is True


def test_split_for_summary_keeps_recent_starting_with_user() -> None:
    turns = ten_turns()
    old, recent = split_for_summary(turns, 3)
    assert recent[0].role == "user" and len(recent) == 2
    assert len(old) + len(recent) == 10
    assert split_for_summary(turns[:3], 3) == ([], turns[:3])


def test_render_summary_input_format() -> None:
    old = [turn(1, "user", "hi"), turn(2, "assistant", "y" * 3000)]
    text = render_summary_input("", old)
    assert text.startswith("New part of the conversation:\nUser: hi\nHive: ")
    assert text.endswith("y" * 2000) and "y" * 2001 not in text
    with_prev = render_summary_input("older", old)
    assert with_prev.startswith("Previous summary:\nolder\n\nNew part of the conversation:\n")


def test_build_messages_order_and_roles() -> None:
    window = [turn(1, "user", "q"), turn(2, "assistant", "a")]
    messages = build_messages("SYS", "sum", window, "now")
    assert [m.role for m in messages] == ["system", "system", "user", "assistant", "user"]
    assert messages[1].content == SUMMARY_PREFIX + "sum"
    assert messages[-1].content == "now"
    plain = build_messages("SYS", "", window, "now")
    assert [m.role for m in plain] == ["system", "user", "assistant", "user"]


def test_resumable_session_rules() -> None:
    def conv(session: str | None, provider: str | None) -> Conversation:
        return Conversation(name="main", cli_session_id=session, session_provider=provider,
                            created_at=T0, updated_at=T0)  # type: ignore[arg-type]

    turns = [turn(1, "user"), turn(2, "assistant", provider="cli")]
    assert resumable_session(conv("s1", "cli"), turns) == "s1"
    assert resumable_session(conv("s1", "cli"), []) == "s1"
    assert resumable_session(conv("s1", "cli"), [turn(1, "user"),
                                                 turn(2, "assistant", provider="api")]) is None
    assert resumable_session(conv(None, None), turns) is None
