"""Conversation memory for the manager: turns, CLI session id and rolling summary in hive.db."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel

from hive.core.errors import ManagerError
from hive.core.models import utc_now
from hive.core.state import open_database

CONVERSATION_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MAX_USER_CHARS = 8000
MAX_REPLY_CHARS = 20000
MAX_SUMMARY_CHARS = 4000


class Conversation(BaseModel):
    name: str
    cli_session_id: str | None = None
    session_provider: str | None = None
    summary: str = ""
    summary_upto: int = 0                 # turns with turn_id <= this are inside the summary
    created_at: datetime
    updated_at: datetime


class Turn(BaseModel):
    turn_id: int
    role: Literal["user", "assistant"]
    content: str
    provider: str | None = None
    created_at: datetime


def check_name(name: str) -> str:
    if not CONVERSATION_NAME.match(name):
        raise ManagerError("Conversation name must be 1-40 characters: a-z, 0-9, _ or -")
    return name


class ConversationStore:
    def __init__(self, database_file: Path, *,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self.database_file = database_file
        self.clock = clock
        with open_database(database_file) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS manager_conversations ("
                "name TEXT PRIMARY KEY, cli_session_id TEXT, session_provider TEXT, "
                "summary TEXT NOT NULL DEFAULT '', summary_upto INTEGER NOT NULL DEFAULT 0, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS manager_turns ("
                "turn_id INTEGER PRIMARY KEY AUTOINCREMENT, conversation TEXT NOT NULL, "
                "role TEXT NOT NULL CHECK (role IN ('user', 'assistant')), "
                "content TEXT NOT NULL, provider TEXT, created_at TEXT NOT NULL)")
            connection.execute("CREATE INDEX IF NOT EXISTS manager_turns_conversation "
                               "ON manager_turns(conversation, turn_id)")

    def _now(self) -> str:
        return self.clock().isoformat()

    def _ensure(self, connection, name: str) -> None:
        now = self._now()
        connection.execute("INSERT OR IGNORE INTO manager_conversations "
                           "(name, created_at, updated_at) VALUES (?, ?, ?)", (name, now, now))

    def get(self, name: str) -> Conversation:
        check_name(name)
        with open_database(self.database_file) as connection:
            self._ensure(connection, name)
            row = connection.execute(
                "SELECT name, cli_session_id, session_provider, summary, summary_upto, "
                "created_at, updated_at FROM manager_conversations WHERE name=?",
                (name,)).fetchone()
        return Conversation(name=row[0], cli_session_id=row[1], session_provider=row[2],
                            summary=row[3], summary_upto=row[4], created_at=row[5],
                            updated_at=row[6])

    def turns_after(self, name: str, turn_id: int) -> list[Turn]:
        check_name(name)
        with open_database(self.database_file) as connection:
            rows = connection.execute(
                "SELECT turn_id, role, content, provider, created_at FROM manager_turns "
                "WHERE conversation=? AND turn_id>? ORDER BY turn_id", (name, turn_id)
            ).fetchall()
        return [Turn(turn_id=r[0], role=r[1], content=r[2], provider=r[3], created_at=r[4])
                for r in rows]

    def add_exchange(self, name: str, user_text: str, reply_text: str,
                     provider: str) -> tuple[int, int]:
        check_name(name)
        now = self._now()
        with open_database(self.database_file) as connection:
            self._ensure(connection, name)
            ids = []
            for role, content in (("user", user_text[:MAX_USER_CHARS]),
                                  ("assistant", reply_text[:MAX_REPLY_CHARS])):
                cursor = connection.execute(
                    "INSERT INTO manager_turns (conversation, role, content, provider, "
                    "created_at) VALUES (?, ?, ?, ?, ?)", (name, role, content, provider, now))
                ids.append(int(cursor.lastrowid))
            connection.execute("UPDATE manager_conversations SET updated_at=? WHERE name=?",
                               (now, name))
        return ids[0], ids[1]

    def set_session(self, name: str, session_id: str | None, provider: str | None) -> None:
        check_name(name)
        with open_database(self.database_file) as connection:
            self._ensure(connection, name)
            connection.execute(
                "UPDATE manager_conversations SET cli_session_id=?, session_provider=?, "
                "updated_at=? WHERE name=?", (session_id, provider, self._now(), name))

    def set_summary(self, name: str, summary: str, upto_turn_id: int) -> None:
        check_name(name)
        with open_database(self.database_file) as connection:
            self._ensure(connection, name)
            connection.execute(
                "UPDATE manager_conversations SET summary=?, summary_upto=?, updated_at=? "
                "WHERE name=?", (summary[:MAX_SUMMARY_CHARS], upto_turn_id, self._now(), name))

    def reset(self, name: str) -> int:
        check_name(name)
        with open_database(self.database_file) as connection:
            count = connection.execute("DELETE FROM manager_turns WHERE conversation=?",
                                       (name,)).rowcount
            connection.execute("DELETE FROM manager_conversations WHERE name=?", (name,))
        return int(count)
