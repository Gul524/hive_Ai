"""The daemon's foreground asyncio loop: due jobs, heartbeat, signals, config reload."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Sequence

from hive.config.schema import HiveConfig
from hive.core.errors import HiveError
from hive.daemon.jobs import DaemonJob
from hive.daemon.schedule import backoff_delay
from hive.daemon.state import DaemonStateStore, Heartbeat, JobState
from hive.observability.logger import redact
from hive.register.timeutil import Clock, system_clock, to_utc

logger = logging.getLogger("hive.daemon")


class ConfigWatcher:
    def __init__(self, path: Path, loader: Callable[[], HiveConfig], initial: HiveConfig) -> None:
        self._path = path
        self._loader = loader
        self._config = initial
        self._mtime = self._stat()

    def _stat(self) -> int | None:
        try:
            return self._path.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def current(self) -> HiveConfig:
        mtime = self._stat()
        if mtime != self._mtime:
            self._mtime = mtime                     # do not retry a bad file every tick
            try:
                self._config = self._loader()
                logger.info("daemon_config_reloaded")
            except HiveError as exc:
                logger.warning("daemon_config_invalid",
                               extra={"details": {"error": type(exc).__name__}})
        return self._config


class DaemonLoop:
    def __init__(self, jobs: Sequence[DaemonJob], *, state: DaemonStateStore,
                 config: ConfigWatcher, clock: Clock = system_clock,
                 sleep: Callable[[float], Awaitable[None]] | None = None,
                 pid: int | None = None, handle_signals: bool = True,
                 max_ticks: int | None = None) -> None:
        names = [j.name for j in jobs]
        if len(set(names)) != len(names):
            raise ValueError("daemon job names must be unique")
        self.jobs = list(jobs)
        self.state = state
        self.config = config
        self.clock = clock
        self._sleep = sleep or self._default_sleep
        self.pid = os.getpid() if pid is None else pid
        self.handle_signals = handle_signals
        self.max_ticks = max_ticks
        self.ticks = 0
        self.started_at = to_utc(clock())
        self._job_states = {j.name: JobState() for j in self.jobs}
        self.next_run: dict[str, datetime | None] = {j.name: None for j in self.jobs}
        self._stop: asyncio.Event | None = None
        self._stopping = False
        self._current: asyncio.Future[str] | None = None

    @property
    def job_states(self) -> dict[str, JobState]:
        return self._job_states

    def stop(self) -> None:
        self._stopping = True
        if self._stop is not None:
            self._stop.set()
        if self._current is not None and not self._current.done():
            self._current.cancel()

    async def _default_sleep(self, seconds: float) -> None:
        assert self._stop is not None
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except TimeoutError:
            pass

    async def tick(self) -> None:
        config = self.config.current()
        now = to_utc(self.clock())
        for job in self.jobs:
            if self._stopping:
                break
            due = self.next_run[job.name]
            if due is not None and now < due:
                continue
            await self._run_job(job, now, config)
        self.ticks += 1
        self._write_heartbeat("running", now)

    async def _run_job(self, job: DaemonJob, now: datetime, config: HiveConfig) -> None:
        st = self._job_states[job.name]
        st.last_run_at = now
        self._current = asyncio.ensure_future(job.run(now, config))
        try:
            summary = await self._current
        except asyncio.CancelledError:
            if self._stopping:
                return                                  # shutdown, not a failure
            raise
        except Exception as exc:                        # never kill the loop
            st.failures += 1
            st.last_error = f"{type(exc).__name__}: {redact(str(exc))[:200]}"
            delay = backoff_delay(st.failures, job.interval_seconds(config),
                                  config.daemon.backoff_max_seconds)
            st.next_run_at = self.next_run[job.name] = now + timedelta(seconds=delay)
            logger.warning("daemon_job_failed", extra={"details": {
                "job": job.name, "error": type(exc).__name__, "failures": st.failures,
                "retry_in": delay}})
            return
        finally:
            self._current = None
        if st.failures:
            logger.info("daemon_job_recovered", extra={"details": {"job": job.name}})
        st.failures, st.last_error, st.last_ok_at = 0, None, now
        st.next_run_at = self.next_run[job.name] = now + timedelta(
            seconds=job.interval_seconds(config))
        logger.info("daemon_job_ok", extra={"details": {"job": job.name, "summary": summary}})

    def _write_heartbeat(self, state: str, now: datetime) -> None:
        heartbeat = Heartbeat(
            pid=self.pid, started_at=self.started_at, last_tick_at=now, ticks=self.ticks,
            state="running" if state == "running" else "stopped",
            jobs={k: v.model_copy() for k, v in self._job_states.items()})
        try:
            self.state.write_heartbeat(heartbeat, now=now)
        except HiveError as exc:
            logger.warning("daemon_heartbeat_failed",
                           extra={"details": {"error": type(exc).__name__}})

    async def run(self) -> int:
        self._stop = asyncio.Event()
        if self._stopping:
            self._stop.set()
        self.started_at = to_utc(self.clock())
        loop = asyncio.get_running_loop()
        if self.handle_signals:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, self.stop)
        logger.info("daemon_started", extra={"details": {"pid": self.pid}})
        try:
            while not self._stopping:
                await self.tick()
                if self.max_ticks is not None and self.ticks >= self.max_ticks:
                    break
                if self._stopping:
                    break
                await self._sleep(self.config.current().daemon.tick_seconds)
        finally:
            if self.handle_signals:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    loop.remove_signal_handler(sig)
            self._write_heartbeat("stopped", to_utc(self.clock()))
            logger.info("daemon_stopped", extra={"details": {"ticks": self.ticks}})
        return 0
