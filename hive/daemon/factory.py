"""Wire the daemon from configuration; every external dependency is injectable."""

from __future__ import annotations

import shutil
from typing import Awaitable, Callable

from hive.awareness.activity import DatabaseActivitySource
from hive.config.loader import load_config
from hive.config.schema import HiveConfig
from hive.daemon.brief import BriefPhraser, model_available
from hive.daemon.inbox import InboxStore
from hive.daemon.jobs import DaemonContext, OpportunityFinder, default_jobs
from hive.daemon.loop import ConfigWatcher, DaemonLoop
from hive.daemon.notify import (DesktopNotifier, InboxNotifier, Notifier,
                                NotificationDispatcher)
from hive.daemon.state import DaemonStateStore
from hive.models.factory import build_pool
from hive.models.pool import ProviderPool
from hive.models.process import AsyncioProcessRunner, ProcessRunner
from hive.paths import HivePaths
from hive.register.service import open_register
from hive.register.timeutil import Clock, system_clock
from hive.settings.secrets import SecretStore, open_secret_store


def build_daemon(config: HiveConfig, base_paths: HivePaths, paths: HivePaths, *,
                 max_ticks: int | None = None, clock: Clock = system_clock,
                 sleep: Callable[[float], Awaitable[None]] | None = None,
                 runner: ProcessRunner | None = None,
                 which: Callable[[str], str | None] = shutil.which,
                 secret_store: SecretStore | None = None,
                 pool_factory: Callable[[HiveConfig], ProviderPool] | None = None,
                 opportunity_finder: OpportunityFinder | None = None,
                 handle_signals: bool = True) -> DaemonLoop:
    db = paths.database_file
    state = DaemonStateStore(db)
    inbox = InboxStore(db, clock=clock)
    notifiers: dict[str, Notifier] = {
        "desktop": DesktopNotifier(runner or AsyncioProcessRunner(), which=which),
        "chat": InboxNotifier(inbox)}
    cache: list[SecretStore] = []

    def _store() -> SecretStore:
        if secret_store is not None:
            return secret_store
        if not cache:
            cache.append(open_secret_store(base_paths.config_dir))
        return cache[0]

    phraser = BriefPhraser(
        pool_factory=pool_factory or (lambda cfg: build_pool(
            cfg, paths, secret_store=_store(), runner=runner)),
        available=lambda cfg: model_available(cfg, secret_store=_store, which=which))
    ctx = DaemonContext(
        paths=paths, state=state, inbox=inbox,
        dispatcher=NotificationDispatcher(notifiers, inbox, state),
        register=lambda cfg: open_register(cfg, paths, clock=clock),
        activity=DatabaseActivitySource(db), phraser=phraser)
    watcher = ConfigWatcher(base_paths.config_file, lambda: load_config(paths=base_paths), config)
    return DaemonLoop(default_jobs(ctx, opportunity_finder=opportunity_finder), state=state,
                      config=watcher, clock=clock, sleep=sleep, handle_signals=handle_signals,
                      max_ticks=max_ticks)
