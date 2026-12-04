"""Sub-agent job storage, worker launching and the dispatcher used by the manager tools."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

from hive.agents.subagent import JOB_KINDS, SubagentJob
from hive.core.errors import ManagerError
from hive.core.models import utc_now
from hive.core.state import open_database
from hive.observability.logger import redact
from hive.paths import HivePaths

JOB_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_TASK_CHARS = 4000
INTERRUPTED = "interrupted: the worker stopped before finishing"


class SubagentJobStore:
    def __init__(self, database_file: Path) -> None:
        self.database_file = database_file
        with open_database(database_file) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS subagent_jobs (job_id TEXT PRIMARY KEY, "
                "status TEXT NOT NULL, created_at TEXT NOT NULL, record_json TEXT NOT NULL)")
            connection.execute("CREATE INDEX IF NOT EXISTS subagent_jobs_status "
                               "ON subagent_jobs(status, created_at)")

    def add(self, job: SubagentJob) -> None:
        with open_database(self.database_file) as connection:
            connection.execute("INSERT INTO subagent_jobs VALUES (?, ?, ?, ?)",
                               (job.job_id, job.status, job.created_at.isoformat(),
                                job.model_dump_json()))

    def get(self, job_id: str) -> SubagentJob:
        if not JOB_ID.match(job_id):
            raise ManagerError("job_id must be 32 hex characters")
        with open_database(self.database_file) as connection:
            row = connection.execute("SELECT record_json FROM subagent_jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
        if row is None:
            raise ManagerError(f"No sub-agent job {job_id}", code="not_found")
        return SubagentJob.model_validate_json(row[0])

    @staticmethod
    def _save(connection: Any, job: SubagentJob) -> None:
        connection.execute("UPDATE subagent_jobs SET status=?, record_json=? WHERE job_id=?",
                           (job.status, job.model_dump_json(), job.job_id))

    def save(self, job: SubagentJob) -> None:
        with open_database(self.database_file) as connection:
            self._save(connection, job)

    def list(self, limit: int = 20) -> list[SubagentJob]:
        with open_database(self.database_file) as connection:
            rows = connection.execute(
                "SELECT record_json FROM subagent_jobs ORDER BY created_at DESC, rowid DESC "
                "LIMIT ?", (limit,)).fetchall()
        return [SubagentJob.model_validate_json(row[0]) for row in rows]

    def count_active(self) -> int:
        with open_database(self.database_file) as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM subagent_jobs WHERE status IN ('queued', 'running')"
            ).fetchone()[0])

    def claim(self, job_id: str, now: datetime) -> SubagentJob | None:
        with open_database(self.database_file) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT record_json FROM subagent_jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
            if row is None:
                return None
            job = SubagentJob.model_validate_json(row[0])
            if job.status != "queued":
                return None
            job.status = "running"
            job.started_at = now
            self._save(connection, job)
            return job

    def reap_stale(self, now: datetime, max_age_seconds: float) -> int:
        cutoff = now - timedelta(seconds=max_age_seconds)
        count = 0
        with open_database(self.database_file) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT record_json FROM subagent_jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
            for row in rows:
                job = SubagentJob.model_validate_json(row[0])
                if (job.started_at or job.created_at) < cutoff:
                    job.status = "failed"
                    job.finished_at = now
                    job.error = INTERRUPTED
                    self._save(connection, job)
                    count += 1
        return count


class JobLauncher(ABC):
    @abstractmethod
    def launch(self, job_id: str) -> None: ...     # may raise OSError


class ProcessLauncher(JobLauncher):
    def __init__(self, base_paths: HivePaths, paths: HivePaths, *, python: str = sys.executable,
                 popen: Callable[..., Any] = subprocess.Popen,
                 environ: Mapping[str, str] | None = None) -> None:
        self.base_paths = base_paths
        self.paths = paths
        self.python = python
        self.popen = popen
        self.environ = environ

    def launch(self, job_id: str) -> None:
        env = dict(os.environ if self.environ is None else self.environ)
        env.update(HIVE_CONFIG_DIR=str(self.base_paths.config_dir),
                   HIVE_DATA_DIR=str(self.paths.data_dir),
                   HIVE_STATE_DIR=str(self.paths.state_dir))
        self.popen([self.python, "-m", "hive", "manager", "run-job", job_id],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True)
        # not waited for: the worker outlives the manager / mcp-serve process


class SubagentDispatcher:
    def __init__(self, store: SubagentJobStore, launcher: JobLauncher, *, max_pending: int,
                 stale_after_seconds: float, clock: Callable[[], datetime] = utc_now) -> None:
        self.store = store
        self.launcher = launcher
        self.max_pending = max_pending
        self.stale_after_seconds = stale_after_seconds
        self.clock = clock

    def spawn(self, task: str, *, kind: str, private: bool) -> SubagentJob:
        task = task.strip()
        if not task:
            raise ManagerError("Task is empty")
        if len(task) > MAX_TASK_CHARS:
            raise ManagerError("Task is longer than 4000 characters")
        if redact(task) != task:
            raise ManagerError("Task text looks like a secret; remove it")
        if kind not in JOB_KINDS:
            raise ManagerError("kind must be one of: research, coding, generic")
        now = self.clock()
        self.store.reap_stale(now, self.stale_after_seconds)
        if self.store.count_active() >= self.max_pending:
            raise ManagerError("Too many sub-agent jobs are waiting; try again later",
                               code="busy")
        job = SubagentJob(kind=kind, task=task, private=private, created_at=now)  # type: ignore[arg-type]
        self.store.add(job)
        try:
            self.launcher.launch(job.job_id)
        except OSError:
            job.status = "failed"
            job.error = "could not start the sub-agent worker"
            job.finished_at = now
            self.store.save(job)
            raise ManagerError("Could not start the sub-agent worker",
                               code="launch_failed") from None
        return job

    def get(self, job_id: str) -> SubagentJob:
        self.store.reap_stale(self.clock(), self.stale_after_seconds)
        return self.store.get(job_id)

    def list(self, limit: int = 20) -> list[SubagentJob]:
        self.store.reap_stale(self.clock(), self.stale_after_seconds)
        return self.store.list(limit)
