"""Tests for the daemon loop, config watcher and the inform-only guarantee (fakes only)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest

import hive.daemon
from hive.config.loader import load_config
from hive.config.schema import HiveConfig
from hive.daemon.jobs import DaemonJob
from hive.daemon.loop import ConfigWatcher, DaemonLoop
from hive.daemon.state import DaemonStateStore, read_heartbeat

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
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.advance(seconds=seconds)


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def captured() -> Iterator[Capture]:
    logger = logging.getLogger("hive.daemon")
    handler, old = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old)


class FakeJob(DaemonJob):
    def __init__(self, name: str, interval: float, script: list[Any] | None = None) -> None:
        self.name = name  # type: ignore[misc]
        self.interval = interval
        self.script = list(script or [])
        self.runs = 0

    def interval_seconds(self, config: HiveConfig) -> float:
        return self.interval

    async def run(self, now: datetime, config: HiveConfig) -> str:
        self.runs += 1
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                return await item()
        return "ok"


def make_loop(tmp_path: Path, jobs: list[DaemonJob], clock: FakeClock | None = None, *,
              sleep: Any = None, config: ConfigWatcher | None = None, **kwargs: Any
              ) -> tuple[DaemonLoop, FakeClock, DaemonStateStore]:
    clock = clock or FakeClock(T0)
    state = DaemonStateStore(tmp_path / "hive.db")
    watcher = config or ConfigWatcher(tmp_path / "config.yaml", HiveConfig, HiveConfig())
    loop = DaemonLoop(jobs, state=state, config=watcher, clock=clock, sleep=sleep, pid=4321,
                      handle_signals=kwargs.pop("handle_signals", False), **kwargs)
    return loop, clock, state


def test_loop_runs_jobs_on_interval(tmp_path: Path) -> None:
    a, b = FakeJob("a", 30), FakeJob("b", 600)
    clock = FakeClock(T0)
    sleep = FakeSleep(clock)
    loop, _, _ = make_loop(tmp_path, [a, b], clock, sleep=sleep, max_ticks=25)
    assert asyncio.run(loop.run()) == 0
    assert (a.runs, b.runs) == (25, 2)
    assert sleep.calls == [30] * 24
    with pytest.raises(ValueError):
        make_loop(tmp_path, [FakeJob("a", 1), FakeJob("a", 1)])


def test_job_exception_does_not_kill_loop_and_backs_off(tmp_path: Path) -> None:
    secret = "sk-" + "a" * 30
    bad = FakeJob("bad", 30, [RuntimeError(f"boom {secret}")] * 3)
    good = FakeJob("good", 30)
    loop, clock, state = make_loop(tmp_path, [bad, good])
    gaps: list[float] = []
    for wait in (30, 60, 120):
        asyncio.run(loop.tick())
        st = loop.job_states["bad"]
        assert st.next_run_at is not None and st.last_run_at is not None
        gaps.append((st.next_run_at - st.last_run_at).total_seconds())
        if len(gaps) == 1:
            heartbeat = read_heartbeat(tmp_path / "hive.db")
            assert heartbeat is not None
            error = heartbeat.jobs["bad"].last_error or ""
            assert "RuntimeError" in error and secret not in error
        clock.advance(seconds=wait)
    assert gaps == [30, 60, 120]
    asyncio.run(loop.tick())
    assert loop.job_states["bad"].failures == 0 and loop.job_states["bad"].last_error is None
    assert good.runs == 4


def test_heartbeat_written_each_tick_and_stopped_at_exit(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    loop, _, _ = make_loop(tmp_path, [FakeJob("a", 30)], clock, sleep=FakeSleep(clock),
                           max_ticks=3)
    asyncio.run(loop.run())
    heartbeat = read_heartbeat(tmp_path / "hive.db")
    assert heartbeat is not None
    assert (heartbeat.ticks, heartbeat.state, heartbeat.pid) == (3, "stopped", 4321)
    assert "a" in heartbeat.jobs and heartbeat.jobs["a"].last_ok_at is not None


def test_stop_cancels_running_job(tmp_path: Path) -> None:
    async def forever() -> str:
        await asyncio.sleep(10)
        return "never"

    job = FakeJob("slow", 30, [forever])
    loop, _, _ = make_loop(tmp_path, [job])

    async def main() -> int:
        asyncio.get_running_loop().call_later(0.05, loop.stop)
        return await loop.run()

    started = time.monotonic()
    assert asyncio.run(main()) == 0
    assert time.monotonic() - started < 2
    assert loop.job_states["slow"].failures == 0
    heartbeat = read_heartbeat(tmp_path / "hive.db")
    assert heartbeat is not None and heartbeat.state == "stopped"


def test_sigterm_stops_loop_cleanly(tmp_path: Path) -> None:
    async def term(seconds: float) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.01)

    loop, _, _ = make_loop(tmp_path, [FakeJob("a", 30)], sleep=term, handle_signals=True)
    assert asyncio.run(loop.run()) == 0
    heartbeat = read_heartbeat(tmp_path / "hive.db")
    assert heartbeat is not None and heartbeat.state == "stopped"
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def write_config(path: Path, tick: int) -> None:
    path.write_text(f"daemon:\n  tick_seconds: {tick}\n")
    stamp = path.stat().st_mtime + tick
    os.utime(path, (stamp, stamp))


def test_config_reload_on_change(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    write_config(path, 30)
    watcher = ConfigWatcher(path, lambda: load_config(path), load_config(path))
    assert watcher.current().daemon.tick_seconds == 30

    def rewrite() -> Any:
        async def inner() -> str:
            write_config(path, 60)
            return "ok"
        return inner

    clock = FakeClock(T0)
    sleep = FakeSleep(clock)
    loop, _, _ = make_loop(tmp_path, [FakeJob("a", 30, [rewrite()])], clock, sleep=sleep,
                           config=watcher, max_ticks=2)
    asyncio.run(loop.run())
    assert watcher.current().daemon.tick_seconds == 60
    assert sleep.calls == [60]


def test_config_reload_invalid_keeps_old(tmp_path: Path, captured: Capture) -> None:
    path = tmp_path / "config.yaml"
    write_config(path, 30)
    calls: list[int] = []

    def loader() -> HiveConfig:
        calls.append(1)
        return load_config(path)

    watcher = ConfigWatcher(path, loader, load_config(path))
    write_config(path, 1)                                   # below the minimum: invalid
    assert watcher.current().daemon.tick_seconds == 30
    assert watcher.current().daemon.tick_seconds == 30
    assert calls == [1] and captured.messages.count("daemon_config_invalid") == 1
    write_config(path, 90)
    assert watcher.current().daemon.tick_seconds == 90 and len(calls) == 2


def test_daemon_package_never_executes() -> None:
    forbidden = ["import subprocess", "os.system", "create_subprocess", "TriggerEngine",
                 "execute_", ".decide(", "approve("]
    package = Path(hive.daemon.__file__).parent
    for source in sorted(package.glob("*.py")):
        text = source.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"{source.name} contains {needle}"
        if source.name not in {"systemd.py", "status.py"}:
            assert "systemctl" not in text, f"{source.name} mentions systemctl"
