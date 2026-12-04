"""Build the manager, its tool context and the sub-agent runtime from configuration."""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Callable

import httpx

from hive.agents.jobs import JobLauncher, ProcessLauncher, SubagentDispatcher, SubagentJobStore
from hive.agents.registry import AgentRegistry
from hive.agents.runtime import SubagentRuntime
from hive.agents.scheduler import LockStore, Scheduler
from hive.agents.subagent import default_subagents
from hive.awareness.activity import DatabaseActivitySource
from hive.awareness.snapshot import build_situation_snapshot, render_snapshot
from hive.config.schema import HiveConfig
from hive.core.models import utc_now
from hive.manager.loop import Manager
from hive.manager.mcp_config import mcp_tool_names, write_mcp_config
from hive.manager.prompt import load_system_prompt
from hive.manager.registry import ToolContext
from hive.manager.store import ConversationStore
from hive.manager.tools import build_registry
from hive.models.factory import build_pool
from hive.models.process import ProcessRunner
from hive.observability.audit import AuditLog
from hive.os_adapters.detector import detect_distro
from hive.paths import HivePaths
from hive.register.service import open_register
from hive.settings.secrets import SecretStore, open_secret_store

SNAPSHOT_FALLBACK = "Situation: unavailable"


def build_dispatcher(config: HiveConfig, base_paths: HivePaths, paths: HivePaths, *,
                     launcher: JobLauncher | None = None,
                     clock: Callable[[], datetime] = utc_now) -> SubagentDispatcher:
    sub = config.subagents
    return SubagentDispatcher(
        SubagentJobStore(paths.database_file), launcher or ProcessLauncher(base_paths, paths),
        max_pending=sub.max_pending_jobs,
        stale_after_seconds=sub.timeout_seconds + sub.queue_wait_seconds + 120, clock=clock)


def build_tool_context(config: HiveConfig, base_paths: HivePaths, paths: HivePaths, *,
                       launcher: JobLauncher | None = None,
                       clock: Callable[[], datetime] = utc_now,
                       distro: Callable[[], str] | None = None) -> ToolContext:
    register = open_register(config, paths)
    jobs = build_dispatcher(config, base_paths, paths, launcher=launcher, clock=clock)
    activity = DatabaseActivitySource(paths.database_file)
    return ToolContext(
        config=config, paths=paths, register=register, jobs=jobs,
        snapshot=lambda: render_snapshot(build_situation_snapshot(register, activity=activity),
                                         max_chars=config.awareness.snapshot_max_chars),
        distro=distro or detect_distro, audit=AuditLog(paths.state_dir / "audit.jsonl"))


def build_manager(config: HiveConfig, base_paths: HivePaths, paths: HivePaths, *,
                  conversation: str = "main", secret_store: SecretStore | None = None,
                  runner: ProcessRunner | None = None,
                  transport: httpx.AsyncBaseTransport | None = None,
                  launcher: JobLauncher | None = None,
                  python: str = sys.executable) -> Manager:
    registry = build_registry()
    ctx = build_tool_context(config, base_paths, paths, launcher=launcher)
    mcp_path = write_mcp_config(base_paths, paths, python=python)
    pool = build_pool(config, paths,
                      secret_store=secret_store or open_secret_store(base_paths.config_dir),
                      runner=runner, transport=transport, mcp_config=mcp_path,
                      allowed_tools=mcp_tool_names(registry))
    return Manager(pool=pool, registry=registry, ctx=ctx,
                   store=ConversationStore(paths.database_file), config=config,
                   system_prompt=load_system_prompt(), conversation=conversation)


def build_subagent_runtime(config: HiveConfig, base_paths: HivePaths, paths: HivePaths, *,
                           secret_store: SecretStore | None = None,
                           runner: ProcessRunner | None = None,
                           transport: httpx.AsyncBaseTransport | None = None
                           ) -> SubagentRuntime:
    pool = build_pool(config, paths,
                      secret_store=secret_store or open_secret_store(base_paths.config_dir),
                      runner=runner, transport=transport)      # no MCP: sub-agents get no tools
    db = paths.database_file
    sub, multi = config.subagents, config.multi_agent
    return SubagentRuntime(
        SubagentJobStore(db), pool, subagents=default_subagents(), order=sub.provider_order,
        locks=LockStore(db), agents=AgentRegistry(db),
        scheduler=Scheduler(max_active=multi.max_active_agents,
                            max_executing=multi.max_executing_agents),
        max_slots=multi.max_active_agents, timeout_seconds=sub.timeout_seconds,
        queue_wait_seconds=sub.queue_wait_seconds, workspace_root=paths.state_dir / "subagents")
