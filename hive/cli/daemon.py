"""`hive daemon run|status|install|uninstall` and `hive inbox list|read|clear`."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Callable, Mapping

from rich.console import Console

from hive.config.schema import HiveConfig
from hive.core.errors import DaemonError
from hive.daemon.factory import build_daemon
from hive.daemon.inbox import InboxMessage, InboxStore
from hive.daemon.lock import InstanceLock, lock_path
from hive.daemon.loop import DaemonLoop
from hive.daemon.status import STATUS_EXIT, read_status, render_status
from hive.daemon.systemd import (install_steps_text, install_unit, render_unit, uninstall_steps_text,
                                 uninstall_unit, unit_environment, unit_path)
from hive.observability.logger import configure_logger
from hive.paths import HivePaths
from hive.register.timeutil import Clock, format_local, resolve_timezone, system_clock, to_utc

DEFAULT_LIMIT = 50


def install_parsers(commands: argparse._SubParsersAction) -> None:
    daemon = commands.add_parser("daemon", help="Background awareness daemon")
    sub = daemon.add_subparsers(dest="daemon_command", required=True)
    run = sub.add_parser("run", help="Run the awareness daemon in the foreground")
    run.add_argument("--once", action="store_true")
    status = sub.add_parser("status", help="Show whether the daemon is running")
    status.add_argument("--json", action="store_true")
    install = sub.add_parser("install", help="Write the systemd user unit (does not run systemctl)")
    install.add_argument("--force", action="store_true")
    uninstall = sub.add_parser("uninstall",
                               help="Remove the systemd user unit (does not run systemctl)")
    uninstall.add_argument("--force", action="store_true")
    inbox = commands.add_parser("inbox", help="Messages the daemon left for you")
    inbox_sub = inbox.add_subparsers(dest="inbox_command", required=False)
    ilist = inbox_sub.add_parser("list", help="List inbox messages")
    ilist.add_argument("--all", action="store_true")
    ilist.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ilist.add_argument("--json", action="store_true")
    iread = inbox_sub.add_parser("read", help="Show messages and mark them read")
    iread.add_argument("id", nargs="?")
    iclear = inbox_sub.add_parser("clear", help="Remove read messages")
    iclear.add_argument("--all", action="store_true")
    iclear.add_argument("--yes", action="store_true")


def _out(console: Console, text: str) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _run(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths, paths: HivePaths,
         console: Console, daemon_factory: Callable[..., DaemonLoop] | None) -> int:
    configure_logger(paths.logs_dir)
    lock = InstanceLock(lock_path(paths.state_dir))
    try:
        lock.acquire()
    except DaemonError as exc:
        if exc.code != "already_running":
            raise
        Console(stderr=True).print(f"Error: {exc}", markup=False, highlight=False)
        return 3
    try:
        loop = (daemon_factory or build_daemon)(config, base_paths, paths,
                                                max_ticks=1 if args.once else None)
        _out(console, f"Hive daemon started (pid {os.getpid()}, "
                      f"tick {config.daemon.tick_seconds}s). Stop with Ctrl+C.")
        code = asyncio.run(loop.run())
        _out(console, "Hive daemon stopped.")
        return code
    finally:
        lock.release()


def _handle_daemon(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths,
                   paths: HivePaths, console: Console, daemon_factory: Callable[..., DaemonLoop] | None,
                   environ: Mapping[str, str] | None, home: Path | None, clock: Clock,
                   python: str) -> int:
    command = args.daemon_command
    now = to_utc(clock())
    if command == "run":
        return _run(args, config, base_paths, paths, console, daemon_factory)
    if command == "status":
        st = read_status(config, paths, now=now, environ=environ, home=home)
        if args.json:
            _out(console, json.dumps(st.model_dump(mode="json"), ensure_ascii=False))
        else:
            _out(console, render_status(st, tz=resolve_timezone(config.core.timezone), now=now))
        return STATUS_EXIT[st.state]
    target = unit_path(environ=environ, home=home)
    if command == "install":
        env = os.environ if environ is None else environ
        text = render_unit(python=python, environment=unit_environment(base_paths, env),
                           restart_seconds=config.daemon.restart_seconds)
        _out(console, install_steps_text(install_unit(text, target, force=args.force)))
        return 0
    removed = uninstall_unit(target, force=args.force)
    _out(console, uninstall_steps_text(target, removed))
    return 0


def _line(m: InboxMessage, tz: object, now: object) -> str:
    when = format_local(m.created_at, tz, now=now)  # type: ignore[arg-type]
    return f"{m.short_id}  {'*' if m.read_at is None else ' '} {when:<16}  {m.kind:<11}  {m.title}"


def _show(console: Console, m: InboxMessage, tz: object, now: object) -> None:
    _out(console, m.title)
    _out(console, f"{format_local(m.created_at, tz, now=now)} · {m.kind}")  # type: ignore[arg-type]
    _out(console, "")
    _out(console, m.body)


def _handle_inbox(args: argparse.Namespace, config: HiveConfig, paths: HivePaths,
                  console: Console, clock: Clock) -> int:
    store = InboxStore(paths.database_file, clock=clock)
    tz, now = resolve_timezone(config.core.timezone), to_utc(clock())
    command = getattr(args, "inbox_command", None) or "list"
    if command == "list":
        show_all = getattr(args, "all", False)
        msgs = store.list(unread_only=not show_all, limit=getattr(args, "limit", DEFAULT_LIMIT))
        if getattr(args, "json", False):
            _out(console, json.dumps([m.model_dump(mode="json") for m in msgs],
                                     ensure_ascii=False))
        elif not msgs:
            _out(console, "Inbox is empty." if show_all else "No unread messages.")
        else:
            for m in msgs:
                _out(console, _line(m, tz, now))
        return 0
    if command == "read":
        if args.id:
            m = store.get(args.id)
            _show(console, m, tz, now)
            store.mark_read([m.message_id])
            return 0
        unread = list(reversed(store.list(unread_only=True, limit=200)))
        if not unread:
            _out(console, "No unread messages.")
            return 0
        for index, m in enumerate(unread):
            if index:
                _out(console, "----")
            _show(console, m, tz, now)
        store.mark_read([m.message_id for m in unread])
        return 0
    if args.all and not args.yes:
        raise DaemonError("Refusing to remove unread messages without --yes")
    n = store.clear(include_unread=args.all)
    _out(console, f"Removed {n} message(s)." if args.all else f"Removed {n} read message(s).")
    return 0


def handle(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths, paths: HivePaths,
           console: Console, *, daemon_factory: Callable[..., DaemonLoop] | None = None,
           environ: Mapping[str, str] | None = None, home: Path | None = None,
           clock: Clock = system_clock, python: str = sys.executable) -> int:
    if args.command == "inbox":
        return _handle_inbox(args, config, paths, console, clock)
    return _handle_daemon(args, config, base_paths, paths, console, daemon_factory, environ,
                          home, clock, python)
