"""The chat-channel inbox: messages the daemon leaves for the user in SQLite."""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence

from pydantic import BaseModel

from hive.core.errors import DaemonError
from hive.core.models import new_id
from hive.core.state import open_database
from hive.register.timeutil import Clock, storage_text, system_clock, to_utc

logger = logging.getLogger("hive.daemon")

_REF = re.compile(r"^[0-9a-f]{4,32}$")
_COLUMNS = "message_id, dedupe_key, kind, title, body, created_at, read_at"
MAX_DIGEST_LINES = 5


class InboxMessage(BaseModel):
    message_id: str
    dedupe_key: str
    kind: str
    title: str
    body: str
    created_at: datetime
    read_at: datetime | None = None

    @property
    def short_id(self) -> str:
        return self.message_id[:8]


def _message(row: Sequence[object]) -> InboxMessage:
    return InboxMessage.model_validate(dict(zip(
        ("message_id", "dedupe_key", "kind", "title", "body", "created_at", "read_at"), row)))


class InboxStore:
    def __init__(self, database_file: Path, *, clock: Clock = system_clock) -> None:
        self.database_file = database_file
        self._clock = clock
        with open_database(database_file) as db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_messages ("
                       "message_id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE, "
                       "kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, "
                       "created_at TEXT NOT NULL, read_at TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS inbox_unread "
                       "ON inbox_messages(read_at, created_at)")

    def _now(self) -> str:
        return storage_text(self._clock()) or ""

    def add(self, kind: str, title: str, body: str, dedupe_key: str, *,
            replace: bool = False) -> bool:
        now = self._now()
        with open_database(self.database_file) as db:
            if replace:
                cur = db.execute(
                    "UPDATE inbox_messages SET title=?, body=?, kind=?, created_at=?, "
                    "read_at=NULL WHERE dedupe_key=?", (title, body, kind, now, dedupe_key))
                if cur.rowcount:
                    return True
            cur = db.execute("INSERT OR IGNORE INTO inbox_messages "
                             "(message_id, dedupe_key, kind, title, body, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (new_id(), dedupe_key, kind, title, body, now))
            return cur.rowcount > 0

    def list(self, *, unread_only: bool = False, limit: int = 50) -> list[InboxMessage]:
        if not 1 <= limit <= 200:
            raise DaemonError("--limit must be between 1 and 200")
        where = " WHERE read_at IS NULL" if unread_only else ""
        with open_database(self.database_file) as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM inbox_messages{where} "
                              "ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [_message(r) for r in rows]

    def unread_count(self) -> int:
        with open_database(self.database_file) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM inbox_messages WHERE read_at IS NULL").fetchone()[0])

    def resolve_ref(self, ref: str) -> str:
        r = ref.strip().lower()
        if not _REF.match(r):
            raise DaemonError("Message id must be 4-32 hex characters "
                              "(see 'hive inbox list --all')")
        with open_database(self.database_file) as db:
            rows = db.execute("SELECT message_id FROM inbox_messages WHERE message_id LIKE ? "
                              "LIMIT 3", (r + "%",)).fetchall()
        if not rows:
            raise DaemonError(f"No inbox message matches '{r}'", code="not_found")
        if len(rows) > 1:
            raise DaemonError(f"'{r}' matches more than one message; type more characters",
                              code="ambiguous")
        return str(rows[0][0])

    def get(self, ref: str) -> InboxMessage:
        message_id = self.resolve_ref(ref)
        with open_database(self.database_file) as db:
            row = db.execute(f"SELECT {_COLUMNS} FROM inbox_messages WHERE message_id=?",
                             (message_id,)).fetchone()
        if row is None:
            raise DaemonError(f"No inbox message matches '{ref}'", code="not_found")
        return _message(row)

    def mark_read(self, message_ids: Sequence[str]) -> int:
        now, count = self._now(), 0
        with open_database(self.database_file) as db:
            for message_id in message_ids:
                count += db.execute("UPDATE inbox_messages SET read_at=? WHERE message_id=? "
                                    "AND read_at IS NULL", (now, message_id)).rowcount
        return count

    def clear(self, *, include_unread: bool = False) -> int:
        where = "" if include_unread else " WHERE read_at IS NOT NULL"
        with open_database(self.database_file) as db:
            return db.execute(f"DELETE FROM inbox_messages{where}").rowcount

    def prune(self, now: datetime, *, keep_days: int = 30, max_rows: int = 500) -> int:
        cutoff = storage_text(to_utc(now) - timedelta(days=keep_days))
        with open_database(self.database_file) as db:
            deleted = db.execute("DELETE FROM inbox_messages WHERE read_at IS NOT NULL "
                                 "AND read_at < ?", (cutoff,)).rowcount
            total = int(db.execute("SELECT COUNT(*) FROM inbox_messages").fetchone()[0])
            if total > max_rows:
                deleted += db.execute(
                    "DELETE FROM inbox_messages WHERE message_id IN (SELECT message_id FROM "
                    "inbox_messages WHERE read_at IS NOT NULL ORDER BY read_at ASC, rowid ASC "
                    "LIMIT ?)", (total - max_rows,)).rowcount
        return deleted


def count_unread(database_file: Path) -> int | None:
    """Read-only unread count; None when the database or table is missing."""
    if not database_file.exists():
        return None
    try:
        db = sqlite3.connect(f"file:{database_file}?mode=ro", uri=True, timeout=5)
        try:
            return int(db.execute(
                "SELECT COUNT(*) FROM inbox_messages WHERE read_at IS NULL").fetchone()[0])
        finally:
            db.close()
    except sqlite3.Error:
        return None


def render_inbox_digest(messages: Sequence[InboxMessage], *, total: int) -> str:
    shown = list(messages)[:MAX_DIGEST_LINES]
    lines = [f"Inbox ({total} unread):"]
    lines += [f"- [{m.short_id}] {m.title}" for m in shown]
    if total > len(shown):
        lines.append(f"- … +{total - len(shown)} more")
    lines.append("Read with: hive inbox read")
    return "\n".join(lines)
