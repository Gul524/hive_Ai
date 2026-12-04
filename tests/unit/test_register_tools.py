"""Tests for hive.register.tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from hive.core.errors import StateError
from hive.register import tools
from hive.register.service import RegisterService
from hive.register.store import RegisterStore

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)

ITEM_KEYS = {"id", "short_id", "kind", "title", "body", "status", "priority", "tags", "source",
             "recurrence", "series_id", "due_at", "due_local", "remind_at", "remind_local",
             "last_reminded_at", "created_at", "updated_at", "completed_at"}


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def make_service(tmp_path: Path, clock: FakeClock) -> RegisterService:
    return RegisterService(RegisterStore(tmp_path / "data" / "hive.db"), tz=KHI, clock=clock)


def code(result: dict) -> str:
    assert result["ok"] is False
    return result["error"]["code"]


def test_tool_add_returns_json_safe_dict(tmp_path: Path) -> None:
    svc = make_service(tmp_path, FakeClock(T0))
    result = tools.register_add(svc, kind="deadline", title="DSA", due="2026-12-24")
    assert json.loads(json.dumps(result)) == result
    assert result["ok"] is True and set(result["item"]) == ITEM_KEYS
    assert result["item"]["source"] == "manager"
    assert result["item"]["due_local"].endswith("+05:00")
    assert result["item"]["due_at"] == "2026-12-24T18:59:00+00:00"


def test_tool_errors_are_dicts_not_exceptions(tmp_path: Path) -> None:
    svc = make_service(tmp_path, FakeClock(T0))
    assert code(tools.register_get(svc, item_id="ffff")) == "not_found"
    assert code(tools.register_add(svc, kind="task", title="x")) == "invalid"
    assert code(tools.register_add(svc, kind="todo", title="x", due="someday")) == "bad_time"
    assert code(tools.register_add(svc, kind="deadline", title="x")) == "invalid"
    item = tools.register_add(svc, kind="todo", title="x")["item"]
    assert tools.register_complete(svc, item_id=item["id"])["ok"] is True
    assert code(tools.register_complete(svc, item_id=item["id"])) == "conflict"
    assert code(tools.register_get(svc, item_id="zz")) == "invalid"


def test_tool_rejects_user_source_and_bad_agent_source(tmp_path: Path) -> None:
    svc = make_service(tmp_path, FakeClock(T0))
    for bad in ("user", "agent:", "root", "Agent:x"):
        assert code(tools.register_add(svc, kind="note", title="x", source=bad)) == "invalid"
    assert tools.register_add(svc, kind="note", title="x", source="agent:lms")["ok"] is True
    assert tools.register_add(svc, kind="note", title="y", source="system")["ok"] is True


def test_tool_list_limit_bounds_and_filters(tmp_path: Path) -> None:
    svc = make_service(tmp_path, FakeClock(T0))
    tools.register_add(svc, kind="goal", title="g")
    tools.register_add(svc, kind="todo", title="t")
    assert code(tools.register_list(svc, limit=0)) == "invalid"
    assert code(tools.register_list(svc, limit=101)) == "invalid"
    result = tools.register_list(svc, kinds=["goal"])
    assert result["count"] == 1 == len(result["items"])
    assert tools.register_list(svc)["count"] == 2
    assert code(tools.register_list(svc, kinds=["bogus"])) == "invalid"


def test_tool_update_clear_semantics(tmp_path: Path) -> None:
    svc = make_service(tmp_path, FakeClock(T0))
    item = tools.register_add(svc, kind="todo", title="t", body="b", remind="+1h",
                              tags=["x"])["item"]
    assert tools.register_update(svc, item_id=item["id"], clear=["remind"])["item"][
        "remind_at"] is None
    assert code(tools.register_update(svc, item_id=item["id"], remind="+1h",
                                      clear=["remind"])) == "invalid"
    assert code(tools.register_update(svc, item_id=item["id"], clear=["title"])) == "invalid"
    result = tools.register_update(svc, item_id=item["id"], priority="high")["item"]
    assert result["priority"] == "high" and result["body"] == "b" and result["tags"] == ["x"]
    cleared = tools.register_update(svc, item_id=item["id"], clear=["body", "tags"])["item"]
    assert cleared["body"] == "" and cleared["tags"] == []
    assert code(tools.register_update(svc, item_id=item["id"])) == "invalid"


def test_tool_complete_returns_next_item(tmp_path: Path) -> None:
    svc = make_service(tmp_path, FakeClock(T0))
    item = tools.register_add(svc, kind="todo", title="gym", due="+1d", recurrence="daily")["item"]
    result = tools.register_complete(svc, item_id=item["id"])
    assert result["item"]["status"] == "done" and result["next_item"]["status"] == "open"
    plain = tools.register_add(svc, kind="todo", title="p")["item"]
    assert tools.register_complete(svc, item_id=plain["id"])["next_item"] is None
    assert tools.register_snooze(svc, item_id=tools.register_add(
        svc, kind="todo", title="s")["item"]["id"])["item"]["status"] == "snoozed"
    c = tools.register_add(svc, kind="todo", title="c")["item"]
    assert tools.register_cancel(svc, item_id=c["id"])["item"]["status"] == "cancelled"


def test_tool_due_is_read_only(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    svc = make_service(tmp_path, clock)
    tools.register_add(svc, kind="reminder", title="r", remind="+5m")
    clock.advance(minutes=10)
    first, second = tools.register_due(svc), tools.register_due(svc)
    assert first["ok"] is True and len(first["due_reminders"]) == 1
    assert first == second and first["now_local"].endswith("+05:00")
    assert svc.list()[0].last_reminded_at is None
    json.dumps(first)


def test_tool_storage_error_code(tmp_path: Path) -> None:
    class BrokenStore(RegisterStore):
        def resolve_ref(self, ref: str) -> str:
            raise StateError("disk gone")

    svc = RegisterService(BrokenStore(tmp_path / "hive.db"), tz=KHI, clock=FakeClock(T0))
    result = tools.register_get(svc, item_id="a" * 32)
    assert result == {"ok": False, "error": {"code": "storage", "message": "disk gone"}}
