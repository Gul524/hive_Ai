"""Read-only daemon status for `hive daemon status` and `hive doctor`."""

from __future__ import annotations

import logging
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Literal, Mapping

from pydantic import BaseModel

from hive.config.schema import HiveConfig
from hive.core.errors import HiveError
from hive.daemon.inbox import count_unread
from hive.daemon.lock import lock_path, probe_lock
from hive.daemon.schedule import stale_after_seconds
from hive.daemon.state import BRIEF_DATE_KEY, Heartbeat, read_heartbeat, read_state_value
from hive.daemon.systemd import unit_path
from hive.paths import HivePaths
from hive.register.timeutil import format_local, system_clock, to_utc

logger = logging.getLogger("hive.daemon")

STATUS_EXIT = {"running": 0, "stopped": 3, "stale": 4}


class DaemonStatus(BaseModel):
    state: Literal["running", "stopped", "stale"]
    pid: int | None
    heartbeat: Heartbeat | None
    heartbeat_age_seconds: int | None
    unit_installed: bool
    unit_path: str
    brief_last_date: str | None
    unread: int | None


def format_age(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds}s ago"
    if seconds < 7200:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h ago"


def read_status(config: HiveConfig, paths: HivePaths, *, now: datetime,
                environ: Mapping[str, str] | None = None,
                home: Path | None = None) -> DaemonStatus:
    db = paths.database_file
    held, pid = probe_lock(lock_path(paths.state_dir))
    hb = read_heartbeat(db)
    age = int((to_utc(now) - hb.last_tick_at).total_seconds()) if hb else None
    limit = stale_after_seconds(config.daemon.tick_seconds, config.daemon.model_timeout_seconds)
    if not held:
        state: Literal["running", "stopped", "stale"] = "stopped"
    elif hb is not None and hb.state == "running" and age is not None and age <= limit:
        state = "running"
    else:
        state = "stale"
    unit = unit_path(environ=environ, home=home)
    brief = read_state_value(db, BRIEF_DATE_KEY)
    return DaemonStatus(
        state=state, pid=pid if held else None, heartbeat=hb, heartbeat_age_seconds=age,
        unit_installed=unit.exists(), unit_path=str(unit),
        brief_last_date=brief if isinstance(brief, str) else None, unread=count_unread(db))


def render_status(status: DaemonStatus, *, tz: tzinfo, now: datetime) -> str:
    hb, age = status.heartbeat, status.heartbeat_age_seconds
    if status.state == "running":
        lines = [f"Daemon: running (pid {status.pid})"]
    elif status.state == "stopped":
        lines = ["Daemon: stopped"]
    else:
        ago = format_age(age) if age is not None else "ever"
        lines = [f"Daemon: stale (pid {status.pid}, no heartbeat {ago})"]
    lines.append("Last heartbeat: " + (format_age(age) if hb and age is not None else "never"))
    if hb:
        lines.append("Started: " + format_local(hb.started_at, tz, now=now))
    lines.append(f"Unit file: installed ({status.unit_path})" if status.unit_installed
                 else "Unit file: not installed (run: hive daemon install)")
    lines.append(f"Daily brief: last sent {status.brief_last_date}" if status.brief_last_date
                 else "Daily brief: never sent")
    if hb and hb.jobs:
        lines.append("Jobs:")
        for name, js in hb.jobs.items():
            if js.failures == 0:
                run_age = int((to_utc(now) - js.last_run_at).total_seconds()) \
                    if js.last_run_at else None
                detail = "last run " + format_age(run_age) if run_age is not None \
                    else "not run yet"
                label = "ok"
            else:
                plural = "s" if js.failures != 1 else ""
                detail = f"{js.failures} failure{plural}, last error: {js.last_error}"
                label = "failing"
            lines.append(f"  {name:<14}{label:<9}{detail}")
    lines.append(f"Inbox: {status.unread} unread" if status.unread is not None
                 else "Inbox: unknown")
    return "\n".join(lines)


def daemon_doctor_row(config: HiveConfig, paths: HivePaths, *, now: datetime | None = None,
                      environ: Mapping[str, str] | None = None,
                      home: Path | None = None) -> tuple[str, str, str]:
    try:
        st = read_status(config, paths, now=now or system_clock(), environ=environ, home=home)
    except (HiveError, OSError):
        return ("Daemon", "WARN", "unknown")
    age = st.heartbeat_age_seconds
    if st.state == "running":
        return ("Daemon", "OK", f"running, last tick {format_age(age or 0)}")
    if st.state == "stale":
        return ("Daemon", "WARN",
                f"stale: no heartbeat {format_age(age)}" if age is not None
                else "stale: no heartbeat")
    if not st.unit_installed:
        return ("Daemon", "WARN", "not running (hive daemon install, then follow the steps)")
    return ("Daemon", "WARN", "not running (systemctl --user start hive-daemon.service)")
