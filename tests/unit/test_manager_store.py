"""Tests for ConversationStore."""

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

import sqlite3
import stat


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


def make_store(tmp_path: Path) -> ConversationStore:
    return ConversationStore(tmp_path / "d" / "hive.db", clock=FakeClock(T0))


def test_store_creates_tables_and_conversation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    db = tmp_path / "d" / "hive.db"
    with sqlite3.connect(db) as connection:
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
    assert {"manager_conversations", "manager_turns"} <= tables
    conv = store.get("main")
    assert conv.name == "main" and conv.summary == "" and conv.cli_session_id is None
    assert stat.S_IMODE(db.stat().st_mode) == 0o600


def test_add_exchange_and_turns_after(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_exchange("main", "u1", "a1", "api")
    ids = store.add_exchange("main", "u2", "a2", "cli")
    turns = store.turns_after("main", 0)
    assert [t.role for t in turns] == ["user", "assistant", "user", "assistant"]
    assert [t.turn_id for t in turns] == sorted(t.turn_id for t in turns)
    assert [t.provider for t in turns] == ["api", "api", "cli", "cli"]
    assert ids == (turns[2].turn_id, turns[3].turn_id)
    assert [t.content for t in store.turns_after("main", turns[1].turn_id)] == ["u2", "a2"]


def test_session_set_and_clear(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_session("main", "s1", "cli")
    conv = store.get("main")
    assert (conv.cli_session_id, conv.session_provider) == ("s1", "cli")
    store.set_session("main", None, None)
    conv = store.get("main")
    assert conv.cli_session_id is None and conv.session_provider is None


def test_summary_set_and_cut(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_summary("main", "s" * 5000, 7)
    conv = store.get("main")
    assert len(conv.summary) == 4000 and conv.summary_upto == 7


def test_reset_only_touches_one_conversation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_exchange("main", "u", "a", "api")
    store.add_exchange("other", "u", "a", "api")
    assert store.reset("main") == 2
    assert store.turns_after("main", 0) == []
    assert len(store.turns_after("other", 0)) == 2


def test_store_survives_reopen(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_exchange("main", "u", "a", "cli")
    store.set_session("main", "s1", "cli")
    store.set_summary("main", "sum", 1)
    again = make_store(tmp_path)
    conv = again.get("main")
    assert (conv.cli_session_id, conv.summary, conv.summary_upto) == ("s1", "sum", 1)
    assert len(again.turns_after("main", 0)) == 2


def test_conversation_name_validation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    for name in ("Main", "", "a b", "a" * 41):
        with pytest.raises(ManagerError):
            store.get(name)


def test_long_texts_are_cut(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_exchange("main", "u" * 9000, "r" * 25000, "api")
    turns = store.turns_after("main", 0)
    assert (len(turns[0].content), len(turns[1].content)) == (8000, 20000)
