"""Tests for `hive daemon`, `hive inbox` and the inbox digest in `hive manager` (fakes only)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from hive.cli.app import _parser, main
from hive.cli.daemon import handle
from hive.cli.manager import handle as manager_handle, run_repl
from hive.config.schema import HiveConfig
from hive.daemon.inbox import InboxStore
from hive.daemon.jobs import DaemonJob
from hive.daemon.lock import InstanceLock, lock_path, probe_lock
from hive.daemon.loop import ConfigWatcher, DaemonLoop
from hive.daemon.state import DaemonStateStore, Heartbeat
from hive.manager.loop import ManagerReply
from hive.paths import HivePaths, resolve_paths

UTC = timezone.utc
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeSleep:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock

    async def __call__(self, seconds: float) -> None:
        self.clock.advance(seconds=seconds)


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIVE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HIVE_SECRET_BACKEND", "file")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("no process may be started")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)


class FakeJob(DaemonJob):
    name = "fake"

    def __init__(self) -> None:
        self.runs = 0

    def interval_seconds(self, config: HiveConfig) -> float:
        return 30

    async def run(self, now: datetime, config: HiveConfig) -> str:
        self.runs += 1
        return "ok"


def run_handle(argv: list[str], *, clock: FakeClock | None = None, **kwargs: Any
               ) -> tuple[int, str]:
    paths = resolve_paths()
    buffer = io.StringIO()
    args = _parser().parse_args(argv)
    code = handle(args, HiveConfig(), paths, paths, Console(file=buffer, width=200),
                  clock=clock or FakeClock(T0), **kwargs)
    return code, buffer.getvalue()


def test_daemon_and_inbox_help_runs() -> None:
    for argv in (["daemon", "--help"], ["inbox", "--help"], ["daemon", "install", "--help"]):
        with pytest.raises(SystemExit) as info:
            main(argv)
        assert info.value.code == 0


def test_daemon_install_cli_writes_unit_and_prints_steps(tmp_path: Path,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["daemon", "install"]) == 0
    unit = tmp_path / "xdg" / "systemd" / "user" / "hive-daemon.service"
    assert "-m hive daemon run" in unit.read_text()
    out = capsys.readouterr().out
    assert "systemctl --user enable --now hive-daemon.service" in out
    assert "loginctl enable-linger" in out
    assert main(["daemon", "uninstall"]) == 0
    assert not unit.exists()


def test_daemon_run_cli_already_running_exit_3(capsys: pytest.CaptureFixture[str]) -> None:
    with InstanceLock(lock_path(resolve_paths().state_dir), pid=4242):
        assert main(["daemon", "run", "--once"]) == 3
    assert "already running" in capsys.readouterr().err


def test_daemon_run_cli_with_injected_loop() -> None:
    seen: dict[str, Any] = {}
    job = FakeJob()

    def factory(config: HiveConfig, base: HivePaths, paths: HivePaths, *,
                max_ticks: int | None = None) -> DaemonLoop:
        seen["max_ticks"] = max_ticks
        clock = FakeClock(T0)
        return DaemonLoop([job], state=DaemonStateStore(paths.database_file),
                          config=ConfigWatcher(base.config_file, HiveConfig, config),
                          clock=clock, sleep=FakeSleep(clock), handle_signals=False,
                          max_ticks=max_ticks)

    code, out = run_handle(["daemon", "run", "--once"], daemon_factory=factory)
    assert code == 0 and seen["max_ticks"] == 1 and job.runs == 1
    assert "Hive daemon started" in out and "Hive daemon stopped." in out
    assert probe_lock(lock_path(resolve_paths().state_dir))[0] is False


def test_daemon_status_cli_output_and_exit_codes() -> None:
    code, out = run_handle(["daemon", "status"])
    assert code == 3 and "Daemon: stopped" in out
    code, out = run_handle(["daemon", "status", "--json"])
    assert code == 3 and json.loads(out)["state"] == "stopped"
    paths = resolve_paths()
    store = DaemonStateStore(paths.database_file)
    with InstanceLock(lock_path(paths.state_dir), pid=4242):
        fresh = Heartbeat(pid=4242, started_at=T0, last_tick_at=T0 - timedelta(seconds=5),
                          ticks=1, state="running")
        store.write_heartbeat(fresh, now=T0)
        code, out = run_handle(["daemon", "status"])
        assert code == 0 and "Daemon: running (pid 4242)" in out
        old = fresh.model_copy(update={"last_tick_at": T0 - timedelta(hours=1)})
        store.write_heartbeat(old, now=T0)
        code, out = run_handle(["daemon", "status"])
        assert code == 4 and "Daemon: stale" in out


def test_inbox_cli_list_read_clear(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["inbox", "list"]) == 0
    assert "No unread messages." in capsys.readouterr().out
    store = InboxStore(resolve_paths().database_file)
    store.add("system", "First title", "First body", "system:one")
    store.add("system", "Second title", "Second body", "system:two")
    first = next(m for m in store.list() if m.title == "First title")
    second = next(m for m in store.list() if m.title == "Second title")
    assert main(["inbox"]) == 0
    out = capsys.readouterr().out
    assert first.short_id in out and second.short_id in out and "*" in out
    assert main(["inbox", "read", first.short_id]) == 0
    out = capsys.readouterr().out
    assert "First title" in out and "First body" in out
    assert [m.title for m in store.list(unread_only=True)] == ["Second title"]
    assert main(["inbox", "read"]) == 0
    out = capsys.readouterr().out
    assert "Second title" in out and "Second body" in out and store.unread_count() == 0
    assert main(["inbox", "clear"]) == 0
    assert "Removed 2 read message(s)." in capsys.readouterr().out
    store.add("system", "Third", "b", "system:three")
    assert main(["inbox", "clear", "--all"]) == 1
    assert "Refusing to remove unread messages without --yes" in capsys.readouterr().err
    assert main(["inbox", "read", "zz"]) == 1
    assert "Error:" in capsys.readouterr().err
    assert main(["inbox", "clear", "--all", "--yes"]) == 0
    assert "Removed 1 message(s)." in capsys.readouterr().out


def test_inbox_text_printed_verbatim(capsys: pytest.CaptureFixture[str]) -> None:
    InboxStore(resolve_paths().database_file).add("system", "[bold]x[/bold]", "b", "system:md")
    assert main(["inbox", "list"]) == 0
    assert "[bold]x[/bold]" in capsys.readouterr().out


class FakeManager:
    conversation = "main"

    async def ask(self, text: str) -> ManagerReply:
        return ManagerReply(text=f"Reply to {text}", provider="x", conversation="main", steps=1,
                            tools_used=[], asked_user=False, finish_reason="reply")

    def reset(self) -> int:
        return 0


def test_manager_ask_shows_inbox_digest() -> None:
    paths = resolve_paths()
    store = InboxStore(paths.database_file)
    store.add("system", "Wake up", "b", "system:wake")
    buffer = io.StringIO()
    args = _parser().parse_args(["manager", "ask", "hi"])
    code = manager_handle(args, HiveConfig(), paths, paths, Console(file=buffer, width=200),
                          manager=FakeManager())  # type: ignore[arg-type]
    out = buffer.getvalue()
    assert code == 0 and out.index("Reply to hi") < out.index("Inbox (1 unread):")
    assert "Wake up" in out
    buffer = io.StringIO()
    args = _parser().parse_args(["manager", "ask", "hi", "--json"])
    manager_handle(args, HiveConfig(), paths, paths, Console(file=buffer, width=200),
                   manager=FakeManager())  # type: ignore[arg-type]
    assert json.loads(buffer.getvalue())["text"] == "Reply to hi"
    assert store.unread_count() == 1


def test_manager_chat_shows_new_inbox_messages() -> None:
    store = InboxStore(resolve_paths().database_file)
    store.add("system", "Message one", "b", "system:one")
    answers = iter(["hello", "again", "/exit"])
    prompts: list[str] = []

    def input_fn(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 2:
            store.add("system", "Message two", "b", "system:two")
        return next(answers)

    buffer = io.StringIO()
    code = asyncio.run(run_repl(FakeManager(), Console(file=buffer, width=200),  # type: ignore[arg-type]
                                input_fn, inbox=store))
    out = buffer.getvalue()
    assert code == 0
    assert out.count("Message one") == 1 and out.count("Message two") == 1
    assert out.count("Inbox (") == 2 and "Inbox (2 unread):" in out
