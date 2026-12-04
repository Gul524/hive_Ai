"""Tests for the MCP config file and the Claude CLI MCP wiring (fake runner only)."""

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

import stat
from typing import Mapping

from hive.manager.mcp_config import mcp_tool_names, write_mcp_config
from hive.models.claude_cli_provider import ClaudeCliProvider
from hive.models.factory import build_pool
from hive.models.openai_compatible_provider import OpenAICompatibleProvider
from hive.models.process import ProcessResult, ProcessRunner
from hive.settings.secrets import SecretStore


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


OK_STREAM = "\n".join([
    '{"type":"system","subtype":"init","session_id":"sess-1","model":"claude-test"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Hello"}]},'
    '"session_id":"sess-1"}',
    '{"type":"result","subtype":"success","is_error":false,"result":"Hello",'
    '"session_id":"sess-1","usage":{"input_tokens":1,"output_tokens":1}}',
])


class FakeRunner(ProcessRunner):
    def __init__(self, *results: ProcessResult) -> None:
        self.queue = list(results)
        self.calls: list[list[str]] = []

    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult:
        self.calls.append(list(argv))
        return self.queue.pop(0)


class FakeSecrets(SecretStore):
    backend_name = "fake"

    def get(self, name: str) -> str | None:
        return None

    def set(self, name: str, value: str) -> None:
        pass

    def delete(self, name: str) -> bool:
        return False

    def names(self) -> list[str]:
        return []

    def healthcheck(self) -> str:
        return "ok"


def provider(tmp_path: Path, runner: FakeRunner, **kwargs: Any) -> ClaudeCliProvider:
    return ClaudeCliProvider(workdir=tmp_path / "work", runner=runner,
                             environ={"PATH": "/bin"},
                             resolve_command=lambda c: "/fake/claude", **kwargs)


def tool_request() -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content="hi")],
                       tools=build_registry().specs()[:2])


def test_write_mcp_config_content_and_mode(tmp_path: Path) -> None:
    base = HivePaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "x", state_dir=tmp_path / "y")
    paths = HivePaths(config_dir=tmp_path / "cfg2", data_dir=tmp_path / "data",
                      state_dir=tmp_path / "state")
    path = write_mcp_config(base, paths, python="/x/python")
    assert path == paths.state_dir / "claude_cli" / "hive_mcp.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"mcpServers": {"hive": {
        "type": "stdio", "command": "/x/python", "args": ["-m", "hive", "mcp-serve"],
        "env": {"HIVE_CONFIG_DIR": str(base.config_dir), "HIVE_DATA_DIR": str(paths.data_dir),
                "HIVE_STATE_DIR": str(paths.state_dir)}}}}
    assert [p.name for p in path.parent.iterdir()] == ["hive_mcp.json"]


def test_mcp_tool_names_prefix() -> None:
    names = mcp_tool_names(build_registry())
    assert names[0] == "mcp__hive__get_snapshot" and len(names) == 14


def test_claude_argv_with_mcp_config(tmp_path: Path) -> None:
    config = tmp_path / "m.json"
    prov = provider(tmp_path, FakeRunner(), mcp_config=config,
                    allowed_tools=["mcp__hive__a", "mcp__hive__b"])
    argv = prov.build_argv("/fake/claude", tool_request(), "SYS")
    start = argv.index("--strict-mcp-config")
    assert argv[start:start + 6] == ["--strict-mcp-config", "--mcp-config", str(config),
                                     "--allowedTools", "mcp__hive__a,mcp__hive__b",
                                     "--disable-slash-commands"]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert prov.supports_tools is True


def test_claude_cli_accepts_tools_when_mcp_configured(tmp_path: Path) -> None:
    runner = FakeRunner(ProcessResult(0, OK_STREAM, ""))
    prov = provider(tmp_path, runner, mcp_config=tmp_path / "m.json")
    result = asyncio.run(prov.chat(tool_request()))
    assert result.tool_calls == [] and result.text == "Hello"


def test_claude_cli_without_mcp_still_rejects_tools(tmp_path: Path) -> None:
    runner = FakeRunner()
    prov = provider(tmp_path, runner)
    with pytest.raises(ProviderRequestError) as info:
        asyncio.run(prov.chat(tool_request()))
    assert info.value.reason == "tools_unsupported" and runner.calls == []
    assert prov.supports_tools is False


def test_build_pool_passes_mcp_config_only_to_claude(tmp_path: Path) -> None:
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    path = tmp_path / "m.json"
    pool = build_pool(HiveConfig(), paths, secret_store=FakeSecrets(), mcp_config=path,
                      allowed_tools=["mcp__hive__x"])
    claude = pool.provider("claude_cli")
    assert claude.mcp_config == path and claude.allowed_tools == ("mcp__hive__x",)
    assert isinstance(pool.provider("gemini_free"), OpenAICompatibleProvider)
    plain = build_pool(HiveConfig(), paths, secret_store=FakeSecrets())
    assert plain.provider("claude_cli").mcp_config is None
