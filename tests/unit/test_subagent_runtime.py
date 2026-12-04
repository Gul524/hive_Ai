"""Tests for the minimal sub-agent runtime, jobs and dispatcher."""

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

from hive.agents.jobs import ProcessLauncher
from hive.agents.registry import AgentRegistry, AgentStatus
from hive.agents.runtime import MAX_RESULT_CHARS, SubagentRuntime
from hive.agents.scheduler import LockStore, Scheduler
from hive.agents.subagent import (BASE, SUBAGENT_PROMPTS, LlmSubagent, Subagent,
                                  SubagentContext, SubagentJob, SubagentOutput,
                                  default_subagents)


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


class FakeSubagent(Subagent):
    kind = "generic"

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.running = 0
        self.peak = 0

    async def run(self, job: SubagentJob, ctx: SubagentContext) -> SubagentOutput:
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
        return SubagentOutput(text="fake done", provider="fake")


class Env:
    def __init__(self, tmp_path: Path, pool: ProviderPool, *, order: Sequence[str] = ("cheap",),
                 subagents: dict[str, Subagent] | None = None, timeout: float = 30,
                 queue_wait: float = 0, max_slots: int = 3,
                 scheduler: Scheduler | None = None) -> None:
        self.db = tmp_path / "d" / "hive.db"
        self.store = SubagentJobStore(self.db)
        self.locks = LockStore(self.db)
        self.agents = AgentRegistry(self.db)
        self.sleeps: list[float] = []

        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self.runtime = SubagentRuntime(
            self.store, pool, subagents=subagents or default_subagents(), order=order,
            locks=self.locks, agents=self.agents, scheduler=scheduler or Scheduler(),
            max_slots=max_slots, timeout_seconds=timeout, queue_wait_seconds=queue_wait,
            workspace_root=tmp_path / "ws", clock=FakeClock(T0), sleep=sleep, poll_seconds=2.0)

    def add(self, kind: str = "research", task: str = "do it", private: bool = False) -> SubagentJob:
        job = SubagentJob(kind=kind, task=task, private=private, created_at=T0)  # type: ignore[arg-type]
        self.store.add(job)
        return job

    def lock_rows(self) -> int:
        with sqlite3.connect(self.db) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM agent_locks").fetchone()[0])


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_spawn_records_queued_job_and_launches(tmp_path: Path) -> None:
    launcher = FakeLauncher()
    ctx = make_ctx(tmp_path, launcher=launcher)
    job = ctx.jobs.spawn("Summarize X", kind="research", private=True)
    stored = SubagentJobStore(ctx.paths.database_file).get(job.job_id)
    assert stored.status == "queued" and stored.private is True
    assert launcher.ids == [job.job_id]
    out = build_registry().call("spawn_subagent", {"task": "Other"}, ctx)
    assert out["ok"] is True and out["status"] == "queued" and len(out["job_id"]) == 32


def test_spawn_validation(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    for task, kind in (("", "generic"), ("x" * 4001, "generic"),
                       ("token=abcd1234efgh", "generic"), ("fine", "music")):
        with pytest.raises(ManagerError) as info:
            ctx.jobs.spawn(task, kind=kind, private=False)
        assert info.value.code == "invalid" and "abcd1234efgh" not in str(info.value)


def test_spawn_limit_busy(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    jobs = SubagentDispatcher(SubagentJobStore(ctx.paths.database_file), FakeLauncher(),
                              max_pending=2, stale_after_seconds=1020, clock=FakeClock(T0))
    jobs.spawn("one", kind="generic", private=False)
    jobs.spawn("two", kind="generic", private=False)
    with pytest.raises(ManagerError) as info:
        jobs.spawn("three", kind="generic", private=False)
    assert info.value.code == "busy"


def test_launch_failure_marks_job_failed(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path, launcher=FakeLauncher(fail=True))
    with pytest.raises(ManagerError) as info:
        ctx.jobs.spawn("task", kind="generic", private=False)
    assert info.value.code == "launch_failed"
    [job] = SubagentJobStore(ctx.paths.database_file).list()
    assert job.status == "failed" and job.error == "could not start the sub-agent worker"


def test_run_job_success_stores_result_agent_and_releases_slot(tmp_path: Path) -> None:
    cheap = FakeProvider("cheap", [reply("result text")])
    env = Env(tmp_path, make_pool(cheap))
    job = env.add(private=True)
    done = run(env.runtime.run_job(job.job_id))
    assert done.status == "done" and done.result == "result text" and done.provider == "cheap"
    request = cheap.requests[0]
    assert request.messages[0].content == SUBAGENT_PROMPTS["research"] and request.private is True
    assert env.agents.get(done.agent_id).status == AgentStatus.IDLE
    assert env.lock_rows() == 0
    assert env.store.get(job.job_id).status == "done"


def test_run_job_uses_subagent_order_and_privacy(tmp_path: Path) -> None:
    cheap = FakeProvider("cheap", [])
    private = FakeProvider("cli", [reply("private answer")], kind="claude_cli")
    env = Env(tmp_path, make_pool(cheap, private, allowed_private=("cli",)),
              order=("cheap", "cli"))
    job = env.add(private=True)
    done = run(env.runtime.run_job(job.job_id))
    assert done.status == "done" and done.provider == "cli" and cheap.requests == []


def test_run_job_failure_and_timeout(tmp_path: Path) -> None:
    cheap = FakeProvider("cheap", [ProviderUnavailable("cheap", "rate_limit", "slow")])
    env = Env(tmp_path, make_pool(cheap))
    failed = run(env.runtime.run_job(env.add().job_id))
    assert failed.status == "failed" and "cheap" in failed.error
    assert env.agents.get(failed.agent_id).status == AgentStatus.FAILED
    slow = Env(tmp_path / "t", make_pool(cheap), subagents={"generic": FakeSubagent(1.0)},
               timeout=0.05)
    timed = run(slow.runtime.run_job(slow.add("generic").job_id))
    assert timed.status == "failed" and timed.error == "timed out after 0.05s"
    assert slow.agents.get(timed.agent_id).status == AgentStatus.FAILED
    assert slow.lock_rows() == 0 and env.lock_rows() == 0


def test_run_job_claims_once(tmp_path: Path) -> None:
    cheap = FakeProvider("cheap", [reply("once")])
    env = Env(tmp_path, make_pool(cheap))
    job = env.add()
    assert run(env.runtime.run_job(job.job_id)).status == "done"
    assert run(env.runtime.run_job(job.job_id)) is None
    assert len(cheap.requests) == 1


def test_scheduler_bounds_parallel_jobs(tmp_path: Path) -> None:
    fake = FakeSubagent(0.01)
    env = Env(tmp_path, make_pool(FakeProvider("cheap", [])), subagents={"generic": fake},
              max_slots=4, scheduler=Scheduler(max_active=2, max_executing=2))
    ids = [env.add("generic").job_id for _ in range(4)]
    results = run(env.runtime.run_jobs(ids))
    assert fake.peak <= 2
    assert [r.status for r in results] == ["done"] * 4


def test_slot_wait_then_give_up(tmp_path: Path) -> None:
    env = Env(tmp_path, make_pool(FakeProvider("cheap", [])), max_slots=1, queue_wait=4)
    env.locks.acquire("subagent-slot-0", agent_id="other", task_id="t", ttl_seconds=600)
    result = run(env.runtime.run_job(env.add().job_id))
    assert result.status == "failed" and result.error == "no free sub-agent slot after 4s"
    assert env.sleeps == [2.0, 2.0]


def test_reap_stale_jobs(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    store = SubagentJobStore(ctx.paths.database_file)
    old = T0 - timedelta(seconds=2000)
    running = SubagentJob(kind="generic", task="a", status="running", created_at=old,
                          started_at=old)
    queued = SubagentJob(kind="generic", task="b", created_at=old)
    fresh = SubagentJob(kind="generic", task="c", created_at=T0)
    for job in (running, queued, fresh):
        store.add(job)
    for job in (running, queued):
        got = ctx.jobs.get(job.job_id)
        assert got.status == "failed" and got.error.startswith("interrupted:")
    assert ctx.jobs.get(fresh.job_id).status == "queued"


def test_result_truncated_to_cap(tmp_path: Path) -> None:
    cheap = FakeProvider("cheap", [reply("r" * 25000)])
    env = Env(tmp_path, make_pool(cheap))
    done = run(env.runtime.run_job(env.add().job_id))
    assert len(done.result) == MAX_RESULT_CHARS + len("\n…[truncated]")


def test_get_subagent_result_tool(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    job = ctx.jobs.spawn("t" * 300, kind="coding", private=False)
    registry = build_registry()
    out = registry.call("get_subagent_result", {"job_id": job.job_id}, ctx)
    assert set(out["job"]) == {"job_id", "kind", "status", "private", "task", "provider",
                               "result", "error", "created_at", "started_at", "finished_at"}
    assert len(out["job"]["task"]) == 200
    assert registry.call("get_subagent_result", {"job_id": "xyz"}, ctx)["error"]["code"] == "invalid"
    assert registry.call("get_subagent_result", {"job_id": "0" * 32},
                         ctx)["error"]["code"] == "not_found"


def test_process_launcher_argv_and_env(tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> None:
        calls.append((argv, kwargs))

    base = HivePaths(config_dir=tmp_path / "bc", data_dir=tmp_path / "bd", state_dir=tmp_path / "bs")
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    ProcessLauncher(base, paths, python="/x/py", popen=fake_popen,
                    environ={"PATH": "/bin"}).launch("abc")
    argv, kwargs = calls[0]
    assert argv == ["/x/py", "-m", "hive", "manager", "run-job", "abc"]
    assert kwargs["start_new_session"] is True
    for key in ("stdin", "stdout", "stderr"):
        assert kwargs[key] == subprocess.DEVNULL
    assert kwargs["env"] == {"PATH": "/bin", "HIVE_CONFIG_DIR": str(base.config_dir),
                             "HIVE_DATA_DIR": str(paths.data_dir),
                             "HIVE_STATE_DIR": str(paths.state_dir)}


def test_default_subagents_kinds() -> None:
    agents = default_subagents()
    assert set(agents) == {"research", "coding", "generic"}
    for agent in agents.values():
        assert isinstance(agent, LlmSubagent) and agent.system_prompt.startswith(BASE)
    with pytest.raises(TypeError):
        Subagent()  # type: ignore[abstract]
