"""Tests for `hive models` (fakes only: no network, no real claude, no real keyring)."""

from __future__ import annotations

import asyncio
import getpass
import io
import json
import sys
from pathlib import Path
from typing import Mapping, Sequence

import httpx
import pytest
import yaml

import hive.cli.models as models_cli
from hive.cli.app import _parser, main
from hive.config import load_config
from hive.models.process import ProcessResult, ProcessRunner
from hive.paths import resolve_paths
from hive.settings.secrets import FileSecretStore

OK_STREAM = "\n".join([
    '{"type":"system","subtype":"init","session_id":"sess-1","model":"claude-test"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Hello"}]},"session_id":"sess-1"}',
    '{"type":"result","subtype":"success","is_error":false,"result":"Hello","session_id":"sess-1",'
    '"usage":{"input_tokens":10,"output_tokens":2,"cache_read_input_tokens":5},"total_cost_usd":0.01}',
])
KEY = "gsk-test-value-123"


class FakeRunner(ProcessRunner):
    def __init__(self, *results: ProcessResult) -> None:
        self.queue = list(results)
        self.argvs: list[list[str]] = []

    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult:
        self.argvs.append(list(argv))
        return self.queue.pop(0)


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HIVE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HIVE_SECRET_BACKEND", "file")
    return tmp_path


def run_handle(argv: list[str], **fakes: object) -> int:
    from rich.console import Console
    args = _parser().parse_args(argv)
    base = resolve_paths()
    config = load_config(paths=base)
    return models_cli.handle(args, config, base, base, Console(), **fakes)  # type: ignore[arg-type]


def store_key(tmp_path: Path, name: str = "gemini.api_key", value: str = KEY) -> None:
    FileSecretStore(tmp_path / "config").set(name, value)


def transport(chat_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        if chat_status != 200:
            return httpx.Response(chat_status, json={"error": {"code": "nope"}})
        return httpx.Response(200, json={"model": "gem", "choices": [
            {"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 1}})
    return httpx.MockTransport(handler)


def test_cli_models_list_without_network_or_subprocess(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("no network or subprocess allowed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
    monkeypatch.setattr(httpx.AsyncClient, "send", boom)
    assert main(["models", "list"]) == 0
    out = capsys.readouterr().out
    assert "claude_cli" in out and "gemini_free" in out and "missing" in out
    assert "Private requests go only to: claude_cli" in out


def test_cli_models_test_ok_with_fakes(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store_key(isolated)
    code = run_handle(["models", "test", "gemini_free"], transport=transport())
    out = capsys.readouterr().out
    assert code == 0
    assert "OK   check" in out and "OK   reply" in out and KEY not in out


def test_cli_models_test_failure_exit_1(isolated: Path,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    store_key(isolated)
    code = run_handle(["models", "test", "gemini_free"], transport=transport(401))
    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL reply  auth" in out and KEY not in out


def test_cli_models_test_claude_with_fake_runner(monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("hive.models.claude_cli_provider.default_resolve_command",
                        lambda command: "/fake/claude")
    status = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"})
    runner = FakeRunner(ProcessResult(0, status, ""), ProcessResult(0, OK_STREAM, ""))
    assert run_handle(["models", "test", "claude_cli"], runner=runner) == 0
    out = capsys.readouterr().out
    assert "OK   check" in out and "OK   reply" in out
    assert len(runner.argvs) == 2 and all(a[0] == "/fake/claude" for a in runner.argvs)


def test_cli_models_connect_preset_reads_key_from_stdin(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(KEY + "\n"))
    assert main(["models", "connect", "groq", "--stdin"]) == 0
    out = capsys.readouterr().out
    text = (isolated / "config" / "config.yaml").read_text()
    data = yaml.safe_load(text)
    assert data["providers"]["entries"]["groq"]["preset"] == "groq"
    assert "groq" in data["manager"]["provider_order"]
    assert FileSecretStore(isolated / "config").get("groq.api_key") == KEY
    assert KEY not in out and KEY not in text
    assert "Note: groq will not receive private requests" in out
    assert "Stored secret groq.api_key: ********" in out


def test_cli_models_disconnect_then_connect_without_prompt(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    store_key(isolated)
    assert main(["models", "disconnect", "gemini_free"]) == 0
    data = yaml.safe_load((isolated / "config" / "config.yaml").read_text())
    assert data["providers"]["entries"]["gemini_free"]["enabled"] is False
    capsys.readouterr()
    assert main(["models", "list"]) == 0
    assert "disconnected" in capsys.readouterr().out

    def no_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError("must not prompt")

    monkeypatch.setattr(getpass, "getpass", no_prompt)
    assert main(["models", "connect", "gemini_free"]) == 0
    data = yaml.safe_load((isolated / "config" / "config.yaml").read_text())
    assert data["providers"]["entries"]["gemini_free"]["enabled"] is True


def test_cli_models_connect_unknown_without_preset_exit_1(
        capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["models", "connect", "mystery"]) == 1
    assert "Unknown provider 'mystery'" in capsys.readouterr().err


def test_cli_models_presets_lists_all(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["models", "presets"]) == 0
    out = capsys.readouterr().out
    for name in ("gemini", "openrouter", "groq", "deepseek"):
        assert name in out


def test_cli_models_help_runs() -> None:
    with pytest.raises(SystemExit) as info:
        main(["models", "--help"])
    assert info.value.code == 0
