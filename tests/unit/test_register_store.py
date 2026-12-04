"""Tests for hive.register.store."""

from __future__ import annotations

import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hive.core.checkpoint import TaskStore
from hive.core.errors import RegisterAmbiguous, RegisterError, RegisterNotFound
from hive.memory.store import MemoryStore
from hive.register.models import ItemKind, ItemStatus, RegisterItem
from hive.register.store import RegisterStore

UTC = timezone.utc
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


def make(item_id: str, **overrides: Any) -> RegisterItem:
    data: dict[str, Any] = {"item_id": item_id, "kind": "todo", "title": "Task",
                            "created_at": T0, "updated_at": T0}
    data.update(overrides)
    return RegisterItem(**data)


def tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as db:
        return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_store_creates_table_and_file_mode(tmp_path: Path) -> None:
    path = tmp_path / "data" / "hive.db"
    RegisterStore(path)
    RegisterStore(path)
    assert "register_items" in tables(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_insert_get_round_trip(tmp_path: Path) -> None:
    store = RegisterStore(tmp_path / "hive.db")
    item = make("a" * 32, kind="deadline", title="DSA", body="b", due_at=T0 + timedelta(days=1),
                remind_at=T0, tags=["uni"], priority="high", recurrence="daily",
                series_id="a" * 32, source="manager", last_reminded_at=T0)
    store.insert(item)
    assert store.get(item.item_id) == item


def test_resolve_ref_prefix_rules(tmp_path: Path) -> None:
    store = RegisterStore(tmp_path / "hive.db")
    ids = ["abcd" + "0" * 28, "abce" + "1" * 28, "abcd" + "2" * 28]
    for item_id in ids:
        store.insert(make(item_id))
    assert store.resolve_ref(ids[1]) == ids[1]
    assert store.resolve_ref("abce1111") == ids[1]
    assert store.resolve_ref("ABCE") == ids[1]
    for bad in ("abc", "zzzz", "ab%d"):
        with pytest.raises(RegisterError):
            store.resolve_ref(bad)
    with pytest.raises(RegisterNotFound):
        store.resolve_ref("ffff")
    with pytest.raises(RegisterAmbiguous):
        store.resolve_ref("abcd")


def test_select_filters_by_kind_status_and_times(tmp_path: Path) -> None:
    store = RegisterStore(tmp_path / "hive.db")
    early = make("1" * 32, due_at=T0)
    later = make("2" * 32, due_at=T0 + timedelta(hours=1), remind_at=T0 + timedelta(hours=5))
    goal = make("3" * 32, kind="goal", title="G")
    done = make("4" * 32, status="done", completed_at=T0, due_at=T0)
    for item in (early, later, goal, done):
        store.insert(item)

    def ids(**kw: Any) -> set[str]:
        return {i.item_id[0] for i in store.select(**kw)}

    assert ids() == {"1", "2", "3", "4"}
    assert ids(kinds=[ItemKind.GOAL]) == {"3"}
    assert ids(statuses=[ItemStatus.DONE]) == {"4"}
    assert ids(due_from=T0, due_to=T0 + timedelta(hours=1)) == {"1", "4"}
    assert ids(due_from=T0 + timedelta(hours=1)) == {"2"}
    assert ids(remind_to=T0 + timedelta(hours=5)) == {"2"}
    assert ids(remind_to=T0 + timedelta(hours=4)) == set()


def test_apply_is_atomic_on_error(tmp_path: Path) -> None:
    store = RegisterStore(tmp_path / "hive.db")
    item = store.insert(make("a" * 32))

    def boom(current: RegisterItem) -> tuple[RegisterItem, RegisterItem | None]:
        raise RuntimeError("fail")

    with pytest.raises(RuntimeError):
        store.apply(item.item_id, boom)
    assert store.get(item.item_id) == item
    assert len(store.select()) == 1
    with pytest.raises(RegisterNotFound):
        store.apply("f" * 32, lambda c: (c, None))


def test_apply_inserts_extra_item(tmp_path: Path) -> None:
    store = RegisterStore(tmp_path / "hive.db")
    item = store.insert(make("a" * 32))
    extra = make("b" * 32, title="Extra")
    updated, returned = store.apply(
        item.item_id, lambda c: (c.model_copy(update={"title": "Changed"}), extra))
    assert returned == extra and store.get("b" * 32).title == "Extra"
    assert store.get(item.item_id).title == updated.title == "Changed"
    with pytest.raises(RegisterError):
        store.apply(item.item_id, lambda c: (make("c" * 32), None))


def test_delete_unknown_raises_not_found(tmp_path: Path) -> None:
    store = RegisterStore(tmp_path / "hive.db")
    with pytest.raises(RegisterNotFound):
        store.delete("a" * 32)
    store.insert(make("a" * 32))
    store.delete("a" * 32)
    assert store.select() == []


def test_existing_tables_untouched(tmp_path: Path) -> None:
    path = tmp_path / "hive.db"
    MemoryStore(path)
    TaskStore(path)
    before = tables(path)
    RegisterStore(path)
    assert before <= tables(path) and {"skills", "tasks"} <= tables(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version FROM schema_version").fetchall() == [(0,)]
