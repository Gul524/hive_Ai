"""`ClaudeCliProvider`: the user's Claude subscription through the headless `claude` CLI."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable, Mapping, Sequence

from hive.core.errors import ProviderRequestError, ProviderUnavailable
from hive.models.chat import ChatProvider, ChatRequest, ChatResult, ProviderStatus
from hive.models.claude_stream import MAX_NOISE_CHARS, classify_failure, parse_stream, \
    render_cli_prompt
from hive.models.process import MAX_OUTPUT_CHARS, AsyncioProcessRunner, ProcessRunner

STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
DEFAULT_TIMEOUT_SECONDS = 300
CHECK_TIMEOUT_SECONDS = 20

FAILURE_MESSAGES = {
    "usage_limit": "Claude usage limit reached",
    "rate_limit": "Claude is rate limited or overloaded",
    "auth": "Claude CLI is not logged in; run: claude auth login",
    "session_not_found": "Claude session not found",
}


def default_resolve_command(command: str) -> str | None:
    if os.path.isabs(command):
        return command if os.access(command, os.X_OK) else None
    search = os.environ.get("PATH", "") + os.pathsep + str(Path.home() / ".local" / "bin")
    return shutil.which(command, path=search)


class ClaudeCliProvider(ChatProvider):
    kind = "claude_cli"
    supports_tools = False

    def __init__(self, name: str = "claude_cli", *, command: str = "claude",
                 model: str | None = None, workdir: Path,
                 timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 runner: ProcessRunner | None = None,
                 environ: Mapping[str, str] | None = None,
                 resolve_command: Callable[[str], str | None] | None = None,
                 clock: Callable[[], float] = time.time,
                 mcp_config: Path | None = None, allowed_tools: Sequence[str] = ()) -> None:
        self.name = name
        self.command = command
        self.model = model
        self.workdir = workdir
        self.timeout = timeout
        self.runner = runner or AsyncioProcessRunner()
        self._environ = environ
        self._resolve_command = resolve_command
        self.clock = clock
        self.mcp_config = mcp_config
        self.allowed_tools = tuple(allowed_tools)
        self.supports_tools = mcp_config is not None     # instance attribute; class default False

    def _resolve(self) -> str | None:
        if self._resolve_command is not None:
            return self._resolve_command(self.command)
        return default_resolve_command(self.command)

    def _env(self) -> dict[str, str]:
        source = os.environ if self._environ is None else self._environ
        return {k: v for k, v in source.items() if k not in STRIPPED_ENV}

    def build_argv(self, executable: str, request: ChatRequest,
                   system_prompt: str | None) -> list[str]:
        model = request.model or self.model
        return [
            executable,
            "-p",                              # headless (print) mode
            "--output-format", "stream-json",  # one JSON event per line ...
            "--verbose",                       # ... which the CLI requires --verbose for
            "--tools", "",                     # no built-in tools; Hive acts through its own (M1b)
            "--strict-mcp-config",             # without --mcp-config: no MCP servers at all
            *(["--mcp-config", str(self.mcp_config)] if self.mcp_config is not None else []),
            *(["--allowedTools", ",".join(self.allowed_tools)]
              if self.mcp_config is not None and self.allowed_tools else []),
            "--disable-slash-commands",        # no skills
            "--permission-prompts", "none",    # anything that would prompt is denied
            *(["--model", model] if model else []),
            *(["--system-prompt", system_prompt] if system_prompt else []),
            *(["--resume", request.session_id] if request.session_id else []),
        ]

    async def chat(self, request: ChatRequest) -> ChatResult:
        name = self.name
        if request.tools and self.mcp_config is None:
            raise ProviderRequestError(name, "tools_unsupported",
                                       "Claude CLI provider has no tool calling in M1")
        executable = self._resolve()
        if executable is None:
            raise ProviderUnavailable(
                name, "not_installed",
                "claude CLI not found; install Claude Code or set providers.entries.<name>.command")
        system_prompt, stdin_text = render_cli_prompt(
            request.messages, resume=bool(request.session_id))
        self.workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        argv = self.build_argv(executable, request, system_prompt)
        try:
            result = await self.runner.run(argv, stdin_text=stdin_text, timeout=self.timeout,
                                           cwd=self.workdir, env=self._env())
        except OSError:
            raise ProviderUnavailable(name, "not_installed", "cannot start claude CLI") from None
        if result.timed_out:
            raise ProviderUnavailable(name, "timeout", f"no answer within {self.timeout:g}s")
        if len(result.stdout) > MAX_OUTPUT_CHARS:
            raise ProviderRequestError(name, "bad_response", "output too large")
        outcome = parse_stream(result.stdout)
        if result.returncode == 0 and not outcome.is_error and not outcome.has_result:
            raise ProviderRequestError(name, "bad_response", "no result event in CLI output")
        if result.returncode != 0 or outcome.is_error or not outcome.has_result:
            text = "\n".join(part for part in (
                outcome.result_text if outcome.is_error else None,
                result.stderr[-MAX_NOISE_CHARS:], outcome.noise) if part)
            reason, retry_after = classify_failure(text, now=self.clock())
            if reason == "session_not_found":
                raise ProviderRequestError(name, reason, FAILURE_MESSAGES[reason])
            message = FAILURE_MESSAGES.get(reason, f"claude exited with code {result.returncode}")
            raise ProviderUnavailable(name, reason, message, retry_after=retry_after)
        return ChatResult(
            text=outcome.result_text if outcome.result_text is not None else outcome.assistant_text,
            tool_calls=[], usage=outcome.usage, provider=name,
            model=outcome.model or request.model or self.model,
            session_id=outcome.session_id, finish_reason=outcome.subtype)

    async def check(self) -> ProviderStatus:
        def status(ok: bool, detail: str) -> ProviderStatus:
            return ProviderStatus(name=self.name, kind=self.kind, ok=ok, detail=detail)

        executable = self._resolve()
        if executable is None:
            return status(False, "claude CLI not found")
        try:
            result = await self.runner.run([executable, "auth", "status", "--json"],
                                           stdin_text="", timeout=CHECK_TIMEOUT_SECONDS,
                                           cwd=None, env=self._env())
        except OSError:
            return status(False, "cannot start claude CLI")
        if result.timed_out:
            return status(False, "auth status timed out")
        try:
            data = json.loads(result.stdout)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("loggedIn") is True:
            method = data.get("authMethod") or "?"
            plan = data.get("subscriptionType") or "?"
            return status(True, f"logged in ({method}, {plan})")
        if isinstance(data, dict) and data.get("loggedIn") is False:
            return status(False, "not logged in; run: claude auth login")
        return status(result.returncode == 0, f"auth status exit {result.returncode}")
