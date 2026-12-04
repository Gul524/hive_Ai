"""Tests for propose_plan: only pending approvals are created, nothing executes."""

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
import subprocess

from hive.core.approvals import ApprovalStore
from hive.core.checkpoint import TaskStore
from hive.core.models import TaskPhase
from hive.execution.command_plan import PlanStore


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


def forbid_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("nothing may execute")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)


def count_rows(db: Path, table: str) -> int:
    with sqlite3.connect(db) as connection:
        try:
            return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        except sqlite3.OperationalError:
            return 0


def propose(ctx: ToolContext, action: dict[str, Any]) -> dict[str, Any]:
    return build_registry().call("propose_plan", {"summary": "do it", "action": action}, ctx)


def test_propose_plan_creates_pending_approvals_only(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_execution(monkeypatch)
    ctx = make_ctx(tmp_path)
    out = propose(ctx, {"kind": "refresh_packages"})
    assert out["status"] == "awaiting_approval"
    db = ctx.paths.database_file
    pending = {a.approval_id for a in ApprovalStore(db).list(pending_only=True)}
    assert out["approval_ids"] and set(out["approval_ids"]) <= pending
    task = TaskStore(db).get(out["task_id"])
    assert task.agent_id == "manager" and task.phase == TaskPhase.WAIT_APPROVAL
    assert PlanStore(db).get(out["plan_id"]).plan_id == out["plan_id"]
    assert f"hive run {out['plan_id']}" in out["user_instructions"]


def test_propose_plan_requires_fedora(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_execution(monkeypatch)
    ctx = make_ctx(tmp_path, distro=lambda: "ubuntu")
    out = propose(ctx, {"kind": "refresh_packages"})
    assert out["error"]["code"] == "unsupported"
    assert count_rows(ctx.paths.database_file, "tasks") == 0


def test_propose_plan_missing_parameters_creates_nothing(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_execution(monkeypatch)
    ctx = make_ctx(tmp_path)
    assert propose(ctx, {"kind": "install_package"})["error"]["code"] == "invalid"
    bad = propose(ctx, {"kind": "install_package", "package": "bad;rm -rf /"})
    assert bad["error"]["code"] == "invalid"
    assert count_rows(ctx.paths.database_file, "tasks") == 0
    assert count_rows(ctx.paths.database_file, "approvals") == 0


def test_propose_plan_rejects_unknown_action_kind(tmp_path: Path) -> None:
    out = propose(make_ctx(tmp_path), {"kind": "format_disk"})
    assert out["error"]["code"] == "invalid"
