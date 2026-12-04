"""Build providers and the `ProviderPool` from configuration (construction does no I/O)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Sequence

import httpx

from hive.config.schema import HiveConfig, ProviderEntryConfig
from hive.models.chat import ChatProvider
from hive.models.claude_cli_provider import DEFAULT_TIMEOUT_SECONDS, ClaudeCliProvider
from hive.models.cooldown import CooldownStore
from hive.models.openai_compatible_provider import OpenAICompatibleProvider
from hive.models.pool import ProviderPool
from hive.models.presets import get_preset
from hive.models.process import ProcessRunner
from hive.paths import HivePaths
from hive.settings.secrets import SecretStore

CLAUDE_WORKDIR = "claude_cli"                  # under paths.state_dir
COOLDOWN_FILE = "provider_cooldowns.json"      # under paths.state_dir


def provider_secret_name(name: str, entry: ProviderEntryConfig) -> str:
    return entry.api_key_secret or f"{entry.preset or name}.api_key"


def resolve_base_url(entry: ProviderEntryConfig) -> str:
    if entry.base_url is not None:
        return str(entry.base_url).rstrip("/")
    assert entry.preset is not None
    return get_preset(entry.preset).base_url


def resolve_model(entry: ProviderEntryConfig) -> str | None:
    if entry.model:
        return entry.model
    if entry.preset:
        return get_preset(entry.preset).default_model
    return None


def build_provider(name: str, entry: ProviderEntryConfig, *, config: HiveConfig,
                   paths: HivePaths, secret_store: SecretStore,
                   runner: ProcessRunner | None = None,
                   transport: httpx.AsyncBaseTransport | None = None,
                   mcp_config: Path | None = None,
                   allowed_tools: Sequence[str] = ()) -> ChatProvider:
    if entry.kind == "claude_cli":
        return ClaudeCliProvider(
            name, command=entry.command, model=entry.model,
            workdir=paths.state_dir / CLAUDE_WORKDIR,
            timeout=entry.timeout_seconds or DEFAULT_TIMEOUT_SECONDS, runner=runner,
            mcp_config=mcp_config, allowed_tools=allowed_tools)
    preset = get_preset(entry.preset) if entry.preset else None
    return OpenAICompatibleProvider(
        resolve_base_url(entry), None,
        timeout=entry.timeout_seconds or config.timeouts.llm_request_seconds,
        name=name, model=resolve_model(entry), secret_store=secret_store,
        secret_name=provider_secret_name(name, entry),
        extra_headers=dict(preset.extra_headers) if preset else None, transport=transport)


def build_pool(config: HiveConfig, paths: HivePaths, *, secret_store: SecretStore,
               runner: ProcessRunner | None = None,
               transport: httpx.AsyncBaseTransport | None = None,
               clock: Callable[[], float] = time.time,
               mcp_config: Path | None = None,
               allowed_tools: Sequence[str] = ()) -> ProviderPool:
    providers: dict[str, ChatProvider] = {}
    disconnected: list[str] = []
    for name, entry in config.providers.entries.items():
        if entry.enabled:
            providers[name] = build_provider(name, entry, config=config, paths=paths,
                                             secret_store=secret_store, runner=runner,
                                             transport=transport, mcp_config=mcp_config,
                                             allowed_tools=allowed_tools)
        else:
            disconnected.append(name)
    return ProviderPool(
        providers, order=config.manager.provider_order,
        allowed_private=config.privacy.allowed_private_providers, disconnected=disconnected,
        cooldowns=CooldownStore(paths.state_dir / COOLDOWN_FILE),
        rate_limit_cooldown=config.providers.rate_limit_cooldown_seconds,
        usage_limit_cooldown=config.providers.usage_limit_cooldown_seconds,
        max_concurrent=config.multi_agent.max_cloud_llm_requests, clock=clock)
