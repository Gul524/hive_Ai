"""Tests for the single-instance daemon lock (M12)."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from hive.core.errors import DaemonError
from hive.daemon.lock import InstanceLock, probe_lock


def test_lock_acquire_writes_pid_and_mode(tmp_path: Path) -> None:
    path = tmp_path / "state" / "daemon" / "daemon.pid"
    lock = InstanceLock(path, pid=4242)
    lock.acquire()
    try:
        assert path.read_text() == "4242\n"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.parent.is_dir()
    finally:
        lock.release()


def test_second_lock_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "daemon.pid"
    with InstanceLock(path, pid=4242):
        with pytest.raises(DaemonError) as info:
            InstanceLock(path, pid=1).acquire()
    assert info.value.code == "already_running" and "4242" in str(info.value)


def test_probe_lock_reports_holder_and_free(tmp_path: Path) -> None:
    path = tmp_path / "daemon.pid"
    assert probe_lock(path) == (False, None)
    lock = InstanceLock(path, pid=4242)
    lock.acquire()
    assert probe_lock(path) == (True, 4242)
    lock.release()
    assert probe_lock(path) == (False, 4242)


def test_lock_release_is_idempotent_and_reacquirable(tmp_path: Path) -> None:
    path = tmp_path / "daemon.pid"
    lock = InstanceLock(path, pid=7)
    lock.acquire()
    with pytest.raises(DaemonError):
        lock.acquire()
    lock.release()
    lock.release()
    with InstanceLock(path, pid=8):
        assert probe_lock(path) == (True, 8)
    assert probe_lock(path) == (False, 8)
