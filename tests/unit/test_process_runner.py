"""Tests for AsyncioProcessRunner using real child processes of sys.executable (never `claude`)."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from hive.models.process import AsyncioProcessRunner

GRANDCHILD_SCRIPT = (
    "import subprocess, sys, time\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time\\nwhile True: time.sleep(1)'])\n"
    "open(sys.argv[1], 'w').write(str(p.pid))\n"
    "time.sleep(60)\n"
)


def wait_gone(pid: int, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def read_pid(path: Path, seconds: float = 5.0) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError("pid file never appeared")


def reaped(pid: int) -> bool:
    """A killed grandchild may stay a zombie until its parent is gone; treat zombies as gone."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return True
    return "State:\tZ" in status


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if wait_gone(pid, 0.1) or reaped(pid):
            return True
    return False


def test_asyncio_runner_round_trips_stdin() -> None:
    script = "import sys; sys.stdout.write(sys.stdin.read().upper())"
    result = asyncio.run(AsyncioProcessRunner().run(
        [sys.executable, "-c", script], stdin_text="héllo", timeout=20))
    assert result.returncode == 0 and result.stdout == "HÉLLO" and not result.timed_out


def test_asyncio_runner_timeout_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    started = time.monotonic()
    result = asyncio.run(AsyncioProcessRunner().run(
        [sys.executable, "-c", GRANDCHILD_SCRIPT, str(pid_file)], stdin_text="", timeout=1.0))
    assert result.timed_out is True
    assert time.monotonic() - started < 6
    assert gone(read_pid(pid_file))


def test_asyncio_runner_cancellation_kills_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"

    async def scenario() -> int:
        task = asyncio.create_task(AsyncioProcessRunner().run(
            [sys.executable, "-c", GRANDCHILD_SCRIPT, str(pid_file)], stdin_text="", timeout=60))
        while not (pid_file.exists() and pid_file.read_text()):
            await asyncio.sleep(0.05)
        pid = int(pid_file.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pid

    assert gone(asyncio.run(scenario()))
