"""Tests for hive.register.service."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hive.config.schema import HiveConfig
from hive.core.errors import RegisterError, RegisterStateError
from hive.paths import HivePaths
from hive.register.models import ItemDraft, ItemFilter, ItemPatch, ItemStatus, Priority
from hive.register.service import RegisterService, open_register
from hive.register.store import RegisterStore

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
LON = ZoneInfo("Europe/London")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def make_service(tmp_path: Path, clock: FakeClock, tz: tzinfo = KHI) -> RegisterService:
    return RegisterService(RegisterStore(tmp_path / "data" / "hive.db"), tz=tz, clock=clock)


def khi(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=KHI)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def svc(tmp_path: Path, clock: FakeClock) -> RegisterService:
    return make_service(tmp_path, clock)


def test_add_sets_ids_timestamps_and_series(svc: RegisterService) -> None:
    plain = svc.add(ItemDraft(kind="todo", title="Buy milk"))
    repeating = svc.add(ItemDraft(kind="todo", title="Gym", due_at=T0, recurrence="daily"))
    assert plain.created_at == plain.updated_at == T0
    assert plain.series_id is None and plain.source == "user"
    assert repeating.series_id == repeating.item_id


def test_get_accepts_prefix(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="note", title="N"))
    assert svc.get(item.item_id[:6]) == item


def test_list_defaults_to_active_and_sorts(svc: RegisterService) -> None:
    a = svc.add(ItemDraft(kind="todo", title="Alpha", body="Mentions Zebra", tags=["work"],
                          due_at=T0 + timedelta(days=2)))
    b = svc.add(ItemDraft(kind="todo", title="Beta", due_at=T0 + timedelta(days=1)))
    g = svc.add(ItemDraft(kind="goal", title="Goal"))
    gone = svc.add(ItemDraft(kind="todo", title="Gone"))
    svc.complete(gone.item_id)
    assert [i.item_id for i in svc.list()] == [b.item_id, a.item_id, g.item_id]
    assert [i.item_id for i in svc.list(ItemFilter(statuses=[ItemStatus.DONE]))] == [gone.item_id]
    assert svc.list(ItemFilter(tag="work")) == [a]
    assert svc.list(ItemFilter(text="zEBRA")) == [a]
    assert svc.list(ItemFilter(kinds=["goal"])) == [g]
    assert len(svc.list(ItemFilter(limit=2))) == 2


def test_update_changes_fields_and_revalidates(svc: RegisterService, clock: FakeClock) -> None:
    todo = svc.add(ItemDraft(kind="todo", title="T", remind_at=T0 + timedelta(hours=1)))
    deadline = svc.add(ItemDraft(kind="deadline", title="D", due_at=T0 + timedelta(days=1)))
    clock.advance(minutes=5)
    changed = svc.update(todo.item_id, ItemPatch(title="New", priority=Priority.HIGH))
    assert changed.title == "New" and changed.priority == Priority.HIGH
    assert changed.updated_at == T0 + timedelta(minutes=5) and changed.created_at == T0
    with pytest.raises(RegisterError, match="deadline needs a due time"):
        svc.update(deadline.item_id, ItemPatch(due_at=None))
    assert svc.update(todo.item_id, ItemPatch(remind_at=None)).remind_at is None


def test_update_rejects_empty_patch_and_null_title(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="todo", title="T"))
    with pytest.raises(RegisterError, match="Nothing to change"):
        svc.update(item.item_id, ItemPatch())
    with pytest.raises(RegisterError, match="title cannot be empty"):
        svc.update(item.item_id, ItemPatch(title=None))


def test_update_on_snoozed_item_with_new_remind_reopens(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="reminder", title="R", remind_at=T0 + timedelta(hours=1)))
    assert svc.snooze(item.item_id).status == ItemStatus.SNOOZED
    updated = svc.update(item.item_id, ItemPatch(remind_at=T0 + timedelta(hours=9)))
    assert updated.status == ItemStatus.OPEN


def test_complete_non_repeating(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="todo", title="T"))
    closed, following = svc.complete(item.item_id)
    assert closed.status == ItemStatus.DONE and closed.completed_at == T0 and following is None
    with pytest.raises(RegisterStateError, match="is done"):
        svc.complete(item.item_id)


def test_complete_repeating_todo_creates_successor(svc: RegisterService) -> None:
    due = T0 - timedelta(days=2)
    item = svc.add(ItemDraft(kind="todo", title="Gym", due_at=due,
                             remind_at=due - timedelta(hours=1), recurrence="daily"))
    closed, following = svc.complete(item.item_id)
    assert following is not None
    assert following.due_at == due + timedelta(days=3)  # first daily slot after T0
    assert following.remind_at == due - timedelta(hours=1) + timedelta(days=3)
    assert following.series_id == item.series_id and following.item_id != item.item_id
    assert following.status == ItemStatus.OPEN and following.last_reminded_at is None
    assert svc.get(following.item_id) == following and closed.status == ItemStatus.DONE


def test_complete_repeating_reminder_ends_series(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="reminder", title="R", remind_at=T0 + timedelta(hours=1),
                             recurrence="daily"))
    closed, following = svc.complete(item.item_id)
    assert closed.status == ItemStatus.DONE and following is None


def test_snooze_rules(svc: RegisterService, clock: FakeClock) -> None:
    item = svc.add(ItemDraft(kind="todo", title="T"))
    snoozed = svc.snooze(item.item_id)
    assert snoozed.remind_at == T0 + timedelta(minutes=60)
    assert snoozed.status == ItemStatus.SNOOZED
    with pytest.raises(RegisterError, match="must be in the future"):
        svc.snooze(item.item_id, T0 - timedelta(minutes=1))
    goal = svc.add(ItemDraft(kind="goal", title="G"))
    with pytest.raises(RegisterError, match="A goal cannot be snoozed"):
        svc.snooze(goal.item_id)
    note = svc.add(ItemDraft(kind="note", title="N"))
    with pytest.raises(RegisterError, match="A note cannot be snoozed"):
        svc.snooze(note.item_id)
    svc.cancel(item.item_id)
    with pytest.raises(RegisterStateError):
        svc.snooze(item.item_id)


def test_cancel_closes_and_stops_series(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="todo", title="T", due_at=T0 + timedelta(days=1),
                             recurrence="daily"))
    cancelled = svc.cancel(item.item_id)
    assert cancelled.status == ItemStatus.CANCELLED and cancelled.completed_at == T0
    assert svc.list() == []
    with pytest.raises(RegisterStateError):
        svc.cancel(item.item_id)


def test_delete_returns_item_and_removes_it(svc: RegisterService) -> None:
    item = svc.add(ItemDraft(kind="todo", title="T"))
    svc.complete(item.item_id)
    assert svc.delete(item.item_id[:8]).item_id == item.item_id
    with pytest.raises(RegisterError):
        svc.get(item.item_id)


def test_overdue_and_today_partition(svc: RegisterService) -> None:
    past = svc.add(ItemDraft(kind="deadline", title="past", due_at=khi(5, 11)))
    tonight = svc.add(ItemDraft(kind="deadline", title="tonight", due_at=khi(5, 20)))
    tomorrow = svc.add(ItemDraft(kind="deadline", title="tomorrow", due_at=khi(6, 1)))
    stale = svc.add(ItemDraft(kind="reminder", title="stale", remind_at=khi(4, 21)))
    svc.add(ItemDraft(kind="note", title="note"))
    finished = svc.add(ItemDraft(kind="deadline", title="done", due_at=khi(5, 11)))
    svc.complete(finished.item_id)
    assert {i.item_id for i in svc.overdue()} == {past.item_id, stale.item_id}
    assert [i.item_id for i in svc.today()] == [tonight.item_id]
    assert tomorrow.item_id not in {i.item_id for i in svc.today()}
    assert svc.is_overdue(past, T0) and not svc.is_today(past, T0)


def test_upcoming_window_and_bounds(svc: RegisterService) -> None:
    inside = svc.add(ItemDraft(kind="todo", title="in", due_at=khi(8, 10)))
    svc.add(ItemDraft(kind="todo", title="far", due_at=khi(20, 10)))
    svc.add(ItemDraft(kind="todo", title="today", due_at=khi(5, 22)))
    assert [i.item_id for i in svc.upcoming()] == [inside.item_id]
    assert len(svc.upcoming(days=30)) == 2
    for days in (0, 61):
        with pytest.raises(RegisterError):
            svc.upcoming(days=days)


def test_open_goals_sorted_by_priority(svc: RegisterService) -> None:
    low = svc.add(ItemDraft(kind="goal", title="low", priority="low"))
    high = svc.add(ItemDraft(kind="goal", title="high", priority="high"))
    svc.add(ItemDraft(kind="todo", title="not a goal"))
    assert [g.item_id for g in svc.open_goals()] == [high.item_id, low.item_id]


def test_due_reminders_and_mark_reminded(svc: RegisterService, clock: FakeClock) -> None:
    item = svc.add(ItemDraft(kind="reminder", title="R", remind_at=T0 + timedelta(minutes=10)))
    assert svc.due_reminders() == []
    clock.advance(minutes=10)
    assert [i.item_id for i in svc.due_reminders()] == [item.item_id]
    assert svc.mark_reminded(item.item_id).last_reminded_at == clock.now
    assert svc.due_reminders() == []
    svc.snooze(item.item_id, clock.now + timedelta(minutes=30))
    assert svc.due_reminders() == []
    clock.advance(minutes=31)
    assert len(svc.due_reminders()) == 1
    assert svc.mark_reminded(item.item_id).status == ItemStatus.OPEN
    assert svc.due_reminders() == []


def test_mark_reminded_advances_repeating_reminder(svc: RegisterService,
                                                   clock: FakeClock) -> None:
    item = svc.add(ItemDraft(kind="reminder", title="R", remind_at=khi(5, 9), recurrence="daily"))
    updated = svc.mark_reminded(item.item_id)
    assert updated.remind_at == khi(6, 9).astimezone(UTC)
    assert svc.due_reminders() == []
    clock.now = khi(6, 9, 1).astimezone(UTC)
    assert [i.item_id for i in svc.due_reminders()] == [item.item_id]


def test_daily_brief_contents_and_caps(svc: RegisterService) -> None:
    for n in range(12):
        svc.add(ItemDraft(kind="todo", title=f"up{n}", due_at=khi(7, 10) + timedelta(minutes=n)))
    for n in range(6):
        svc.add(ItemDraft(kind="goal", title=f"goal{n}"))
    brief = svc.daily_brief()
    assert len(brief.upcoming) == 10 and len(brief.goals) == 5
    assert brief.date_local == "2026-12-05" and brief.weekday == "Sat"
    assert brief.timezone == "Asia/Karachi"
    json.dumps(brief.to_dict(KHI))


def test_naive_clock_rejected(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeClock(datetime(2026, 12, 5, 9, 30)))
    with pytest.raises(ValueError):
        service.now()


def test_open_register_uses_config_timezone_and_snooze(tmp_path: Path) -> None:
    config = HiveConfig(core={"timezone": "Europe/London"}, register={"default_snooze_minutes": 15})
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    service = open_register(config, paths)
    assert service.tz.key == "Europe/London"  # type: ignore[attr-defined]
    assert service.default_snooze_minutes == 15
