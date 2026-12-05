"""Tests for the daemon inbox store (M12)."""

from __future__ import annotations

import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hive.core.errors import DaemonError
from hive.daemon.inbox import InboxStore, count_unread, render_inbox_digest

T0 = datetime(2026, 12, 5, 9, 30, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def make(tmp_path: Path) -> tuple[InboxStore, FakeClock]:
    clock = FakeClock(T0)
    return InboxStore(tmp_path / "hive.db", clock=clock), clock


def test_inbox_add_list_order_and_unread(tmp_path: Path) -> None:
    store, clock = make(tmp_path)
    for i in range(3):
        assert store.add("system", f"t{i}", "b", f"system:k{i}") is True
        clock.advance(minutes=1)
    assert [m.title for m in store.list()] == ["t2", "t1", "t0"]
    assert store.add("system", "dup", "b", "system:k1") is False
    assert len(store.list()) == 3 and store.unread_count() == 3
    assert stat.S_IMODE((tmp_path / "hive.db").stat().st_mode) == 0o600


def test_inbox_replace_resets_unread(tmp_path: Path) -> None:
    store, clock = make(tmp_path)
    store.add("approvals", "old", "b", "approvals:pending")
    first = store.list()[0]
    store.mark_read([first.message_id])
    clock.advance(minutes=5)
    assert store.add("approvals", "new", "b2", "approvals:pending", replace=True) is True
    rows = store.list()
    assert len(rows) == 1 and rows[0].message_id == first.message_id
    assert rows[0].title == "new" and rows[0].read_at is None


def test_inbox_resolve_prefix_errors(tmp_path: Path) -> None:
    store, _ = make(tmp_path)
    with pytest.raises(DaemonError) as bad:
        store.resolve_ref("xyz")
    assert bad.value.code == "invalid"
    with pytest.raises(DaemonError) as missing:
        store.resolve_ref("abcdef")
    assert missing.value.code == "not_found"
    with sqlite3.connect(tmp_path / "hive.db") as db:
        for mid, key in (("abcd1" + "0" * 27, "k1"), ("abcd2" + "0" * 27, "k2")):
            db.execute("INSERT INTO inbox_messages VALUES (?, ?, 'system', 't', 'b', ?, NULL)",
                       (mid, key, "2026-12-05T09:30:00+00:00"))
    with pytest.raises(DaemonError) as many:
        store.resolve_ref("abcd")
    assert many.value.code == "ambiguous"
    assert store.get("abcd1").message_id.startswith("abcd1")


def test_inbox_mark_read_and_clear(tmp_path: Path) -> None:
    store, _ = make(tmp_path)
    for i in range(3):
        store.add("system", f"t{i}", "b", f"system:k{i}")
    ids = [m.message_id for m in store.list()]
    assert store.mark_read(ids[:2]) == 2 and store.mark_read(ids[:2]) == 0
    assert store.clear() == 2
    assert store.unread_count() == 1
    assert store.clear(include_unread=True) == 1 and store.list() == []


def test_inbox_prune_keeps_unread(tmp_path: Path) -> None:
    store, clock = make(tmp_path)
    store.add("system", "old", "b", "system:old")
    store.add("system", "unread", "b", "system:unread")
    old = next(m for m in store.list() if m.title == "old")
    store.mark_read([old.message_id])
    clock.advance(days=31)
    assert store.prune(clock.now) == 1
    assert [m.title for m in store.list()] == ["unread"]
    store2, clock2 = make(tmp_path / "second")
    for i in range(600):
        store2.add("system", f"r{i}", "b", f"system:r{i}")
    with sqlite3.connect(tmp_path / "second" / "hive.db") as db:
        db.execute("UPDATE inbox_messages SET read_at=created_at")
    assert store2.prune(clock2.now) == 100
    store2.add("system", "fresh-unread", "b", "system:fresh")
    assert store2.prune(clock2.now) == 1
    assert store2.unread_count() == 1
    with sqlite3.connect(tmp_path / "second" / "hive.db") as db:
        assert db.execute("SELECT COUNT(*) FROM inbox_messages").fetchone()[0] == 500


def test_render_inbox_digest_format(tmp_path: Path) -> None:
    store, clock = make(tmp_path)
    for i in range(7):
        store.add("system", f"Title {i}", "b", f"system:k{i}")
        clock.advance(minutes=1)
    messages = store.list(limit=5)
    expected = "\n".join(["Inbox (7 unread):"]
                         + [f"- [{m.short_id}] {m.title}" for m in messages]
                         + ["- … +2 more", "Read with: hive inbox read"])
    assert render_inbox_digest(messages, total=7) == expected
    assert count_unread(tmp_path / "missing" / "hive.db") is None
    assert count_unread(tmp_path / "hive.db") == 7
