"""SQLite persistence for register items (no business rules)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path

from hive.core.errors import RegisterAmbiguous, RegisterError, RegisterNotFound
from hive.core.state import open_database
from hive.register.models import PRIORITY_RANK, ItemKind, ItemStatus, RegisterItem
from hive.register.timeutil import storage_text

Change = Callable[[RegisterItem], tuple[RegisterItem, RegisterItem | None]]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS register_items (
    item_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL,
    due_at TEXT,
    remind_at TEXT,
    last_reminded_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS register_items_due ON register_items(status, due_at);
CREATE INDEX IF NOT EXISTS register_items_remind ON register_items(status, remind_at);
"""
_REF = re.compile(r"^[0-9a-f]{4,32}$")


def _row(item: RegisterItem) -> tuple:
    return (item.item_id, item.kind.value, item.status.value, PRIORITY_RANK[item.priority],
            storage_text(item.due_at), storage_text(item.remind_at),
            storage_text(item.last_reminded_at), storage_text(item.created_at),
            storage_text(item.updated_at), storage_text(item.completed_at),
            item.model_dump_json())


def _insert(db: sqlite3.Connection, item: RegisterItem) -> None:
    db.execute("INSERT INTO register_items VALUES (?,?,?,?,?,?,?,?,?,?,?)", _row(item))


class RegisterStore:
    def __init__(self, database_file: Path) -> None:
        self.database_file = database_file
        with open_database(database_file) as db:
            db.executescript(_SCHEMA)

    def insert(self, item: RegisterItem) -> RegisterItem:
        with open_database(self.database_file) as db:
            _insert(db, item)
        return item

    def get(self, item_id: str) -> RegisterItem:
        with open_database(self.database_file) as db:
            row = db.execute("SELECT record_json FROM register_items WHERE item_id=?",
                             (item_id,)).fetchone()
        if row is None:
            raise RegisterNotFound(f"No register item matches '{item_id}'")
        return RegisterItem.model_validate_json(row[0])

    def resolve_ref(self, ref: str) -> str:
        r = ref.strip().lower()
        if not _REF.match(r):
            raise RegisterError("Item id must be 4-32 hex characters (see 'hive register list')")
        with open_database(self.database_file) as db:
            rows = db.execute("SELECT item_id FROM register_items WHERE item_id LIKE ? LIMIT 3",
                              (r + "%",)).fetchall()
        if not rows:
            raise RegisterNotFound(f"No register item matches '{r}'")
        if len(rows) > 1:
            raise RegisterAmbiguous(f"'{r}' matches more than one item; type more characters")
        return str(rows[0][0])

    def select(self, *, kinds: Collection[ItemKind] | None = None,
               statuses: Collection[ItemStatus] | None = None,
               due_from: datetime | None = None, due_to: datetime | None = None,
               remind_to: datetime | None = None) -> list[RegisterItem]:
        where: list[str] = []
        params: list[str] = []
        if kinds is not None:
            where.append(f"kind IN ({','.join('?' * len(kinds))})")
            params += [ItemKind(k).value for k in kinds]
        if statuses is not None:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            params += [ItemStatus(s).value for s in statuses]
        if due_from is not None:
            where.append("due_at IS NOT NULL AND due_at >= ?")
            params.append(storage_text(due_from) or "")
        if due_to is not None:
            where.append("due_at IS NOT NULL AND due_at < ?")
            params.append(storage_text(due_to) or "")
        if remind_to is not None:
            where.append("remind_at IS NOT NULL AND remind_at <= ?")
            params.append(storage_text(remind_to) or "")
        sql = "SELECT record_json FROM register_items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with open_database(self.database_file) as db:
            rows = db.execute(sql, params).fetchall()
        return [RegisterItem.model_validate_json(r[0]) for r in rows]

    def apply(self, item_id: str, change: Change) -> tuple[RegisterItem, RegisterItem | None]:
        with open_database(self.database_file) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT record_json FROM register_items WHERE item_id=?",
                             (item_id,)).fetchone()
            if row is None:
                raise RegisterNotFound(f"No register item matches '{item_id}'")
            updated, extra = change(RegisterItem.model_validate_json(row[0]))
            if updated.item_id != item_id:
                raise RegisterError("internal: item id changed")
            values = _row(updated)
            db.execute(
                "UPDATE register_items SET kind=?, status=?, priority=?, due_at=?, remind_at=?, "
                "last_reminded_at=?, created_at=?, updated_at=?, completed_at=?, record_json=? "
                "WHERE item_id=?", values[1:] + (item_id,))
            if extra is not None:
                _insert(db, extra)
        return updated, extra

    def delete(self, item_id: str) -> None:
        with open_database(self.database_file) as db:
            cursor = db.execute("DELETE FROM register_items WHERE item_id=?", (item_id,))
            if cursor.rowcount != 1:
                raise RegisterNotFound(f"No register item matches '{item_id}'")
