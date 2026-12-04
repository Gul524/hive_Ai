"""Read-only counts of tasks, agents and approvals for the situation snapshot."""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

from hive.core.state import open_database


class ActivityCounts(BaseModel):
    open_tasks: int = 0
    running_agents: int = 0
    pending_approvals: int = 0


class ActivitySource(ABC):
    @abstractmethod
    def counts(self, now: datetime) -> ActivityCounts: ...


class DatabaseActivitySource(ActivitySource):
    def __init__(self, database_file: Path) -> None:
        self.database_file = database_file

    def counts(self, now: datetime) -> ActivityCounts:
        stamp = now.astimezone(timezone.utc).isoformat()
        queries = {
            "open_tasks": ("tasks", "SELECT COUNT(*) FROM tasks WHERE status NOT IN "
                           "('completed','failed','canceled')", ()),
            "running_agents": ("agents", "SELECT COUNT(*) FROM agents WHERE status IN "
                               "('working','waiting_approval')", ()),
            "pending_approvals": ("approvals", "SELECT COUNT(*) FROM approvals WHERE "
                                  "status='pending' AND expires_at > ?", (stamp,)),
        }
        values: dict[str, int] = {}
        with open_database(self.database_file) as db:
            for name, (table, sql, params) in queries.items():
                values[name] = self._count(db, table, sql, params)
        return ActivityCounts(**values)

    @staticmethod
    def _count(db: sqlite3.Connection, table: str, sql: str, params: tuple[str, ...]) -> int:
        exists = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone()
        return int(db.execute(sql, params).fetchone()[0]) if exists else 0
