"""Daemon key/value state, delivery records, heartbeat and read-only readers."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from hive.core.state import open_database
from hive.register.timeutil import storage_text, to_utc

logger = logging.getLogger("hive.daemon")

HEARTBEAT_KEY = "heartbeat"
BRIEF_DATE_KEY = "brief_last_date"          # "2026-12-05"
BRIEF_DRAFT_KEY = "brief_draft"             # {"date", "title", "body", "source"}
NAG_KEY = "approval_nag_last_at"            # ISO UTC
OPPORTUNITY_DATE_KEY = "opportunities_last_date"


class JobState(BaseModel):
    last_run_at: datetime | None = None
    last_ok_at: datetime | None = None
    failures: int = 0                       # consecutive failures
    last_error: str | None = None
    next_run_at: datetime | None = None


class Heartbeat(BaseModel):
    pid: int
    started_at: datetime
    last_tick_at: datetime
    ticks: int
    state: Literal["running", "stopped"]
    jobs: dict[str, JobState] = Field(default_factory=dict)


class DaemonStateStore:
    def __init__(self, database_file: Path) -> None:
        self.database_file = database_file
        with open_database(database_file) as db:
            db.execute("CREATE TABLE IF NOT EXISTS daemon_state (key TEXT PRIMARY KEY, "
                       "value_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS daemon_deliveries (dedupe_key TEXT NOT NULL, "
                       "channel TEXT NOT NULL, delivered_at TEXT NOT NULL, "
                       "PRIMARY KEY (dedupe_key, channel))")

    def get(self, key: str) -> Any | None:
        with open_database(self.database_file) as db:
            row = db.execute("SELECT value_json FROM daemon_state WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError:
            return None

    def set(self, key: str, value: Any, *, now: datetime) -> None:
        with open_database(self.database_file) as db:
            db.execute("INSERT OR REPLACE INTO daemon_state VALUES (?, ?, ?)",
                       (key, json.dumps(value, ensure_ascii=False), storage_text(now)))

    def delete(self, key: str) -> None:
        with open_database(self.database_file) as db:
            db.execute("DELETE FROM daemon_state WHERE key=?", (key,))

    def write_heartbeat(self, heartbeat: Heartbeat, *, now: datetime) -> None:
        self.set(HEARTBEAT_KEY, heartbeat.model_dump(mode="json"), now=now)

    def has_delivery(self, dedupe_key: str, channel: str) -> bool:
        with open_database(self.database_file) as db:
            return db.execute("SELECT 1 FROM daemon_deliveries WHERE dedupe_key=? AND channel=?",
                              (dedupe_key, channel)).fetchone() is not None

    def record_delivery(self, dedupe_key: str, channel: str, now: datetime) -> None:
        with open_database(self.database_file) as db:
            db.execute("INSERT OR IGNORE INTO daemon_deliveries VALUES (?, ?, ?)",
                       (dedupe_key, channel, storage_text(now)))

    def prune_deliveries(self, before: datetime) -> int:
        with open_database(self.database_file) as db:
            return db.execute("DELETE FROM daemon_deliveries WHERE delivered_at < ?",
                              (storage_text(to_utc(before)),)).rowcount


def read_state_value(database_file: Path, key: str) -> Any | None:
    """Read-only lookup; never creates the database. Any problem gives None."""
    if not database_file.exists():
        return None
    try:
        db = sqlite3.connect(f"file:{database_file}?mode=ro", uri=True, timeout=5)
        try:
            row = db.execute("SELECT value_json FROM daemon_state WHERE key=?",
                             (key,)).fetchone()
        finally:
            db.close()
        return None if row is None else json.loads(row[0])
    except (sqlite3.Error, ValueError):
        return None


def read_heartbeat(database_file: Path) -> Heartbeat | None:
    try:
        return Heartbeat.model_validate(read_state_value(database_file, HEARTBEAT_KEY))
    except ValidationError:
        return None
