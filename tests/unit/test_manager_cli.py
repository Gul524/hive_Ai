"""Tests for the hive manager and hive mcp-serve commands (fakes only)."""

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

import argparse
import io

from rich.console import Console

from hive.agents.subagent import SubagentJob
from hive.cli.app import _parser, main
from hive.cli.manager import handle
from hive.manager.loop import ManagerReply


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


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIVE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HIVE_SECRET_BACKEND", "file")


def parse(*argv: str) -> argparse.Namespace:
    return _parser().parse_args(list(argv))


def run_handle(args: argparse.Namespace, mgr: Manager | None = None, **kwargs: Any) -> tuple[int, str]:
    buffer = io.StringIO()
    console = Console(file=buffer, width=200)
    paths = mgr.ctx.paths if mgr else kwargs.pop("paths")
    code = handle(args, HiveConfig(), paths, paths, console, manager=mgr, **kwargs)
    return code, buffer.getvalue()


def test_manager_help_runs() -> None:
    for argv in (["manager", "--help"], ["mcp-serve", "--help"]):
        with pytest.raises(SystemExit) as info:
            main(argv)
        assert info.value.code == 0


def test_manager_ask_prints_reply_and_json(tmp_path: Path) -> None:
    mgr = make_manager(tmp_path, make_pool(FakeProvider("api", [reply("Hi there"), reply("Again")])))
    code, out = run_handle(parse("manager", "ask", "hello"), mgr)
    assert code == 0 and "Hi there" in out
    code, out = run_handle(parse("manager", "ask", "hello", "--json"), mgr)
    data = json.loads(out)
    assert set(data) == set(ManagerReply.model_fields) and data["text"] == "Again"


def test_manager_ask_error_exit_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    failing = FakeProvider("api", [ProviderUnavailable("api", "auth", "x")])
    mgr = make_manager(tmp_path, make_pool(failing))
    monkeypatch.setattr("hive.cli.manager.build_manager", lambda *a, **k: mgr)
    assert main(["manager", "ask", "hi"]) == 1
    err = capsys.readouterr().err
    assert "Error:" in err and "api=auth" in err


def test_manager_chat_repl_with_input_fn(tmp_path: Path) -> None:
    provider = FakeProvider("api", [reply("Salam ji")])
    mgr = make_manager(tmp_path, make_pool(provider))
    inputs = iter(["salam", "", "/reset", "/exit"])
    code, out = run_handle(parse("manager", "chat"), mgr, input_fn=lambda prompt: next(inputs))
    assert code == 0 and "Hive> Salam ji" in out and "Conversation reset." in out
    assert len(provider.requests) == 1

    def eof_input(prompt: str) -> str:
        raise EOFError

    code, _ = run_handle(parse("manager", "chat"), mgr, input_fn=eof_input)
    assert code == 0


def test_reply_printed_verbatim(tmp_path: Path) -> None:
    mgr = make_manager(tmp_path, make_pool(FakeProvider("api", [reply("[bold]x[/bold]")])))
    _, out = run_handle(parse("manager", "ask", "hi"), mgr)
    assert "[bold]x[/bold]" in out


def test_manager_reset_and_jobs_commands(tmp_path: Path) -> None:
    mgr = make_manager(tmp_path, make_pool(FakeProvider("api", [reply("ok")])))
    run_handle(parse("manager", "ask", "hi"), mgr)
    _, out = run_handle(parse("manager", "reset"), mgr)
    assert "(2 turns removed)" in out
    _, out = run_handle(parse("manager", "jobs"), mgr)
    assert "No sub-agent jobs." in out
    job = SubagentJob(kind="research", task="look into it", created_at=datetime.now(UTC))
    SubagentJobStore(mgr.ctx.paths.database_file).add(job)
    _, out = run_handle(parse("manager", "jobs"), mgr)
    assert job.job_id[:8] in out and "queued" in out


def test_run_job_command_exit_codes(tmp_path: Path) -> None:
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")

    class FakeRuntime:
        def __init__(self, status: str | None) -> None:
            self.status = status

        async def run_jobs(self, ids: Sequence[str]) -> list[SubagentJob | None]:
            if self.status is None:
                return [None]
            return [SubagentJob(kind="generic", task="t", status=self.status,  # type: ignore[arg-type]
                                created_at=T0)]

    args = parse("manager", "run-job", "a" * 32)
    for status, expected in (("done", 0), ("failed", 1), (None, 0)):
        code, out = run_handle(args, paths=paths, runtime=FakeRuntime(status))
        assert code == expected and out == ""


def test_mcp_serve_command_uses_given_streams(tmp_path: Path) -> None:
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    buffer = io.StringIO()
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    code, out = run_handle(parse("mcp-serve"), paths=paths, stdin=io.StringIO(ping), stdout=buffer)
    assert code == 0 and out == ""
    lines = buffer.getvalue().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["result"] == {}
