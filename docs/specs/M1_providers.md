# M1 — Provider layer (`ChatProvider`, Claude CLI, OpenAI-compatible + tools, `ProviderPool`, `hive models`)

Status: ready to implement · Depends on: M0 (Settings, `SecretStore`), Point 3 (DISCUSSION.md §5,
"Adjusted hybrid" and "Making it easier and free") · Read first:
[CODING_GUIDELINES.md](CODING_GUIDELINES.md)

## 1. Goal

Hive can talk to any connected model through **one async interface with tool calling**, using
only two provider types (Point 3, item 1):

- **`ClaudeCliProvider`**: the user's Claude Pro subscription through the official `claude` CLI
  in headless mode (`claude -p … --output-format stream-json`), built-in tools turned off,
  conversation continued with `--resume <session id>`. Usage-limit and login errors become a
  typed `ProviderUnavailable` error.
- **`OpenAICompatibleProvider`** (existing class, extended): OpenAI-style tool calling; the API key
  is read from the M0 `SecretStore` at call time; presets for Gemini, OpenRouter, Groq and
  DeepSeek are **data** (base URL + example models), never hard-coded limits.
- **`ProviderPool`**: tries providers in `manager.provider_order`; after a rate/usage limit a
  provider rests for a cooldown; a request flagged `private=True` is **never** sent to a provider
  that is not in `privacy.allowed_private_providers`; providers can be connected/disconnected at
  runtime.
- **`hive models`**: `list`, `test NAME`, `connect NAME`, `disconnect NAME`, `presets`.

Nothing in Hive uses the pool yet; M2/M3 will. Existing code paths (`ModelRouter`,
`hive chat`, `hive/core/operator.py`) keep working unchanged.

## 2. Out of scope (do NOT build)

- **M3 manager loop**: no conversation loop, no tool execution, no `ask_user`/`spawn_subagent`.
  Providers only *return* `tool_calls`; nobody runs them in M1.
- **M1b Hive MCP server**: do not pass `--mcp-config` to the CLI and do not write any MCP code.
  `ClaudeCliProvider` reports `supports_tools = False` in M1.
- **M2 router rework**: do not change `hive/models/router.py`, `hive/models/provider.py`,
  `hive/models/ollama_provider.py`, `hive/models/cache.py`, `hive/models/structured.py`,
  `hive/cli/chat.py`, `hive/core/operator.py`, or the `models.cloud_fallback` config section.
- Token streaming to the UI (stream-json is read after the process exits), a usage dashboard,
  cost tracking beyond the `Usage` fields below.
- `codex` / `gemini` CLIs, an Ollama preset, Anthropic/OpenAI paid-API presets (a user can still
  connect any OpenAI-compatible URL with `--base-url`).
- Extending `hive settings test` (use `hive models test`), a daemon, live config reload.
- Persisting the Claude session id anywhere (the caller keeps it; M3 decides where).

## 3. Dependencies

**None.** `httpx` (already a dependency) is used; tests use `httpx.MockTransport` (present in the
installed httpx 0.29). Do not edit `pyproject.toml` or `uv.lock`.

## 4. File list

| File | Action |
|---|---|
| `hive/core/errors.py` | Edit: add the provider error family (§5.1) |
| `hive/config/schema.py` | Edit: add `ProviderEntryConfig`, `ProvidersConfig`; register `providers` in `HiveConfig` (§5.2) |
| `config.example.yaml` | Edit: append the `providers` section (§5.2) |
| `hive/models/chat.py` | New: message/tool/result types + `ChatProvider` ABC (§5.3) |
| `hive/models/presets.py` | New: preset data (§5.4) |
| `hive/models/process.py` | New: injectable subprocess runner (§5.5) |
| `hive/models/claude_stream.py` | New: pure stream-json parsing, error classification, prompt rendering (§5.6) |
| `hive/models/claude_cli_provider.py` | New: `ClaudeCliProvider` (§5.7) |
| `hive/models/openai_compatible_provider.py` | Edit: tool calling + `SecretStore` key, keep old API (§5.8) |
| `hive/models/cooldown.py` | New: `CooldownStore` (§5.9) |
| `hive/models/pool.py` | New: `ProviderPool` (§5.10) |
| `hive/models/factory.py` | New: build providers and the pool from config (§5.11) |
| `hive/models/provider_settings.py` | New: validated edits of `providers.entries` (§5.12) |
| `hive/cli/models.py` | New: `hive models` parsers + handler (§5.13) |
| `hive/cli/app.py` | Edit: exactly 3 additions (§5.14) |
| `tests/unit/test_chat_types.py` | New (§7) |
| `tests/unit/test_claude_stream.py` | New (§7) |
| `tests/unit/test_claude_cli_provider.py` | New (§7) |
| `tests/unit/test_process_runner.py` | New (§7) |
| `tests/unit/test_openai_tools.py` | New (§7) |
| `tests/unit/test_provider_config.py` | New (§7) |
| `tests/unit/test_provider_pool.py` | New (§7) |
| `tests/unit/test_models_cli.py` | New (§7) |
| `docs/TRACKING.md` | Edit: M1 row → 🟡 with a short note; one change-log line; test count |

## 5. Design

### 5.1 Errors (`hive/core/errors.py`)

```python
class ProviderError(HiveError):
    """A model provider could not answer. Never contains prompt text, response bodies or keys."""

    def __init__(self, provider: str, reason: str, message: str, *,
                 retry_after: float | None = None) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.reason = reason
        self.retry_after = retry_after


class ProviderUnavailable(ProviderError):
    """The provider cannot serve requests right now (limit, login, network, not installed …)."""


class ProviderRequestError(ProviderError):
    """The provider rejected this request or returned something Hive cannot parse."""


class PrivacyBlocked(ProviderError):
    """A private request has no provider allowed by privacy.allowed_private_providers."""


class AllProvidersFailed(ProviderError):
    """Every candidate provider was skipped or failed. `attempts` says why, per provider."""

    def __init__(self, attempts: list[tuple[str, str]]) -> None:
        summary = ", ".join(f"{name}={reason}" for name, reason in attempts) or "no providers configured"
        super().__init__("pool", "all_failed", f"No provider could answer: {summary}")
        self.attempts = attempts
```

Every `message` passed to these classes is fixed text plus safe values (HTTP status, an error
*code* string, provider name). Pass it through `hive.observability.logger.redact()` before
calling `super().__init__` (do that inside `ProviderError.__init__`).

**Reason codes** (the only allowed values of `.reason`):

| reason | Class | Raised when | Pool action |
|---|---|---|---|
| `usage_limit` | `ProviderUnavailable` | CLI usage-limit text; HTTP 402; HTTP 429 whose body matches `per\s?day` (case-insensitive) | cooldown = `retry_after` or `providers.usage_limit_cooldown_seconds` |
| `rate_limit` | `ProviderUnavailable` | CLI rate-limit/overloaded text; HTTP 429 (other) | cooldown = `retry_after` or `providers.rate_limit_cooldown_seconds` |
| `auth` | `ProviderUnavailable` | CLI login text; HTTP 401/403 | mark **broken** (skip until `connect()` or a successful `test`) |
| `not_installed` | `ProviderUnavailable` | `claude` binary not found / exec `OSError` | mark broken |
| `not_configured` | `ProviderUnavailable` | API key missing in `SecretStore`; no model configured | mark broken |
| `timeout` | `ProviderUnavailable` | process timeout; `httpx.TimeoutException` | try next, no cooldown |
| `network` | `ProviderUnavailable` | `httpx.TransportError` (not timeout) | try next |
| `server_error` | `ProviderUnavailable` | HTTP 500–599 except 529 (529 → `rate_limit`) | try next |
| `cli_error` | `ProviderUnavailable` | CLI failed and no pattern matched | try next |
| `invalid_request` | `ProviderRequestError` | HTTP 400/404/422/other 4xx; CLI resume without a final user message | try next |
| `session_not_found` | `ProviderRequestError` | CLI says the `--resume` session does not exist | try next |
| `bad_response` | `ProviderRequestError` | unparseable JSON, missing fields, bad tool arguments, output too large, no `result` event | try next |
| `tools_unsupported` | `ProviderRequestError` | `ClaudeCliProvider.chat` got `tools` (defensive; the pool filters first) | try next |
| `private_blocked` | `PrivacyBlocked` | pool: private request and no provider in the order is allowed | raise, **no call made** |
| `all_failed` | `AllProvidersFailed` | pool: nothing answered | raise |

`main()` already prints any `HiveError` and returns 1.

### 5.2 Config (`hive/config/schema.py`, `config.example.yaml`)

Add below `PrivacyConfig`, above `HiveConfig` (import `model_validator` from `pydantic`):

```python
ProviderKind = Literal["claude_cli", "openai_compatible"]
PresetName = Literal["gemini", "openrouter", "groq", "deepseek"]
SecretName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]


class ProviderEntryConfig(StrictModel):
    kind: ProviderKind
    enabled: bool = True
    preset: PresetName | None = None
    base_url: HttpUrl | None = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    api_key_secret: SecretName | None = None
    timeout_seconds: int | None = Field(default=None, gt=0, le=1800)
    command: str = Field(default="claude", pattern=r"^[A-Za-z0-9_./-]+$")

    # model_validator(mode="after"):
    #   kind == "claude_cli" and (preset or base_url or api_key_secret) is not None
    #     -> ValueError("claude_cli does not use preset, base_url or api_key_secret")
    #   kind == "openai_compatible" and preset is None and base_url is None
    #     -> ValueError("openai_compatible needs preset or base_url")


def _default_provider_entries() -> dict[str, ProviderEntryConfig]:
    return {"claude_cli": ProviderEntryConfig(kind="claude_cli"),
            "gemini_free": ProviderEntryConfig(kind="openai_compatible", preset="gemini")}


class ProvidersConfig(StrictModel):
    rate_limit_cooldown_seconds: int = Field(default=60, ge=1, le=86400)
    usage_limit_cooldown_seconds: int = Field(default=3600, ge=1, le=86400)
    entries: dict[ProviderName, ProviderEntryConfig] = Field(default_factory=_default_provider_entries)
```

Add to `HiveConfig` (last line): `providers: ProvidersConfig = Field(default_factory=ProvidersConfig)`.

Notes for the implementer:
- `PresetName` must list exactly the keys of `PRESETS` in §5.4 (a test checks this).
- A user `providers.entries` mapping **replaces** the default mapping (normal pydantic behaviour).
- `manager.provider_order` names that have no entry are **not** a validation error (old configs
  must still load); the pool reports them as `missing`.
- `providers.entries` is a dict, so `hive settings` treats it as one leaf value. Editing single
  entries is done with `hive models connect/disconnect` (§5.13). This is accepted.

Append to `config.example.yaml`:

```yaml
providers:
  rate_limit_cooldown_seconds: 60
  usage_limit_cooldown_seconds: 3600
  entries:
    claude_cli:
      kind: claude_cli
    gemini_free:
      kind: openai_compatible
      preset: gemini
```

### 5.3 Chat types and interface (`hive/models/chat.py`)

```python
Role = Literal["system", "user", "assistant", "tool"]
TOOL_NAME = r"^[A-Za-z0-9_-]{1,64}$"


class ToolCall(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(pattern=TOOL_NAME)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessage(BaseModel):
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None      # required when role == "tool"
    name: str | None = None              # tool name, for role == "tool" (optional)
    # model_validator(mode="after"):
    #   role == "tool" and not tool_call_id -> ValueError("tool message needs tool_call_id")
    #   tool_calls and role != "assistant"   -> ValueError("only assistant messages carry tool_calls")


class ToolSpec(BaseModel):
    name: str = Field(pattern=TOOL_NAME)
    description: str = Field(default="", max_length=2000)
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}})   # JSON Schema


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[ToolSpec] = Field(default_factory=list)
    model: str | None = None             # overrides the provider's configured model
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_tokens: int = Field(default=1024, gt=0)
    private: bool = False                # True -> only privacy.allowed_private_providers
    session_id: str | None = None        # Claude CLI --resume id; API providers ignore it
    # field_validator("tools"): duplicate tool names -> ValueError("duplicate tool name")


class Usage(BaseModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = None


class ChatResult(BaseModel):
    text: str
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    provider: str                        # the provider *name*, e.g. "gemini_free"
    model: str | None = None
    session_id: str | None = None
    finish_reason: str | None = None


class ProviderStatus(BaseModel):
    name: str
    kind: str
    ok: bool
    detail: str                          # short, safe for printing (no keys, no e-mail)


class ChatProvider(ABC):
    name: str
    kind: str
    supports_tools: bool = False

    @abstractmethod
    async def chat(self, request: ChatRequest) -> ChatResult: ...

    @abstractmethod
    async def check(self) -> ProviderStatus: ...   # cheap health check, never a model call
```

**Session contract (write it as the module docstring's second paragraph):** callers always send
the **full** message list. A provider that keeps server-side state (Claude CLI) may send only
the last user message when `session_id` is set; API providers ignore `session_id` and send all
messages. This is what lets the pool fall back mid-conversation.

`hive/models/provider.py` (`ModelProvider`, `ModelRequest`, `ModelResponse`) is **not changed**;
`ModelRouter` and the operator keep using it until M2.

### 5.4 Presets (`hive/models/presets.py`)

Pure data, no imports from `hive`. **No rate limits, quotas or prices in code**: limits are
discovered at runtime through 429/402 responses (DISCUSSION §5 caution).

```python
@dataclass(frozen=True)
class ProviderPreset:
    name: str
    base_url: str
    default_model: str
    example_models: tuple[str, ...]
    free_tier: bool
    key_url: str
    notes: str
    extra_headers: tuple[tuple[str, str], ...] = ()


PRESETS: dict[str, ProviderPreset] = {
    "gemini": ProviderPreset(
        name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        example_models=("gemini-2.5-flash", "gemini-2.5-flash-lite"),
        free_tier=True, key_url="https://aistudio.google.com/apikey",
        notes="Google AI Studio key. Free tier may use prompts to improve models."),
    "openrouter": ProviderPreset(
        name="openrouter", base_url="https://openrouter.ai/api/v1",
        default_model="meta-llama/llama-3.3-70b-instruct:free",
        example_models=("meta-llama/llama-3.3-70b-instruct:free",
                        "deepseek/deepseek-chat-v3-0324:free"),
        free_tier=True, key_url="https://openrouter.ai/keys",
        notes="Models ending in ':free' cost nothing; the list changes, check openrouter.ai/models.",
        extra_headers=(("X-Title", "Hive AI"),)),
    "groq": ProviderPreset(
        name="groq", base_url="https://api.groq.com/openai/v1",
        default_model="llama-3.3-70b-versatile",
        example_models=("llama-3.3-70b-versatile", "llama-3.1-8b-instant"),
        free_tier=True, key_url="https://console.groq.com/keys",
        notes="Free developer tier with per-minute limits."),
    "deepseek": ProviderPreset(
        name="deepseek", base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        example_models=("deepseek-chat", "deepseek-reasoner"),
        free_tier=False, key_url="https://platform.deepseek.com/api_keys",
        notes="Low-cost paid API (no permanent free tier)."),
}


def get_preset(name: str) -> ProviderPreset: ...   # KeyError -> ConfigurationError(f"Unknown preset '{name}'. Known: deepseek, gemini, groq, openrouter")
```

Model names are **examples**: the user overrides them with `--model` / `providers.entries.X.model`.

### 5.5 Process runner (`hive/models/process.py`)

All subprocess use in M1 goes through this interface. Tests pass a fake; **no test runs the
real `claude` binary.**

```python
MAX_OUTPUT_CHARS = 8_000_000
TERMINATE_GRACE_SECONDS = 3.0


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class ProcessRunner(ABC):
    @abstractmethod
    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult: ...


class AsyncioProcessRunner(ProcessRunner):
    async def run(...) -> ProcessResult: ...


async def terminate_process_group(process: asyncio.subprocess.Process) -> None: ...
```

`AsyncioProcessRunner.run` rules:
1. `asyncio.create_subprocess_exec(*argv, stdin=PIPE, stdout=PIPE, stderr=PIPE, cwd=cwd,
   env=dict(env) if env is not None else None, start_new_session=True)`. Never `shell=True`.
   `OSError` (e.g. `FileNotFoundError`) propagates unchanged — the provider maps it.
2. `stdout, stderr = await asyncio.wait_for(process.communicate(stdin_text.encode("utf-8")), timeout)`.
3. On `TimeoutError`: `await terminate_process_group(process)`; return
   `ProcessResult(returncode=-1, stdout="", stderr="", timed_out=True)`.
4. On any other `BaseException` (including `asyncio.CancelledError`): `await
   terminate_process_group(process)` then re-raise.
5. Decode both streams with `errors="replace"`; return `ProcessResult(process.returncode, …)`.

`terminate_process_group`: if `process.returncode is None`: `os.killpg(process.pid,
signal.SIGTERM)` (ignore `ProcessLookupError`); `await asyncio.wait_for(process.wait(),
TERMINATE_GRACE_SECONDS)`; on timeout `os.killpg(process.pid, signal.SIGKILL)` (ignore
`ProcessLookupError`) and `await process.wait()`. The whole group is killed, so children of
`claude` die too.

### 5.6 Stream-json helpers (`hive/models/claude_stream.py`, pure functions)

Expected `claude -p --output-format stream-json --verbose` stdout: one JSON object per line.
The events Hive uses:

```json
{"type":"system","subtype":"init","session_id":"S","model":"M", ...}
{"type":"assistant","message":{"content":[{"type":"text","text":"Hi"}]},"session_id":"S"}
{"type":"result","subtype":"success","is_error":false,"result":"Hi","session_id":"S",
 "usage":{"input_tokens":10,"output_tokens":2,"cache_read_input_tokens":0,
          "cache_creation_input_tokens":0},"total_cost_usd":0.0}
```

Unknown event types and unknown fields are ignored.

```python
SESSION_NOT_FOUND = re.compile(r"no conversation found", re.I)
USAGE_LIMIT = re.compile(r"usage limit|hit your limit|(?:5-hour|weekly|session) limit|out of extra usage", re.I)
AUTH_ERROR = re.compile(r"/login|not logged in|invalid api key|oauth token (?:has )?expired|"
                        r"authentication_error|unauthori[sz]ed|\b401\b|\b403\b", re.I)
RATE_LIMIT = re.compile(r"rate.?limit|overloaded|\b429\b|\b529\b", re.I)
RESET_EPOCH = re.compile(r"\|(\d{10})\b")          # "Claude AI usage limit reached|1767225600"
MAX_NOISE_CHARS = 4000


@dataclass(frozen=True)
class StreamOutcome:
    has_result: bool
    result_text: str | None
    assistant_text: str
    is_error: bool
    subtype: str | None
    session_id: str | None
    model: str | None
    usage: Usage
    noise: str


def parse_stream(stdout: str) -> StreamOutcome: ...
def classify_failure(text: str, *, now: float) -> tuple[str, float | None]: ...
def render_cli_prompt(messages: Sequence[ChatMessage], *, resume: bool) -> tuple[str | None, str]: ...
```

- **`parse_stream`**: for each line, `strip()`; skip empty; `json.loads`; a line that is not
  JSON or not a dict is appended to `noise` (newline-joined, truncated to the **last**
  `MAX_NOISE_CHARS`). `system/init` → `session_id`, `model`. `assistant` → append every
  `content` block with `type == "text"` to `assistant_text` (joined with `""`). `result` →
  `has_result=True`, `result_text` (only if a `str`), `is_error=bool(event.get("is_error"))`,
  `subtype`, `session_id` (overrides init), usage: `input_tokens = input_tokens +
  cache_read_input_tokens + cache_creation_input_tokens` (missing → 0), `output_tokens`,
  `cost_usd = total_cost_usd` if it is a number. Non-int token values → 0.
- **`classify_failure(text, now)`**: check in this order and return the first match:
  `SESSION_NOT_FOUND` → `("session_not_found", None)`; `USAGE_LIMIT` → `("usage_limit",
  retry)`; `AUTH_ERROR` → `("auth", None)`; `RATE_LIMIT` → `("rate_limit", retry)`; else
  `("cli_error", None)`. `retry` = `epoch - now` from `RESET_EPOCH` if found and `> 0`, else
  `None`.
- **`render_cli_prompt(messages, resume)`** → `(system_prompt, stdin_text)`:
  1. `system_prompt` = `"\n\n".join(content of role=="system")`, or `None` if there are none.
  2. `rest` = non-system messages. If `rest` is empty or `rest[-1].role != "user"` →
     `ProviderRequestError("claude_cli", "invalid_request", "last message must be from the user")`.
  3. `resume=True` → `stdin_text = rest[-1].content`.
  4. `resume=False` and `len(rest) == 1` → `stdin_text = rest[0].content`.
  5. Otherwise a transcript: each message on its own block, joined with `"\n\n"`:
     user → `"User: <content>"`, assistant → `"Assistant: <content>"` (append
     `" [called tool <name>]"` per tool call), tool → `"Tool result (<name or tool_call_id>): <content>"`.
     Prefix `"Conversation so far:\n\n"`, suffix `"\n\nReply to the last User message."`.

### 5.7 `ClaudeCliProvider` (`hive/models/claude_cli_provider.py`)

```python
STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
DEFAULT_TIMEOUT_SECONDS = 300
CHECK_TIMEOUT_SECONDS = 20


def default_resolve_command(command: str) -> str | None: ...


class ClaudeCliProvider(ChatProvider):
    kind = "claude_cli"
    supports_tools = False

    def __init__(self, name: str = "claude_cli", *, command: str = "claude",
                 model: str | None = None, workdir: Path,
                 timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 runner: ProcessRunner | None = None,
                 environ: Mapping[str, str] | None = None,
                 resolve_command: Callable[[str], str | None] | None = None,
                 clock: Callable[[], float] = time.time) -> None: ...

    def build_argv(self, executable: str, request: ChatRequest,
                   system_prompt: str | None) -> list[str]: ...
    async def chat(self, request: ChatRequest) -> ChatResult: ...
    async def check(self) -> ProviderStatus: ...
```

- `runner` defaults to `AsyncioProcessRunner()`; `environ` defaults to `os.environ` (read at
  call time). `resolve_command=None` means: call the module-level `default_resolve_command`,
  looked up **at call time** (so CLI tests can `monkeypatch.setattr(
  "hive.models.claude_cli_provider.default_resolve_command", lambda c: "/fake/claude")`).
- **`default_resolve_command`**: absolute path → return it if `os.access(path, os.X_OK)`, else
  `None`. Otherwise `shutil.which(command, path=os.environ.get("PATH", "") + os.pathsep +
  str(Path.home() / ".local" / "bin"))`.
- **`build_argv`** returns exactly, in this order:
  ```python
  [executable, "-p", "--output-format", "stream-json", "--verbose",
   "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
   "--permission-prompts", "none"]
  + (["--model", model] if (request.model or self.model) else [])
  + (["--system-prompt", system_prompt] if system_prompt else [])
  + (["--resume", request.session_id] if request.session_id else [])
  ```
  Why each flag (put these as comments): `-p` headless; `stream-json` + `--verbose` (the CLI
  requires `--verbose` for stream-json in print mode); `--tools ""` = no built-in tools (Hive
  acts only through its own tools later, M1b); `--strict-mcp-config` without `--mcp-config` = no
  MCP servers at all; `--disable-slash-commands` = no skills; `--permission-prompts none` =
  anything that would prompt is denied. **Never** add `--bare` (it disables the subscription
  OAuth login), `--dangerously-skip-permissions`, `--allow-dangerously-skip-permissions` or
  `--permission-mode bypassPermissions`. The **prompt is sent on stdin, never in argv** (argv is
  visible to other processes). All flags were checked against `claude --help` (2.1.336).
- **`chat(request)`**:
  1. `request.tools` non-empty → `ProviderRequestError(name, "tools_unsupported", "Claude CLI
     provider has no tool calling in M1")`.
  2. `executable = resolve_command(command)`; `None` → `ProviderUnavailable(name,
     "not_installed", "claude CLI not found; install Claude Code or set providers.entries.<name>.command")`.
  3. `system_prompt, stdin_text = render_cli_prompt(request.messages, resume=bool(request.session_id))`.
  4. `workdir.mkdir(parents=True, exist_ok=True, mode=0o700)`. The CLI runs in this neutral
     directory so no project `CLAUDE.md` is loaded, and **resume only works from the same cwd**
     (the CLI stores sessions per directory).
  5. `env = {k: v for k, v in environ.items() if k not in STRIPPED_ENV}` (the subscription
     login must be used, never an API key — DISCUSSION §3).
  6. `result = await runner.run(argv, stdin_text=stdin_text, timeout=timeout, cwd=workdir, env=env)`;
     `OSError` → `ProviderUnavailable(name, "not_installed", "cannot start claude CLI")`.
  7. `result.timed_out` → `ProviderUnavailable(name, "timeout", f"no answer within {timeout:g}s")`.
  8. `len(result.stdout) > MAX_OUTPUT_CHARS` → `ProviderRequestError(name, "bad_response", "output too large")`.
  9. `outcome = parse_stream(result.stdout)`.
  10. `returncode == 0 and not outcome.is_error and not outcome.has_result` →
      `ProviderRequestError(name, "bad_response", "no result event in CLI output")`.
  11. `returncode != 0 or outcome.is_error or not outcome.has_result` → failure:
      `text = "\n".join(part for part in (outcome.result_text if outcome.is_error else None,
      result.stderr[-MAX_NOISE_CHARS:], outcome.noise) if part)`;
      `reason, retry_after = classify_failure(text, now=clock())`; raise with these **fixed**
      messages (never `text` itself — it may echo the prompt):

      | reason | class | message |
      |---|---|---|
      | `usage_limit` | `ProviderUnavailable` | `Claude usage limit reached` |
      | `rate_limit` | `ProviderUnavailable` | `Claude is rate limited or overloaded` |
      | `auth` | `ProviderUnavailable` | `Claude CLI is not logged in; run: claude auth login` |
      | `session_not_found` | `ProviderRequestError` | `Claude session not found` |
      | `cli_error` | `ProviderUnavailable` | `claude exited with code <returncode>` |

      Pass `retry_after=retry_after`.
  12. Success → `ChatResult(text=outcome.result_text if outcome.result_text is not None else
      outcome.assistant_text, tool_calls=[], usage=outcome.usage, provider=name,
      model=outcome.model or request.model or self.model, session_id=outcome.session_id,
      finish_reason=outcome.subtype)`.
- **`check()`** (no model call): resolve the command (`None` → `ok=False`, `"claude CLI not
  found"`); run `[executable, "auth", "status", "--json"]` with `stdin_text=""`,
  `timeout=CHECK_TIMEOUT_SECONDS`, `cwd=None`, same stripped env. Parse stdout as JSON:
  `loggedIn is True` → `ok=True`, `detail=f"logged in ({authMethod}, {subscriptionType})"`
  (missing fields → `"?"`); `loggedIn is False` → `ok=False`, `"not logged in; run: claude auth
  login"`; not JSON → `ok = returncode == 0`, `detail = f"auth status exit {returncode}"`. Timeout
  → `ok=False`, `"auth status timed out"`. **Never** put `email`, `orgId`, `orgName` or any other
  field in `detail`.

### 5.8 `OpenAICompatibleProvider` (`hive/models/openai_compatible_provider.py`)

Keep the existing constructor call `OpenAICompatibleProvider(base_url, api_key, timeout=…)`,
`ping()` and `complete()` working exactly as today (`complete()` must still return
`provider="openai_compatible"`, because `ModelRouter` checks that string). Add a module
docstring. New shape:

```python
class OpenAICompatibleProvider(ModelProvider, ChatProvider):
    kind = "openai_compatible"
    supports_tools = True

    def __init__(self, base_url: str, api_key: str | None = None, *, timeout: float = 120,
                 name: str = "openai_compatible", model: str | None = None,
                 secret_store: SecretStore | None = None, secret_name: str | None = None,
                 extra_headers: Mapping[str, str] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None: ...

    def _api_key(self) -> str: ...
    def _headers(self) -> dict[str, str]: ...
    def _client(self, timeout: float) -> httpx.AsyncClient: ...
    async def ping(self) -> bool: ...                       # unchanged behaviour
    async def complete(self, request: ModelRequest) -> ModelResponse: ...   # unchanged behaviour
    async def chat(self, request: ChatRequest) -> ChatResult: ...
    async def check(self) -> ProviderStatus: ...


def to_openai_message(message: ChatMessage) -> dict[str, Any]: ...
def to_openai_tool(tool: ToolSpec) -> dict[str, Any]: ...
def parse_tool_calls(raw: Any, provider: str) -> list[ToolCall]: ...
def error_from_response(response: httpx.Response, provider: str, *, now: float) -> ProviderError: ...
```

- **`_api_key()`**: the constructor `api_key` if not `None`; else `secret_store.get(secret_name)`
  when both are set (read **on every call**, so a key changed with `hive settings secret set`
  applies at runtime); empty/`None` → `ProviderUnavailable(name, "not_configured", f"No API key
  stored. Run: hive settings secret set {secret_name}")`. `SecretStoreError` propagates as is.
- **`_headers()`**: `{"Authorization": f"Bearer {key}", **extra_headers}`.
- **`_client(timeout)`**: `httpx.AsyncClient(timeout=timeout, transport=self.transport)`.
  `ping()` and `complete()` use `_client` too (so tests can use `MockTransport`).
- **`to_openai_message`**: system/user → `{"role", "content"}`; assistant →
  `{"role": "assistant", "content": content}` plus, if it has tool calls, `"tool_calls": [{"id":
  c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments,
  ensure_ascii=False)}}]`; tool → `{"role": "tool", "tool_call_id": …, "content": …}` plus
  `"name"` if set.
- **`to_openai_tool`**: `{"type": "function", "function": {"name", "description", "parameters"}}`.
- **`chat(request)`**:
  1. `model = request.model or self.model`; `None` → `ProviderUnavailable(name,
     "not_configured", "No model configured")`. `key` via `_api_key()` — **before** any HTTP
     request.
  2. Body: `{"model", "messages": [to_openai_message(m) …], "temperature", "max_tokens"}`; if
     `request.tools`: add `"tools": [to_openai_tool(t) …]` and `"tool_choice": "auto"`.
     `request.private` and `request.session_id` are **not** sent.
  3. `POST {base_url}/chat/completions` (base_url `rstrip("/")`).
     `httpx.TimeoutException` → `ProviderUnavailable(name, "timeout", "request timed out")`;
     other `httpx.TransportError` → `ProviderUnavailable(name, "network",
     f"network error ({type(exc).__name__})")`. Raise both `from None`.
  4. Non-2xx → `raise error_from_response(response, name, now=time.time())`.
  5. Parse: `data = response.json()`; `message = data["choices"][0]["message"]`; any
     `ValueError/KeyError/IndexError/TypeError` → `ProviderRequestError(name, "bad_response",
     "unexpected response shape")`. `content`: `str` → as is; `None` → `""`; a list → join the
     `"text"` of parts whose `type == "text"`. `tool_calls = parse_tool_calls(message.get("tool_calls"), name)`.
     `usage = Usage(input_tokens=usage.prompt_tokens or 0, output_tokens=usage.completion_tokens or 0)`.
     Return `ChatResult(text, tool_calls, usage, provider=name, model=data.get("model", model),
     finish_reason=data["choices"][0].get("finish_reason"))`.
- **`parse_tool_calls`**: `None`/`[]` → `[]`. For index `i`, item `tc`: `id = tc.get("id") or
  f"call_{i}"`; `fn = tc["function"]`; `args = fn.get("arguments")`: `dict` → as is; `str` →
  `json.loads(args or "{}")`; the result must be a `dict`. Any failure (including an invalid
  tool name) → `ProviderRequestError(provider, "bad_response", "invalid tool call from model")`.
- **`error_from_response`** (message format `f"HTTP {status}"` + `f" ({code})"` if a code exists):
  `code` = the first string among `body["error"]["code"]`, `body["error"]["status"]`,
  `body["error"]["type"]` (JSON body; a list body → its first item), truncated to 60 chars; never
  the error *message* text (it can echo user content).
  `retry_after`: header `Retry-After` parsed as a float of seconds (HTTP-date → ignore), else a
  body match of `"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"` (Gemini), else `None`.
  Mapping: 401/403 → `auth`; 402 → `usage_limit`; 429 → `usage_limit` if `re.search(r"per\s?day",
  response.text, re.I)` else `rate_limit`; 529 → `rate_limit`; 500–599 → `server_error`; 404 →
  `invalid_request` with message suffix `" (check the model name and base URL)"`; any other
  status → `invalid_request`. Unavailable reasons → `ProviderUnavailable`, others →
  `ProviderRequestError`.
- **`check()`** (no tokens used): key missing → `ok=False`, the `not_configured` message.
  `GET {base_url}/models` with headers: 2xx → `ok=True`, `detail=f"reachable, model {self.model}"`;
  401/403 → `ok=False`, `"API key rejected (HTTP <status>)"`; other → `ok=False`, `"HTTP
  <status>"`; transport error → `ok=False`, `f"network error ({type(exc).__name__})"`.

### 5.9 `CooldownStore` (`hive/models/cooldown.py`)

```python
@dataclass(frozen=True)
class Cooldown:
    until: float          # epoch seconds
    reason: str


class CooldownStore:
    def __init__(self, path: Path | None = None) -> None: ...   # None = memory only
    def get(self, name: str, *, now: float) -> Cooldown | None: ...
    def set(self, name: str, until: float, reason: str) -> None: ...
    def clear(self, name: str) -> None: ...
    def active(self, *, now: float) -> dict[str, Cooldown]: ...
```

- File format: JSON object `{name: {"until": float, "reason": str}}`. Path used by the factory:
  `paths.state_dir / "provider_cooldowns.json"`.
- Load lazily on first use. Missing file → empty. Corrupt JSON / wrong shape → treat as empty
  (cooldowns are a hint, not critical state) and log a warning on `logging.getLogger("hive.providers")`.
- `get`: expired (`until <= now`) → `None`. `set`/`clear` write the file immediately with
  `hive.settings.secrets._write_private_json` (atomic, `0600`, parent `0700`); reuse that helper,
  do not copy it.

### 5.10 `ProviderPool` (`hive/models/pool.py`)

```python
CooldownReason = ("rate_limit", "usage_limit")
BrokenReason = ("auth", "not_installed", "not_configured")
MAX_COOLDOWN_SECONDS = 86400

StateName = Literal["ready", "cooldown", "broken", "disconnected", "missing", "unused"]


@dataclass(frozen=True)
class ProviderState:
    name: str
    kind: str | None
    state: StateName
    reason: str | None
    cooldown_until: float | None
    private_allowed: bool
    supports_tools: bool | None


class ProviderPool:
    def __init__(self, providers: Mapping[str, ChatProvider], *, order: Sequence[str],
                 allowed_private: Collection[str], disconnected: Collection[str] = (),
                 cooldowns: CooldownStore | None = None,
                 rate_limit_cooldown: float = 60, usage_limit_cooldown: float = 3600,
                 max_concurrent: int = 2, clock: Callable[[], float] = time.time) -> None: ...

    @property
    def order(self) -> list[str]: ...
    def provider(self, name: str) -> ChatProvider | None: ...
    def connect(self, provider: ChatProvider) -> None: ...
    def disconnect(self, name: str) -> bool: ...
    def set_order(self, order: Sequence[str]) -> None: ...
    def set_allowed_private(self, names: Collection[str]) -> None: ...
    def states(self) -> list[ProviderState]: ...
    async def chat(self, request: ChatRequest, *, only: str | None = None,
                   ignore_cooldown: bool = False) -> ChatResult: ...
```

State kept in memory: `_providers: dict[str, ChatProvider]`, `_order: list[str]`,
`_allowed_private: frozenset[str]`, `_disconnected: set[str]`, `_broken: dict[str, str]`
(name → reason), `_cooldowns: CooldownStore` (default `CooldownStore(None)`),
`_slots = asyncio.Semaphore(max_concurrent)`, and the public `last_errors: dict[str,
ProviderError]` (set whenever a provider raises in step 4, popped on that provider's success;
used by `hive models test`).

- **`connect(provider)`**: `_providers[provider.name] = provider`; remove the name from
  `_disconnected` and `_broken`; `_cooldowns.clear(name)`; append the name to `_order` if absent.
  Takes effect for the next `chat()` call (runtime connect).
- **`disconnect(name)`**: unknown name (not in `_providers`) → `False`. Otherwise remove from
  `_providers`, add to `_disconnected`, keep it in `_order` (so `connect` restores its place),
  return `True`. A call already running on it finishes normally.
- **`set_order`**: duplicates → `ValueError("duplicate provider")`.
- **`states()`**: one entry per name in `_order` (in order), then providers not in `_order`
  (state `unused`, sorted). For a name in the order: in `_providers` → `broken` if in
  `_broken`, else `cooldown` if an active cooldown exists (with `cooldown_until`/`reason`), else
  `ready`; in `_disconnected` → `disconnected`; otherwise `missing`.
- **`chat(request, only=None, ignore_cooldown=False)`** — exactly this algorithm:
  1. `names = [only] if only else list(_order)`.
  2. **Privacy pre-check**: if `request.private` and no name in `names` is in
     `_allowed_private` → raise `PrivacyBlocked("pool", "private_blocked", "Private request
     blocked: no provider in the order is allowed in privacy.allowed_private_providers")`.
     No provider method is called.
  3. `attempts: list[tuple[str, str]] = []`. For each `name` in `names`, skip (append
     `(name, reason)` and continue) when, checked in this order:
     a. not in `_providers` → `"disconnected"` if in `_disconnected` else `"missing"`;
     b. `request.private and name not in _allowed_private` → `"private_blocked"` — this check
        **must** come before any call and must not depend on anything else;
     c. `request.tools and not provider.supports_tools` → `"tools_unsupported"`;
     d. `not ignore_cooldown` and `name in _broken` → the broken reason;
     e. `not ignore_cooldown` and an active cooldown exists → `"cooldown"`.
  4. Call: `async with _slots: result = await provider.chat(request)`, timing it with `clock()`.
     - Success: `_broken.pop(name, None)`; if `ignore_cooldown`, also `_cooldowns.clear(name)`;
       log `provider_call` (below); return `result.model_copy(update={"provider": name})`.
     - `ProviderUnavailable` with reason in `CooldownReason`: `seconds = exc.retry_after` or the
       pool default for that reason; clamp to `[1, MAX_COOLDOWN_SECONDS]`;
       `_cooldowns.set(name, clock() + seconds, exc.reason)`; append `(name, exc.reason)`; continue.
     - `ProviderUnavailable` with reason in `BrokenReason`: `_broken[name] = exc.reason`; append; continue.
     - Any other `ProviderError`: append `(name, exc.reason)`; continue.
     - Other exceptions (including `CancelledError`) are **not** caught.
  5. After the loop: `raise AllProvidersFailed(attempts)`.
- **Logging**: `logger = logging.getLogger("hive.providers")`. On success
  `logger.info("provider_call", extra={"details": {"provider": name, "model": result.model,
  "duration_ms": int(...), "input_tokens": …, "output_tokens": …, "private": request.private}})`;
  on failure `logger.warning("provider_failed", extra={"details": {"provider": name, "reason":
  exc.reason}})`. **Never log message content, tool arguments or result text.**

### 5.11 Factory (`hive/models/factory.py`)

```python
CLAUDE_WORKDIR = "claude_cli"                  # under paths.state_dir
COOLDOWN_FILE = "provider_cooldowns.json"      # under paths.state_dir


def provider_secret_name(name: str, entry: ProviderEntryConfig) -> str: ...
def resolve_base_url(entry: ProviderEntryConfig) -> str: ...
def resolve_model(entry: ProviderEntryConfig) -> str | None: ...
def build_provider(name: str, entry: ProviderEntryConfig, *, config: HiveConfig,
                   paths: HivePaths, secret_store: SecretStore,
                   runner: ProcessRunner | None = None,
                   transport: httpx.AsyncBaseTransport | None = None) -> ChatProvider: ...
def build_pool(config: HiveConfig, paths: HivePaths, *, secret_store: SecretStore,
               runner: ProcessRunner | None = None,
               transport: httpx.AsyncBaseTransport | None = None,
               clock: Callable[[], float] = time.time) -> ProviderPool: ...
```

- `provider_secret_name` = `entry.api_key_secret or f"{entry.preset or name}.api_key"`
  (`gemini_free` with preset `gemini` → `gemini.api_key`, the M0 convention).
- `resolve_base_url` = `str(entry.base_url).rstrip("/")` if set, else `get_preset(entry.preset).base_url`.
- `resolve_model` = `entry.model`, else the preset's `default_model`, else `None` (claude_cli → `None` = CLI default).
- `build_provider`: `claude_cli` → `ClaudeCliProvider(name, command=entry.command,
  model=entry.model, workdir=paths.state_dir / CLAUDE_WORKDIR, timeout=entry.timeout_seconds or
  DEFAULT_TIMEOUT_SECONDS, runner=runner)`; `openai_compatible` →
  `OpenAICompatibleProvider(resolve_base_url(entry), None, timeout=entry.timeout_seconds or
  config.timeouts.llm_request_seconds, name=name, model=resolve_model(entry),
  secret_store=secret_store, secret_name=provider_secret_name(name, entry),
  extra_headers=dict(preset.extra_headers) if preset else None, transport=transport)`.
  **Construction does no I/O** (no key read, no subprocess, no mkdir).
- `build_pool`: providers for `enabled` entries; `disconnected` = names of disabled entries;
  `order=config.manager.provider_order`; `allowed_private=config.privacy.allowed_private_providers`;
  `cooldowns=CooldownStore(paths.state_dir / COOLDOWN_FILE)`; cooldown defaults from
  `config.providers`; `max_concurrent=config.multi_agent.max_cloud_llm_requests`; `clock`.

### 5.12 Config edits (`hive/models/provider_settings.py`)

```python
def set_provider_entry(settings: SettingsFile, name: str, updates: Mapping[str, Any], *,
                       add_to_order: bool = True) -> ProviderEntryConfig: ...
def set_provider_enabled(settings: SettingsFile, name: str, enabled: bool) -> ProviderEntryConfig: ...
```

- **`set_provider_entry`**:
  1. `name` must match `^[a-z0-9][a-z0-9_-]{0,39}$`, else `SettingsError(f"Invalid provider name '{name}'")`.
  2. `data = settings.read_raw()`; `candidate = copy.deepcopy(data)`.
  3. If `candidate` has no `providers.entries`, seed it with
     `ProvidersConfig().model_dump(mode="json", exclude_none=True)["entries"]` (otherwise writing
     one entry would drop the default ones). Same for `manager.provider_order`: seed with
     `ManagerConfig().provider_order` if absent.
  4. `entry = dict(existing entry or {})`; for each `key, value` in `updates`: `value is None` →
     `entry.pop(key, None)`, else `entry[key] = value`. Store it back. If `add_to_order` and
     `name` not in the order → append.
  5. `validated = HiveConfig.model_validate(candidate)`; `ValidationError` →
     `SettingsError(f"Invalid provider {name}: {format_validation_error(exc)}")` — nothing written.
  6. Put `validated.providers.entries[name].model_dump(mode="json", exclude_none=True)` and the
     (possibly updated) order into `data` with `set_path`, then `settings.write_raw(data)`
     (atomic, `0600` — existing M0 behaviour). Return `validated.providers.entries[name]`.
- **`set_provider_enabled`**: if `name` not in `settings.effective().providers.entries` →
  `SettingsError(f"Unknown provider '{name}'. Known: <sorted names>")`; else
  `set_provider_entry(settings, name, {"enabled": enabled}, add_to_order=enabled)`.

### 5.13 CLI (`hive/cli/models.py`)

```python
def install_parsers(commands: argparse._SubParsersAction) -> None: ...
def handle(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths,
           paths: HivePaths, console: Console, *,
           secret_store: SecretStore | None = None,
           runner: ProcessRunner | None = None,
           transport: httpx.AsyncBaseTransport | None = None) -> int: ...
```

- Config edits use `SettingsFile(base_paths.config_file)`; the secret store is
  `secret_store or open_secret_store(base_paths.config_dir)` (same as `hive settings`); the pool
  uses `paths` (state dir). Opened only by commands that need them.
- Print every user value with `console.print(text, markup=False, highlight=False)`; table cells
  are `rich.text.Text(value)` objects. Use `asyncio.run(...)` for async calls.
- Parser: `models` with `add_subparsers(dest="models_command", required=True)`; every parser has
  a one-line `help`.

| Command | Behaviour | Output (exact first words) | Exit |
|---|---|---|---|
| `hive models list` | Build the pool (no network, no subprocess, no key **values** read: key status comes from `store.names()`). `Table(title="Model providers")`, columns `#`, `Name`, `Kind`, `Model`, `State`, `Private`, `Tools`, `Key`. Rows from `pool.states()`. `#` = 1-based position in the order or `-`. `Model` = `resolve_model(entry)` or `default`. `State` = state, plus `" until HH:MM (<reason>)"` (local time) for cooldown, `" (<reason>)"` for broken. `Private` = `yes`/`no`. `Tools` = `yes`/`no`/`-`. `Key` = `-` for claude_cli, `set`/`missing` for others, `error` if the store raises `SecretStoreError`. Then the line `Private requests go only to: <names or none>` | table + line | 0 |
| `hive models test NAME [--no-call]` | Unknown NAME (not in entries) → `SettingsError(f"Unknown provider '{NAME}'")`. Disabled entry → `FAIL check  disconnected (run: hive models connect NAME)`, exit 1. Else `status = await provider.check()` → `OK   check  <detail>` / `FAIL check  <detail>`. Unless `--no-call`: `pool.chat(ChatRequest(messages=[ChatMessage(role="user", content="Reply with the single word: OK")], max_tokens=16), only=NAME, ignore_cooldown=True)` → `OK   reply  <model> in <secs:.1f>s (tokens in=<i> out=<o>)`, or on `AllProvidersFailed` → `FAIL reply  <reason>: <message of the provider error>` (keep the last `ProviderError` per name for this; see note) | lines as given | 0 if no FAIL, else 1 |
| `hive models connect NAME [--preset P] [--base-url URL] [--model M] [--kind claude_cli\|openai_compatible] [--stdin]` | Build `updates` (§ rules below), store the key if needed, then `set_provider_entry` (adds NAME to `manager.provider_order` if absent). The key is **never** accepted as an argument | `Connected <name> (<kind>, model <model or default>)`; if a key was stored: `Stored secret <secret_name>: ********`; if NAME is not in `privacy.allowed_private_providers`: `Note: <name> will not receive private requests (privacy.allowed_private_providers)`; last line `Test it with: hive models test <name>` | 0 |
| `hive models disconnect NAME` | `set_provider_enabled(settings, NAME, False)`. The API key is kept | `Disconnected <name>. Reconnect with: hive models connect <name>` | 0 / 1 |
| `hive models presets` | `Table(title="Presets")`, columns `Preset`, `Base URL`, `Default model`, `Free tier`, `Get a key`; then one line per preset `<name>: <notes>` | table | 0 |

**`connect` rules** (in order):
1. `entries = config.providers.entries`. Kind: `--kind` if given; else the existing entry's kind;
   else `claude_cli` if `NAME == "claude_cli"`; else `openai_compatible`.
2. For a **new** `openai_compatible` entry without `--preset`/`--base-url`: if `NAME` is a
   preset name, use `preset = NAME`; otherwise `SettingsError(f"Unknown provider '{NAME}'. Use
   --preset (deepseek, gemini, groq, openrouter) or --base-url")`.
3. `updates = {"kind": kind, "enabled": True}` plus `preset`, `base_url`, `model` when given.
   For `claude_cli`, `--preset`/`--base-url` → `SettingsError("claude_cli does not use --preset or --base-url")`.
4. Key (only `openai_compatible`): compute the secret name from the would-be entry
   (`provider_secret_name`); if it is not in `store.names()`, read it with
   `getpass.getpass(f"API key for {NAME} ({secret_name}): ")`, or with `--stdin` one line from
   `sys.stdin` (look up `sys.stdin` at call time), then `store.set(secret_name, value)`.
   Store the key **before** writing config; if storing fails, config is untouched.
5. `set_provider_entry(settings, NAME, updates)`.

Note for `test`: to print the provider's own message, `ProviderPool.chat` must keep the last
`ProviderError` per provider: store it as `self.last_errors: dict[str, ProviderError]` (set in
step 4 of the algorithm, cleared on success). This is the only extra public attribute.

### 5.14 `hive/cli/app.py` — exactly these additions

1. Import, next to the settings import:
   `from hive.cli.models import install_parsers as install_models_parsers, handle as handle_models`
2. In `_parser()`, after `install_settings_parsers(commands)`: `install_models_parsers(commands)`
3. In `main()`, directly after `paths = _configured_paths(base_paths, config.paths)`:
   ```python
           if args.command == "models":
               return handle_models(args, config, base_paths, paths, console)
   ```

## 6. Privacy and secret rules (checked by tests)

- A request with `private=True` reaches **only** providers in `privacy.allowed_private_providers`.
  The check happens in the pool before any provider call, for every candidate, including
  fallbacks and `only=`.
- API keys: read from the `SecretStore` at call time, sent only in the `Authorization` header,
  never in config, logs, exceptions or output. `hive models list` never reads key values.
- `ProviderError` messages contain no prompt text, response body text or key (fixed messages,
  status codes, error codes only; passed through `redact()`).
- `claude auth status` output: only `authMethod` and `subscriptionType` may be shown.
- The prompt goes to the CLI on stdin, never in argv. `ANTHROPIC_API_KEY` and
  `ANTHROPIC_AUTH_TOKEN` are removed from the CLI's environment.

## 7. Unit tests (write all; names are mandatory)

Shared rules: no network, no real `claude`, no real keyring. HTTP fakes are
`httpx.MockTransport(handler)` where `handler` records `request` objects. Subprocess fakes are a
`FakeRunner(ProcessRunner)` in the test file that records `argv`, `stdin_text`, `cwd`, `env`,
`timeout` and returns a queued `ProcessResult` (or raises a queued exception). Pool fakes are a
`FakeChatProvider(ChatProvider)` with `name`, `supports_tools`, a queue of results/exceptions and
a `calls` counter. Secret stores are `FileSecretStore(tmp_path / "cfg")`. Async code runs with
`asyncio.run(...)` (no pytest-asyncio). Clocks are injected lambdas over a mutable `[now]` list.
CLI tests set `HIVE_CONFIG_DIR`, `HIVE_DATA_DIR`, `HIVE_STATE_DIR` and `HIVE_SECRET_BACKEND=file`
with `monkeypatch.setenv`; commands that need fakes are run by building
`args = hive.cli.app._parser().parse_args([...])` and calling `hive.cli.models.handle(...)` with
`secret_store=`, `runner=`, `transport=`; others call `main([...])`.

Fixture text for Claude tests (define in `test_claude_stream.py` and copy into
`test_claude_cli_provider.py`):

```python
OK_STREAM = "\n".join([
    '{"type":"system","subtype":"init","session_id":"sess-1","model":"claude-test"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Hello"}]},"session_id":"sess-1"}',
    '{"type":"result","subtype":"success","is_error":false,"result":"Hello","session_id":"sess-1",'
    '"usage":{"input_tokens":10,"output_tokens":2,"cache_read_input_tokens":5},"total_cost_usd":0.01}',
])
LIMIT_STREAM = ('{"type":"result","subtype":"success","is_error":true,'
                '"result":"Claude AI usage limit reached|1767225600","session_id":"sess-1"}')
```

**`tests/unit/test_chat_types.py`**
1. `test_tool_message_requires_tool_call_id`
2. `test_tool_calls_only_allowed_on_assistant`
3. `test_chat_request_rejects_duplicate_and_invalid_tool_names`
4. `test_chat_request_requires_at_least_one_message`
5. `test_legacy_model_types_unchanged` — `ModelRequest`/`ModelResponse` build as before;
   `OpenAICompatibleProvider("http://x", "k", timeout=5)` is an instance of both `ModelProvider` and `ChatProvider`.

**`tests/unit/test_claude_stream.py`**
6. `test_parse_stream_success_extracts_text_session_usage_model` — text `Hello`, session `sess-1`, model `claude-test`, input 15, output 2, cost 0.01.
7. `test_parse_stream_collects_noise_lines` — non-JSON lines go to `noise`, JSON still parsed.
8. `test_parse_stream_without_result_event` — `has_result` False, `assistant_text` kept.
9. `test_classify_usage_limit_with_reset_epoch` — `now=1767225000` → `("usage_limit", 600.0)`.
10. `test_classify_auth_error` — `"Invalid API key · Please run /login"` → `auth`.
11. `test_classify_rate_limit_and_overloaded` — `"overloaded_error"`, `"429"` → `rate_limit`.
12. `test_classify_session_not_found` — `"No conversation found with session ID: x"`.
13. `test_classify_unknown_is_cli_error`
14. `test_render_prompt_single_user_message` — `(None, "hi")`.
15. `test_render_prompt_transcript_with_system_and_tools` — system joined; transcript contains `User:`, `Assistant:`, `Tool result (`; ends with `Reply to the last User message.`
16. `test_render_prompt_resume_sends_only_last_user_message`
17. `test_render_prompt_requires_last_user_message` — `ProviderRequestError`, reason `invalid_request`.

**`tests/unit/test_claude_cli_provider.py`**
18. `test_cli_argv_is_headless_tool_free_stream_json` — argv equals the §5.7 list for a request without model/system/session; `"--tools"` is followed by `""`; no `--bare`, no `dangerously` substring; the prompt is not in argv; `stdin_text == "hi"`.
19. `test_cli_passes_model_system_prompt_and_resume`
20. `test_cli_env_strips_api_keys_and_uses_private_workdir` — `environ={"ANTHROPIC_API_KEY": "x", "PATH": "/bin"}` → env lacks the key, keeps `PATH`; `cwd == workdir`; workdir mode `0o700`.
21. `test_cli_success_returns_chat_result` — `OK_STREAM` → text, session id, usage, `provider == "claude_cli"`, `tool_calls == []`.
22. `test_cli_usage_limit_raises_provider_unavailable` — `LIMIT_STREAM`, returncode 1, clock 1767225000 → `ProviderUnavailable`, reason `usage_limit`, `retry_after == 600`.
23. `test_cli_auth_error_from_stderr` — stdout empty, stderr `"Invalid API key · Please run /login"`, rc 1 → reason `auth`.
24. `test_cli_timeout_maps_to_timeout` — `ProcessResult(-1, "", "", timed_out=True)`.
25. `test_cli_not_installed` — `resolve_command=lambda c: None` → `not_installed` and the runner was never called; a runner raising `FileNotFoundError` → `not_installed`.
26. `test_cli_missing_result_event_is_bad_response` — rc 0, only an init line.
27. `test_cli_rejects_tool_requests` — reason `tools_unsupported`; runner not called.
28. `test_cli_error_message_never_contains_prompt_or_stderr` — stderr echoes `"TOPSECRET-PROMPT"`, rc 2 → `cli_error`; `"TOPSECRET"` not in `str(exc)`.
29. `test_cli_check_reports_login_without_email` — fake `auth status` JSON with `"email": "me@example.com"`, `"orgName": "Org"` → `ok` True, detail contains `claude.ai` and `pro`, not `example.com` / `Org`; argv ends with `["auth", "status", "--json"]`.

**`tests/unit/test_process_runner.py`** (uses `sys.executable`, never `claude`)
30. `test_asyncio_runner_round_trips_stdin` — child uppercases stdin; returncode 0.
31. `test_asyncio_runner_timeout_kills_process_group` — child starts a grandchild `sleep`-loop that writes its pid to `tmp_path / "pid"`, then sleeps; `timeout=1.0` → `timed_out` True, the call returns in < 6 s, and within 3 s polling `os.kill(pid, 0)` raises `ProcessLookupError`.
32. `test_asyncio_runner_cancellation_kills_process` — run in a task, cancel after the pid file appears → `CancelledError`; the pid is gone (same polling).

**`tests/unit/test_openai_tools.py`**
33. `test_chat_sends_tools_and_parses_tool_calls` — body has `tools[0]["type"] == "function"`, `tool_choice == "auto"`, header `Authorization: Bearer <stored key>`, `private`/`session_id` not in body; response with `content: null` and a tool call whose `arguments` is a JSON string → `text == ""`, `ToolCall(name, arguments=dict)`, usage mapped, `provider` is the given name.
34. `test_message_conversion_for_tool_round_trip` — assistant tool call → JSON-string arguments; tool message → `tool_call_id`.
35. `test_key_is_read_from_secret_store_on_every_call` — change the stored key between two calls; headers differ.
36. `test_missing_key_is_not_configured_and_sends_nothing` — handler call count 0.
37. `test_http_status_mapping` — `pytest.mark.parametrize` over (401 `auth`), (403 `auth`), (402 `usage_limit`), (429 `rate_limit`), (429 with body containing `PerDay` → `usage_limit`), (400 `invalid_request`), (404 `invalid_request`), (500 `server_error`), (529 `rate_limit`); checks class and reason.
38. `test_retry_after_from_header_and_gemini_body` — header `Retry-After: 7` → 7.0; body `"retryDelay": "30s"` → 30.0.
39. `test_errors_never_contain_key_or_body_text` — key `sk-` + 24 chars; body message `"private user words"`; neither appears in `str(exc)`; the error code does.
40. `test_bad_response_and_bad_tool_arguments` — non-JSON body; `arguments: "{not json"` → `bad_response`.
41. `test_timeout_and_network_errors` — handler raises `httpx.ReadTimeout` → `timeout`; `httpx.ConnectError` → `network`.
42. `test_legacy_complete_still_works` — `complete(ModelRequest(...))` via `MockTransport` → `provider == "openai_compatible"`.
43. `test_check_uses_models_endpoint_without_tokens` — `GET …/models`; 200 → ok; 401 → not ok; no `/chat/completions` request made.

**`tests/unit/test_provider_config.py`**
44. `test_providers_config_defaults` — entries `claude_cli` (kind `claude_cli`) and `gemini_free` (preset `gemini`); cooldowns 60 / 3600.
45. `test_provider_entry_validation` — claude_cli with `base_url` rejected; openai_compatible without preset/base_url rejected; preset `"bogus"` rejected; entry key `"Bad Name"` rejected.
46. `test_preset_names_match_schema` — `set(typing.get_args(PresetName)) == set(PRESETS)`.
47. `test_presets_are_https_data_without_limits` — every `base_url` starts with `https://`; `dataclasses.fields(ProviderPreset)` names equal exactly the §5.4 field set.
48. `test_build_pool_resolves_preset_secret_model_and_disabled` — `gemini_free` → `OpenAICompatibleProvider` with base URL of the gemini preset, model `gemini-2.5-flash`, `secret_name == "gemini.api_key"`; a disabled entry is reported `disconnected`; building does no I/O (state dir not created).
49. `test_config_example_has_providers_section` — `load_config(Path("config.example.yaml"))` has both default entries.
50. `test_set_provider_entry_seeds_defaults_and_validates` — empty config file; add `groq` → file keeps `claude_cli` and `gemini_free` entries, order gains `groq`, mode `0o600`; an invalid update (claude_cli + base_url) raises `SettingsError` and leaves bytes unchanged.

**`tests/unit/test_provider_pool.py`**
51. `test_pool_uses_first_ready_provider`
52. `test_pool_falls_back_and_cools_down_on_rate_limit` — first raises `rate_limit` (no retry_after); second answers; a second request skips the first (its `calls` stays 1); after the clock moves 61 s the first is tried again.
53. `test_pool_cooldown_uses_retry_after_and_clamps` — `usage_limit` with `retry_after=600` → `cooldown_until == now + 600`; `retry_after=10**9` → clamped to 86400.
54. `test_pool_auth_error_marks_broken_until_connect`
55. `test_private_request_never_reaches_non_allowed_provider` — order `[gemini, claude]`, allowed `[claude]`; claude raises `usage_limit` → `AllProvidersFailed`; gemini `calls == 0`; attempts contain `("gemini", "private_blocked")`.
56. `test_private_request_without_allowed_provider_raises_privacy_blocked` — no provider called; reason `private_blocked`.
57. `test_pool_skips_providers_without_tools_for_tool_requests` — tools request skips the `supports_tools=False` provider; a plain request uses it.
58. `test_pool_runtime_disconnect_and_connect` — disconnect first → second answers and state `disconnected`; `connect` it again → it answers first again.
59. `test_pool_all_failed_lists_attempts_in_order` — message contains `a=missing` and `b=server_error`.
60. `test_pool_only_with_ignore_cooldown_clears_state_on_success`
61. `test_pool_result_provider_is_pool_name` — a provider returning `provider="x"` under name `y` → `"y"`.
62. `test_pool_logs_metadata_not_content` — `caplog` at INFO for `hive.providers`; the message text `"secret words"` does not appear in any record's `details`/message; `provider_call` does.
63. `test_cooldown_store_persists_with_private_mode` — two `CooldownStore` instances on one path share state; file mode `0o600`; expired entries return `None`; a corrupt file reads as empty.

**`tests/unit/test_models_cli.py`**
64. `test_cli_models_list_without_network_or_subprocess` — monkeypatch `asyncio.create_subprocess_exec` and `httpx.AsyncClient.send` to raise `AssertionError`; `main(["models", "list"])` returns 0; output has `claude_cli`, `gemini_free`, `missing` and `Private requests go only to: claude_cli`.
65. `test_cli_models_test_ok_with_fakes` — stored key; `MockTransport` answers `/models` and `/chat/completions` → exit 0, output has `OK   check` and `OK   reply`, never the key.
66. `test_cli_models_test_failure_exit_1` — `/chat/completions` returns 401 → output `FAIL reply  auth`; exit 1.
67. `test_cli_models_test_claude_with_fake_runner` — monkeypatch `default_resolve_command` (see §5.7) to return `"/fake/claude"`; `FakeRunner` serves auth status JSON then `OK_STREAM`; exit 0; both recorded argv start with `"/fake/claude"`.
68. `test_cli_models_connect_preset_reads_key_from_stdin` — `sys.stdin = io.StringIO("gsk-test-value-123\n")`; `models connect groq --stdin` → exit 0; `config.yaml` has `providers.entries.groq.preset == "groq"` and `groq` in `manager.provider_order`; secret `groq.api_key` stored; the value is in neither the output nor `config.yaml`; output has `Note: groq will not receive private requests`.
69. `test_cli_models_disconnect_then_connect_without_prompt` — key already stored; disconnect `gemini_free` → `enabled: false` in YAML and `list` shows `disconnected`; `connect gemini_free` (with `getpass` monkeypatched to raise) → enabled again.
70. `test_cli_models_connect_unknown_without_preset_exit_1`
71. `test_cli_models_presets_lists_all` — all four preset names appear.
72. `test_cli_models_help_runs` — `main(["models", "--help"])` raises `SystemExit` with code 0.

## 8. Done when

The checklist in [CODING_GUIDELINES.md §5](CODING_GUIDELINES.md#5-definition-of-done-check-every-box-in-your-final-report)
is complete, the full suite passes (112 existing + 72 new = 184), no file outside §4 changed,
and these work by hand in a temp dir (`export HIVE_CONFIG_DIR=$(mktemp -d)
HIVE_STATE_DIR=$(mktemp -d) HIVE_DATA_DIR=$(mktemp -d) HIVE_SECRET_BACKEND=file`):
`hive models presets`, `hive models list`, `hive models test claude_cli --no-call`,
`hive models disconnect gemini_free`, `hive models list` (shows `disconnected`),
`printf 'x\n' | hive models connect gemini_free --stdin`. The user runs the live checks that
spend quota (`hive models test claude_cli`, `hive models test gemini_free` with a real key)
before M1 is marked ✅.
