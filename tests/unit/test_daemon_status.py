"""Tests for the read-only daemon status and the doctor row (M12)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from hive.config.schema import HiveConfig
from hive.daemon.inbox import InboxStore
from hive.daemon.lock import InstanceLock, lock_path
from hive.daemon.state import DaemonStateStore, Heartbeat, JobState
from hive.daemon.status import (daemon_doctor_row, format_age, read_status, render_status)
from hive.paths import HivePaths

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


def make_paths(tmp_path: Path) -> HivePaths:
    return HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")


def beat(age: int, *, state: str = "running", jobs: dict[str, JobState] | None = None) -> Heartbeat:
    return Heartbeat(pid=4242, started_at=T0 - timedelta(hours=1), ticks=5,
                     last_tick_at=T0 - timedelta(seconds=age), state=state,  # type: ignore[arg-type]
                     jobs=jobs or {})


def kwargs(tmp_path: Path) -> dict[str, object]:
    return {"environ": {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}}


def test_status_stopped_when_no_lock(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    st = read_status(HiveConfig(), paths, now=T0, **kwargs(tmp_path))  # type: ignore[arg-type]
    assert st.state == "stopped" and st.pid is None and st.unread is None
    text = render_status(st, tz=KHI, now=T0)
    assert text.split("\n")[0] == "Daemon: stopped"
    assert "Unit file: not installed (run: hive daemon install)" in text
    assert not paths.database_file.exists()


def test_status_running_and_stale(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    store = DaemonStateStore(paths.database_file)
    InboxStore(paths.database_file).add("system", "t", "b", "system:k")
    jobs = {"cleanup": JobState(last_run_at=T0 - timedelta(seconds=20), last_ok_at=T0),
            "reminders": JobState(failures=2, last_error="RuntimeError: boom")}
    store.write_heartbeat(beat(20, jobs=jobs), now=T0)
    with InstanceLock(lock_path(paths.state_dir), pid=4242):
        st = read_status(HiveConfig(), paths, now=T0, **kwargs(tmp_path))  # type: ignore[arg-type]
        assert st.state == "running" and st.pid == 4242 and st.unread == 1
        text = render_status(st, tz=KHI, now=T0)
        lines = text.split("\n")
        assert lines[0] == "Daemon: running (pid 4242)"
        assert lines[1] == "Last heartbeat: 20s ago"
        assert lines[2] == "Started: 13:30"
        assert "Jobs:" in lines
        assert f"  {'cleanup':<14}{'ok':<9}last run 20s ago" in lines
        assert f"  {'reminders':<14}{'failing':<9}2 failures, last error: RuntimeError: boom" in lines
        assert lines[-1] == "Inbox: 1 unread"
        store.write_heartbeat(beat(300), now=T0)
        assert read_status(HiveConfig(), paths, now=T0, **kwargs(tmp_path)).state == "stale"  # type: ignore[arg-type]
    fresh = make_paths(tmp_path / "other")
    with InstanceLock(lock_path(fresh.state_dir), pid=99):
        st = read_status(HiveConfig(), fresh, now=T0, **kwargs(tmp_path))  # type: ignore[arg-type]
        assert st.state == "stale"
        assert render_status(st, tz=KHI, now=T0).split("\n")[0] == (
            "Daemon: stale (pid 99, no heartbeat ever)")


def test_doctor_row_states(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    env = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    row = lambda: daemon_doctor_row(HiveConfig(), paths, now=T0, environ=env)  # noqa: E731
    assert row() == ("Daemon", "WARN", "not running (hive daemon install, then follow the steps)")
    unit = tmp_path / "xdg" / "systemd" / "user" / "hive-daemon.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("x")
    assert row() == ("Daemon", "WARN", "not running (systemctl --user start hive-daemon.service)")
    store = DaemonStateStore(paths.database_file)
    store.write_heartbeat(beat(20), now=T0)
    with InstanceLock(lock_path(paths.state_dir), pid=4242):
        assert row() == ("Daemon", "OK", "running, last tick 20s ago")
        store.write_heartbeat(beat(600), now=T0)
        assert row() == ("Daemon", "WARN", "stale: no heartbeat 10m ago")
    assert (format_age(59), format_age(600), format_age(7200)) == ("59s ago", "10m ago", "2h ago")
