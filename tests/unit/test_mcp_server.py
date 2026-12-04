"""Tests for the hand-written Hive MCP server."""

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

import os
import subprocess
import threading

from hive.manager.mcp_server import McpServer, serve
from hive.manager.registry import ToolArgs, ToolDef, ToolRegistry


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


def make_server(tmp_path: Path) -> McpServer:
    return McpServer(build_registry(), make_ctx(tmp_path))


def rpc(server: McpServer, message: Any) -> dict[str, Any] | None:
    line = server.handle_line(message if isinstance(message, str) else json.dumps(message))
    return None if line is None else json.loads(line)


def req(id_: Any, method: str, params: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        out["params"] = params
    return out


def test_initialize_echoes_supported_version(tmp_path: Path) -> None:
    out = rpc(make_server(tmp_path), req(1, "initialize", {"protocolVersion": "2025-06-18"}))
    assert out["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in out["result"]["capabilities"]
    assert out["result"]["serverInfo"]["name"] == "hive"


def test_initialize_unknown_version_gets_newest(tmp_path: Path) -> None:
    out = rpc(make_server(tmp_path), req(1, "initialize", {"protocolVersion": "1999-01-01"}))
    assert out["result"]["protocolVersion"] == "2025-11-25"


def test_tools_list_matches_registry(tmp_path: Path) -> None:
    out = rpc(make_server(tmp_path), req(2, "tools/list"))
    tools = out["result"]["tools"]
    specs = build_registry().specs()
    assert [t["name"] for t in tools] == [s.name for s in specs] and len(tools) == 14
    assert all(t["inputSchema"] == s.parameters for t, s in zip(tools, specs))


def test_tools_call_success_and_error_flag(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    ok = rpc(server, req(3, "tools/call", {"name": "register_add",
                                           "arguments": {"kind": "todo", "title": "x"}}))
    assert ok["result"]["isError"] is False
    content = ok["result"]["content"]
    assert len(content) == 1 and content[0]["text"].startswith("<hive_tool_result")
    bad = rpc(server, req(4, "tools/call", {"name": "register_get",
                                            "arguments": {"item_id": "ffff"}}))
    assert bad["result"]["isError"] is True
    assert "not_found" in bad["result"]["content"][0]["text"]


def test_tools_call_unknown_tool_is_protocol_error(tmp_path: Path) -> None:
    out = rpc(make_server(tmp_path), req(5, "tools/call", {"name": "nope"}))
    assert out["error"] == {"code": -32602, "message": "Unknown tool: nope"}


def test_tools_call_invalid_params(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    assert rpc(server, req(6, "tools/call", {"name": "register_due",
                                             "arguments": [1]}))["error"]["code"] == -32602
    assert rpc(server, req(7, "tools/call", {"arguments": {}}))["error"]["code"] == -32602


def test_parse_error_and_invalid_requests(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    bad = rpc(server, "not json")
    assert bad["error"]["code"] == -32700 and bad["id"] is None
    assert rpc(server, "[]")["error"]["code"] == -32600
    wrong = rpc(server, {"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert wrong["error"]["code"] == -32600 and wrong["id"] == 1
    flag = rpc(server, {"jsonrpc": "2.0", "id": True, "method": "ping"})
    assert flag["error"]["code"] == -32600 and flag["id"] is None


def test_notifications_and_responses_get_no_reply(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    assert rpc(server, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert rpc(server, {"jsonrpc": "2.0", "method": "something/else"}) is None
    assert rpc(server, {"jsonrpc": "2.0", "id": 1, "result": {}}) is None


def test_unknown_method_and_ping(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    assert rpc(server, req(1, "resources/list"))["error"]["code"] == -32601
    assert rpc(server, req(2, "ping"))["result"] == {}


def test_internal_error_hides_details(tmp_path: Path) -> None:
    class NoArgs(ToolArgs):
        pass

    secret = "sk-" + "a" * 30

    def boom(ctx: ToolContext, args: Any) -> dict[str, Any]:
        raise RuntimeError(secret)

    server = McpServer(ToolRegistry([ToolDef("boom", "d", NoArgs, boom)]), make_ctx(tmp_path))
    line = server.handle_line(json.dumps(req(1, "tools/call", {"name": "boom"})))
    assert json.loads(line)["error"] == {"code": -32603, "message": "Internal error"}
    assert secret not in line


class FakeMcpClient:
    def __init__(self, to_server: Any, from_server: Any) -> None:
        self.out, self.inp = to_server, from_server

    def request(self, message: dict[str, Any]) -> dict[str, Any]:
        self.out.write(json.dumps(message) + "\n")
        self.out.flush()
        return json.loads(self.inp.readline())

    def notify(self, message: dict[str, Any]) -> None:
        self.out.write(json.dumps(message) + "\n")
        self.out.flush()


def test_serve_over_pipes_with_fake_client(tmp_path: Path) -> None:
    c2s_r, c2s_w = os.pipe()
    s2c_r, s2c_w = os.pipe()
    server_in = os.fdopen(c2s_r, "r", encoding="utf-8")
    server_out = os.fdopen(s2c_w, "w", encoding="utf-8")
    client_out = os.fdopen(c2s_w, "w", encoding="utf-8")
    client_in = os.fdopen(s2c_r, "r", encoding="utf-8")
    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(serve(server_in, server_out, make_server(tmp_path))))
    thread.start()
    client = FakeMcpClient(client_out, client_in)
    replies = [client.request(req(1, "initialize", {"protocolVersion": "2025-06-18"}))]
    client.notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
    replies.append(client.request(req(2, "tools/list")))
    replies.append(client.request(req(3, "tools/call", {
        "name": "register_add", "arguments": {"kind": "todo", "title": "pipe"}})))
    client_out.close()
    thread.join(timeout=10)
    assert not thread.is_alive() and result == [0]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert all(r["jsonrpc"] == "2.0" and "result" in r for r in replies)
    server_in.close()
    server_out.close()
    client_in.close()


def test_mcp_serve_subprocess_handshake(tmp_path: Path) -> None:
    lines = "\n".join(json.dumps(m) for m in [
        req(1, "initialize", {"protocolVersion": "2025-06-18"}), req(2, "tools/list")]) + "\n"
    env = {**os.environ, "HIVE_CONFIG_DIR": str(tmp_path / "c"),
           "HIVE_DATA_DIR": str(tmp_path / "d"), "HIVE_STATE_DIR": str(tmp_path / "s"),
           "HIVE_SECRET_BACKEND": "file"}
    done = subprocess.run([sys.executable, "-m", "hive", "mcp-serve"], input=lines,
                          capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0
    out = done.stdout.splitlines()
    assert len(out) == 2
    first, second = json.loads(out[0]), json.loads(out[1])
    assert (first["id"], second["id"]) == (1, 2)
    assert len(second["result"]["tools"]) == 14
