"""Tests for hive.register.models."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from hive.register.models import (ItemKind, ItemStatus, Priority, Recurrence, RegisterItem,
                                  sort_key, validation_message)

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


def make(**overrides: Any) -> RegisterItem:
    data: dict[str, Any] = {"item_id": "a" * 32, "kind": "todo", "title": "Task",
                            "created_at": T0, "updated_at": T0}
    data.update(overrides)
    return RegisterItem(**data)


def message(**overrides: Any) -> str:
    with pytest.raises(ValidationError) as info:
        make(**overrides)
    return validation_message(info.value)


def test_kind_rules_required_times() -> None:
    assert "reminder needs a reminder time (--remind)" in message(kind="reminder")
    assert "deadline needs a due time (--due)" in message(kind="deadline")


def test_kind_rules_forbidden_fields() -> None:
    assert "note cannot have a due time" in message(kind="note", due_at=T0)
    assert "goal cannot have a reminder time" in message(kind="goal", remind_at=T0)
    for kind in ("plan", "goal", "note"):
        assert f"{kind} cannot repeat" in message(kind=kind, recurrence="daily")


def test_recurrence_needs_anchor() -> None:
    assert "a repeating item needs a due or reminder time" in message(recurrence="daily")
    assert make(recurrence="daily", due_at=T0).recurrence == Recurrence.DAILY


def test_title_and_body_validation() -> None:
    assert make(title="  hi  ").title == "hi"
    for bad in ("", "x" * 201, "a\nb"):
        with pytest.raises(ValidationError):
            make(title=bad)
    assert make(body="line1\nline2\tx").body == "line1\nline2\tx"
    with pytest.raises(ValidationError):
        make(body="bell\x07")
    with pytest.raises(ValidationError):
        make(body="x" * 4001)


def test_tags_normalized_and_validated() -> None:
    assert make(tags=[" Work", "work", "uni"]).tags == ["work", "uni"]
    with pytest.raises(ValidationError):
        make(tags=["bad tag"])
    with pytest.raises(ValidationError):
        make(tags=[f"t{i}" for i in range(11)])


def test_source_pattern() -> None:
    for ok in ("user", "manager", "system", "agent:lms"):
        assert make(source=ok).source == ok
    for bad in ("agent:", "Agent:x", "root"):
        with pytest.raises(ValidationError):
            make(source=bad)


def test_datetimes_normalized_to_utc() -> None:
    item = make(remind_at=datetime(2026, 12, 6, 9, 0, 0, 5, tzinfo=KHI))
    assert item.remind_at == datetime(2026, 12, 6, 4, 0, tzinfo=UTC)
    assert item.remind_at is not None and item.remind_at.microsecond == 0
    assert item.remind_at.utcoffset() == timedelta(0)
    with pytest.raises(ValidationError):
        make(remind_at=datetime(2026, 12, 6, 9, 0))


def test_secret_text_rejected_without_echo() -> None:
    secret = "sk-" + "a" * 24
    for overrides in ({"title": "api_key=abcd1234"}, {"body": f"note {secret}"}):
        text = message(**overrides)
        assert "looks like a secret" in text
        assert "abcd1234" not in text and secret not in text


def test_status_completed_at_consistency() -> None:
    assert "completed_at does not match status" in message(status="done")
    assert "completed_at does not match status" in message(completed_at=T0)
    assert make(status="cancelled", completed_at=T0).status == ItemStatus.CANCELLED


def test_sort_key_orders_timed_items_first() -> None:
    early = make(item_id="1" * 32, due_at=T0)
    late = make(item_id="2" * 32, due_at=T0 + timedelta(hours=1))
    untimed = make(item_id="3" * 32)
    high = make(item_id="4" * 32, due_at=T0, priority=Priority.HIGH)
    older = make(item_id="5" * 32, due_at=T0, created_at=T0 - timedelta(days=1))
    ordered = sorted([untimed, late, early, high, older], key=sort_key)
    assert [i.item_id[0] for i in ordered] == ["4", "5", "1", "2", "3"]
    assert ItemKind.TODO.value == "todo"
