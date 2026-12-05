"""Tests for the pure daemon schedule helpers (M12)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from hive.daemon.schedule import QuietHours, backoff_delay, brief_due, stale_after_seconds

KHI = ZoneInfo("Asia/Karachi")
NY = ZoneInfo("America/New_York")


def khi(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KHI)


def test_brief_due_before_at_and_after_time() -> None:
    assert brief_due(khi(5, 7, 59), KHI, "08:00", None) is None
    assert brief_due(khi(5, 8, 0), KHI, "08:00", None) == "2026-12-05"
    assert brief_due(khi(5, 14, 30), KHI, "08:00", None) == "2026-12-05"
    assert brief_due(khi(5, 14, 30), KHI, "08:00", "2026-12-05") is None


def test_brief_due_catch_up_same_day_only() -> None:
    assert brief_due(khi(5, 23, 59), KHI, "08:00", "2026-12-04") == "2026-12-05"
    assert brief_due(khi(6, 0, 10), KHI, "08:00", "2026-12-05") is None
    assert brief_due(khi(6, 0, 10), KHI, "08:00", "2026-12-04") is None


def test_brief_due_uses_local_zone_and_dst() -> None:
    utc = timezone.utc
    assert brief_due(datetime(2026, 3, 8, 12, 30, tzinfo=utc), NY, "08:00", None) == "2026-03-08"
    assert brief_due(datetime(2026, 3, 8, 11, 30, tzinfo=utc), NY, "08:00", None) is None


def test_quiet_hours_parse_and_contains() -> None:
    q = QuietHours.parse("22:30-07:00")
    assert q is not None
    assert q.contains(khi(5, 23), KHI) and q.contains(khi(5, 6, 59), KHI)
    assert q.contains(khi(5, 22, 30), KHI)
    assert not q.contains(khi(5, 7), KHI) and not q.contains(khi(5, 22, 29), KHI)
    day = QuietHours.parse("09:00-17:00")
    assert day is not None
    assert day.contains(khi(5, 9), KHI) and not day.contains(khi(5, 17), KHI)
    assert QuietHours.parse(None) is None


def test_backoff_delay_doubles_and_caps() -> None:
    assert [backoff_delay(n, 30, 900) for n in (1, 2, 3, 6, 10)] == [30, 60, 120, 900, 900]
    with pytest.raises(ValueError):
        backoff_delay(0, 30, 900)
    assert stale_after_seconds(30, 90) == 210
