"""CLI for `hive models`: list, test, connect, disconnect and presets."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import time
from datetime import datetime

import httpx
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table
from rich.text import Text

from hive.config.schema import HiveConfig, ProviderEntryConfig
from hive.core.errors import AllProvidersFailed, ProviderError, SecretStoreError, SettingsError
from hive.models.chat import ChatMessage, ChatRequest
from hive.models.factory import build_pool, provider_secret_name, resolve_model
from hive.models.pool import ProviderPool
from hive.models.presets import PRESETS
from hive.models.process import ProcessRunner
from hive.models.provider_settings import set_provider_entry, set_provider_enabled
from hive.paths import HivePaths
from hive.settings.secrets import SecretStore, mask_secret, open_secret_store
from hive.settings.store import SettingsFile, format_validation_error

TEST_PROMPT = "Reply with the single word: OK"


def install_parsers(commands: argparse._SubParsersAction) -> None:
    models = commands.add_parser("models", help="Manage model providers (Claude CLI, API presets)")
    sub = models.add_subparsers(dest="models_command", required=True)
    sub.add_parser("list", help="List providers, their state and key status")
    test = sub.add_parser("test", help="Check a provider and ask it for one short reply")
    test.add_argument("name")
    test.add_argument("--no-call", action="store_true", help="Only run the health check")
    connect = sub.add_parser("connect", help="Add or enable a provider (key via prompt or stdin)")
    connect.add_argument("name")
    connect.add_argument("--preset", choices=sorted(PRESETS))
    connect.add_argument("--base-url")
    connect.add_argument("--model")
    connect.add_argument("--kind", choices=["claude_cli", "openai_compatible"])
    connect.add_argument("--stdin", action="store_true", help="Read the API key from stdin")
    sub.add_parser("disconnect", help="Disable a provider (its key is kept)").add_argument("name")
    sub.add_parser("presets", help="Show the built-in provider presets")


def _print(console: Console, text: str) -> None:
    console.print(text, markup=False, highlight=False)


def _key_status(entry: ProviderEntryConfig | None, name: str,
                names: list[str] | None) -> str:
    if entry is None or entry.kind == "claude_cli":
        return "-"
    if names is None:
        return "error"
    return "set" if provider_secret_name(name, entry) in names else "missing"


def _state_text(state: str, reason: str | None, until: float | None) -> str:
    if state == "cooldown" and until is not None:
        return f"cooldown until {datetime.fromtimestamp(until):%H:%M} ({reason})"
    if state == "broken":
        return f"broken ({reason})"
    return state


def _list(config: HiveConfig, base_paths: HivePaths, paths: HivePaths, console: Console,
          secret_store: SecretStore | None) -> int:
    names: list[str] | None
    try:
        store = secret_store or open_secret_store(base_paths.config_dir)
        names = store.names()
    except SecretStoreError:
        names = None
    pool = build_pool(config, paths, secret_store=secret_store or _NullStore())
    order = pool.order
    table = Table(title="Model providers")
    for column in ("#", "Name", "Kind", "Model", "State", "Private", "Tools", "Key"):
        table.add_column(column, overflow="fold",
                         no_wrap=column in {"Name", "State", "Key"})
    for state in pool.states():
        entry = config.providers.entries.get(state.name)
        position = str(order.index(state.name) + 1) if state.name in order else "-"
        model = (resolve_model(entry) or "default") if entry is not None else "-"
        tools = "-" if state.supports_tools is None else ("yes" if state.supports_tools else "no")
        cells = [position, state.name, entry.kind if entry else "-", model,
                 _state_text(state.state, state.reason, state.cooldown_until),
                 "yes" if state.private_allowed else "no", tools,
                 _key_status(entry, state.name, names)]
        table.add_row(*(Text(cell) for cell in cells))
    console.print(table, markup=False, highlight=False)
    allowed = ", ".join(config.privacy.allowed_private_providers) or "none"
    _print(console, f"Private requests go only to: {allowed}")
    return 0


class _NullStore(SecretStore):
    """Placeholder store for building a pool that will never be called."""

    backend_name = "none"

    def get(self, name: str) -> str | None:
        return None

    def set(self, name: str, value: str) -> None:
        raise SecretStoreError("No secret store")

    def delete(self, name: str) -> bool:
        return False

    def names(self) -> list[str]:
        return []

    def healthcheck(self) -> str:
        return "none"


async def _test_async(pool: ProviderPool, name: str, no_call: bool, console: Console) -> int:
    failed = False
    provider = pool.provider(name)
    assert provider is not None
    status = await provider.check()
    _print(console, f"{'OK  ' if status.ok else 'FAIL'} check  {status.detail}")
    failed = not status.ok
    if no_call:
        return 1 if failed else 0
    request = ChatRequest(messages=[ChatMessage(role="user", content=TEST_PROMPT)], max_tokens=16)
    started = time.monotonic()
    try:
        result = await pool.chat(request, only=name, ignore_cooldown=True)
    except AllProvidersFailed as exc:
        error = pool.last_errors.get(name)
        if error is not None:
            _print(console, f"FAIL reply  {error.reason}: {error}")
        else:
            reasons = ", ".join(reason for _, reason in exc.attempts)
            _print(console, f"FAIL reply  {reasons}")
        return 1
    elapsed = time.monotonic() - started
    _print(console, f"OK   reply  {result.model or 'default'} in {elapsed:.1f}s "
                    f"(tokens in={result.usage.input_tokens} out={result.usage.output_tokens})")
    return 1 if failed else 0


def _test(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths,
          paths: HivePaths, console: Console, secret_store: SecretStore | None,
          runner: ProcessRunner | None, transport: httpx.AsyncBaseTransport | None) -> int:
    entry = config.providers.entries.get(args.name)
    if entry is None:
        raise SettingsError(f"Unknown provider '{args.name}'")
    if not entry.enabled:
        _print(console, f"FAIL check  disconnected (run: hive models connect {args.name})")
        return 1
    store = secret_store or open_secret_store(base_paths.config_dir)
    pool = build_pool(config, paths, secret_store=store, runner=runner, transport=transport)
    return asyncio.run(_test_async(pool, args.name, args.no_call, console))


def _read_key(args: argparse.Namespace, secret_name: str) -> str:
    if args.stdin:
        return sys.stdin.readline()
    return getpass.getpass(f"API key for {args.name} ({secret_name}): ")


def _connect(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths,
             console: Console, secret_store: SecretStore | None) -> int:
    name = args.name
    existing = config.providers.entries.get(name)
    kind = args.kind or (existing.kind if existing else
                         ("claude_cli" if name == "claude_cli" else "openai_compatible"))
    updates: dict[str, object] = {"kind": kind, "enabled": True}
    for key, value in (("preset", args.preset), ("base_url", args.base_url),
                       ("model", args.model)):
        if value is not None:
            updates[key] = value
    if kind == "claude_cli" and (args.preset or args.base_url):
        raise SettingsError("claude_cli does not use --preset or --base-url")
    if (kind == "openai_compatible" and existing is None
            and not args.preset and not args.base_url):
        if name in PRESETS:
            updates["preset"] = name
        else:
            raise SettingsError(
                f"Unknown provider '{name}'. Use --preset ({', '.join(sorted(PRESETS))}) "
                "or --base-url")
    merged = dict(existing.model_dump(mode="json", exclude_none=True)) if existing else {}
    merged.update(updates)
    try:
        would_be = ProviderEntryConfig.model_validate(merged)
    except ValidationError as exc:
        raise SettingsError(f"Invalid provider {name}: {format_validation_error(exc)}") from exc
    stored_secret: str | None = None
    if kind == "openai_compatible":
        store = secret_store or open_secret_store(base_paths.config_dir)
        secret_name = provider_secret_name(name, would_be)
        if secret_name not in store.names():
            store.set(secret_name, _read_key(args, secret_name))
            stored_secret = secret_name
    entry = set_provider_entry(SettingsFile(base_paths.config_file), name, updates)
    _print(console, f"Connected {name} ({entry.kind}, model {resolve_model(entry) or 'default'})")
    if stored_secret:
        _print(console, f"Stored secret {stored_secret}: {mask_secret('x')}")
    if name not in config.privacy.allowed_private_providers:
        _print(console, f"Note: {name} will not receive private requests "
                        "(privacy.allowed_private_providers)")
    _print(console, f"Test it with: hive models test {name}")
    return 0


def _presets(console: Console) -> int:
    table = Table(title="Presets")
    for column in ("Preset", "Base URL", "Default model", "Free tier", "Get a key"):
        table.add_column(column, overflow="fold")
    for preset in PRESETS.values():
        table.add_row(*(Text(cell) for cell in (
            preset.name, preset.base_url, preset.default_model,
            "yes" if preset.free_tier else "no", preset.key_url)))
    console.print(table, markup=False, highlight=False)
    for preset in PRESETS.values():
        _print(console, f"{preset.name}: {preset.notes}")
    return 0


def handle(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths,
           paths: HivePaths, console: Console, *,
           secret_store: SecretStore | None = None,
           runner: ProcessRunner | None = None,
           transport: httpx.AsyncBaseTransport | None = None) -> int:
    command = args.models_command
    if command == "list":
        return _list(config, base_paths, paths, console, secret_store)
    if command == "test":
        return _test(args, config, base_paths, paths, console, secret_store, runner, transport)
    if command == "connect":
        return _connect(args, config, base_paths, console, secret_store)
    if command == "disconnect":
        set_provider_enabled(SettingsFile(base_paths.config_file), args.name, False)
        _print(console, f"Disconnected {args.name}. Reconnect with: hive models connect {args.name}")
        return 0
    return _presets(console)
