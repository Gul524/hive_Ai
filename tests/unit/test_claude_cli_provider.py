"""Tests for ClaudeCliProvider with a fake process runner (the real `claude` is never run)."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Mapping, Sequence

import pytest

from hive.core.errors import ProviderRequestError, ProviderUnavailable
from hive.models.chat import ChatMessage, ChatRequest, ToolSpec
from hive.models.claude_cli_provider import ClaudeCliProvider
from hive.models.process import ProcessResult, ProcessRunner

OK_STREAM = "\n".join([
    '{"type":"system","subtype":"init","session_id":"sess-1","model":"claude-test"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Hello"}]},"session_id":"sess-1"}',
    '{"type":"result","subtype":"success","is_error":false,"result":"Hello","session_id":"sess-1",'
    '"usage":{"input_tokens":10,"output_tokens":2,"cache_read_input_tokens":5},"total_cost_usd":0.01}',
])
LIMIT_STREAM = ('{"type":"result","subtype":"success","is_error":true,'
                '"result":"Claude AI usage limit reached|1767225600","session_id":"sess-1"}')


class FakeRunner(ProcessRunner):
    def __init__(self, *results: ProcessResult | BaseException) -> None:
        self.queue = list(results)
        self.calls: list[dict[str, object]] = []

    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult:
        self.calls.append({"argv": list(argv), "stdin_text": stdin_text, "timeout": timeout,
                           "cwd": cwd, "env": env})
        item = self.queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make(tmp_path: Path, runner: FakeRunner, **kwargs: object) -> ClaudeCliProvider:
    kwargs.setdefault("environ", {"PATH": "/bin"})
    kwargs.setdefault("resolve_command", lambda c: "/fake/claude")
    return ClaudeCliProvider(workdir=tmp_path / "work", runner=runner, **kwargs)  # type: ignore[arg-type]


def user(text: str = "hi") -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content=text)])


def ok(stdout: str = OK_STREAM) -> ProcessResult:
    return ProcessResult(0, stdout, "")


def test_cli_argv_is_headless_tool_free_stream_json(tmp_path: Path) -> None:
    runner = FakeRunner(ok())
    asyncio.run(make(tmp_path, runner).chat(user("hi")))
    call = runner.calls[0]
    argv = call["argv"]
    assert argv == ["/fake/claude", "-p", "--output-format", "stream-json", "--verbose",
                    "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                    "--permission-prompts", "none"]
    assert argv[argv.index("--tools") + 1] == ""  # type: ignore[union-attr]
    assert "--bare" not in argv
    assert not any("dangerously" in part for part in argv)  # type: ignore[union-attr]
    assert "hi" not in argv
    assert call["stdin_text"] == "hi"


def test_cli_passes_model_system_prompt_and_resume(tmp_path: Path) -> None:
    runner = FakeRunner(ok())
    request = ChatRequest(
        messages=[ChatMessage(role="system", content="Be brief"),
                  ChatMessage(role="user", content="q")],
        model="opus-x", session_id="sess-9")
    asyncio.run(make(tmp_path, runner, model="default-m").chat(request))
    argv = runner.calls[0]["argv"]
    assert argv[argv.index("--model") + 1] == "opus-x"  # type: ignore[index,union-attr]
    assert argv[argv.index("--system-prompt") + 1] == "Be brief"  # type: ignore[index,union-attr]
    assert argv[argv.index("--resume") + 1] == "sess-9"  # type: ignore[index,union-attr]
    assert runner.calls[0]["stdin_text"] == "q"
    runner2 = FakeRunner(ok())
    asyncio.run(make(tmp_path, runner2, model="default-m").chat(user()))
    argv2 = runner2.calls[0]["argv"]
    assert argv2[argv2.index("--model") + 1] == "default-m"  # type: ignore[index,union-attr]


def test_cli_env_strips_api_keys_and_uses_private_workdir(tmp_path: Path) -> None:
    runner = FakeRunner(ok())
    provider = make(tmp_path, runner, environ={"ANTHROPIC_API_KEY": "x", "PATH": "/bin"})
    asyncio.run(provider.chat(user()))
    env = runner.calls[0]["env"]
    assert "ANTHROPIC_API_KEY" not in env  # type: ignore[operator]
    assert env["PATH"] == "/bin"  # type: ignore[index]
    assert runner.calls[0]["cwd"] == tmp_path / "work"
    assert stat.S_IMODE((tmp_path / "work").stat().st_mode) == 0o700


def test_cli_success_returns_chat_result(tmp_path: Path) -> None:
    result = asyncio.run(make(tmp_path, FakeRunner(ok())).chat(user()))
    assert result.text == "Hello"
    assert result.session_id == "sess-1"
    assert result.usage.input_tokens == 15 and result.usage.output_tokens == 2
    assert result.provider == "claude_cli"
    assert result.tool_calls == []
    assert result.model == "claude-test"


def test_cli_usage_limit_raises_provider_unavailable(tmp_path: Path) -> None:
    runner = FakeRunner(ProcessResult(1, LIMIT_STREAM, ""))
    provider = make(tmp_path, runner, clock=lambda: 1767225000.0)
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(provider.chat(user()))
    assert info.value.reason == "usage_limit"
    assert info.value.retry_after == 600


def test_cli_auth_error_from_stderr(tmp_path: Path) -> None:
    runner = FakeRunner(ProcessResult(1, "", "Invalid API key · Please run /login"))
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(make(tmp_path, runner).chat(user()))
    assert info.value.reason == "auth"


def test_cli_timeout_maps_to_timeout(tmp_path: Path) -> None:
    runner = FakeRunner(ProcessResult(-1, "", "", timed_out=True))
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(make(tmp_path, runner).chat(user()))
    assert info.value.reason == "timeout"


def test_cli_not_installed(tmp_path: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(make(tmp_path, runner, resolve_command=lambda c: None).chat(user()))
    assert info.value.reason == "not_installed" and runner.calls == []
    failing = FakeRunner(FileNotFoundError("claude"))
    with pytest.raises(ProviderUnavailable) as info2:
        asyncio.run(make(tmp_path, failing).chat(user()))
    assert info2.value.reason == "not_installed"


def test_cli_missing_result_event_is_bad_response(tmp_path: Path) -> None:
    init = OK_STREAM.splitlines()[0]
    with pytest.raises(ProviderRequestError) as info:
        asyncio.run(make(tmp_path, FakeRunner(ok(init))).chat(user()))
    assert info.value.reason == "bad_response"


def test_cli_rejects_tool_requests(tmp_path: Path) -> None:
    runner = FakeRunner()
    request = ChatRequest(messages=[ChatMessage(role="user", content="x")],
                          tools=[ToolSpec(name="t")])
    with pytest.raises(ProviderRequestError) as info:
        asyncio.run(make(tmp_path, runner).chat(request))
    assert info.value.reason == "tools_unsupported" and runner.calls == []


def test_cli_error_message_never_contains_prompt_or_stderr(tmp_path: Path) -> None:
    runner = FakeRunner(ProcessResult(2, "", "echo TOPSECRET-PROMPT"))
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(make(tmp_path, runner).chat(user("TOPSECRET-PROMPT")))
    assert info.value.reason == "cli_error"
    assert "TOPSECRET" not in str(info.value)


def test_cli_check_reports_login_without_email(tmp_path: Path) -> None:
    payload = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro",
                          "email": "me@example.com", "orgName": "Org"})
    runner = FakeRunner(ProcessResult(0, payload, ""))
    status = asyncio.run(make(tmp_path, runner).check())
    assert status.ok
    assert "claude.ai" in status.detail and "pro" in status.detail
    assert "example.com" not in status.detail and "Org" not in status.detail
    assert runner.calls[0]["argv"][-3:] == ["auth", "status", "--json"]  # type: ignore[index]
