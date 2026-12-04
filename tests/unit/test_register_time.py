"""Tests for hive.register.timeutil."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hive.core.errors import ConfigurationError, TimeParseError
from hive.register.timeutil import (DUE_DEFAULT_TIME, REMIND_DEFAULT_TIME, format_local,
                                    local_day_bounds, next_occurrence_steps, parse_when,
                                    resolve_timezone, shift_local, storage_text, to_utc,
                                    tz_label, utc_offset_text)

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
LON = ZoneInfo("Europe/London")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


def parse(text: str, default=REMIND_DEFAULT_TIME, now: datetime = T0) -> datetime:
    return parse_when(text, now=now, tz=KHI, default_time=default)


def test_parse_relative_offsets() -> None:
    assert parse("+30m") == T0 + timedelta(minutes=30)
    assert parse("+2h") == T0 + timedelta(hours=2)
    assert parse("+3d") == T0 + timedelta(days=3)
    assert parse("+1w") == T0 + timedelta(weeks=1)
    with pytest.raises(TimeParseError):
        parse("+0m")


def test_parse_day_words_use_default_time() -> None:
    assert parse("tomorrow") == datetime(2026, 12, 6, 4, 0, tzinfo=UTC)
    assert parse("tomorrow 18:30") == datetime(2026, 12, 6, 13, 30, tzinfo=UTC)
    assert parse("today", DUE_DEFAULT_TIME) == datetime(2026, 12, 5, 18, 59, tzinfo=UTC)


def test_parse_weekday_is_strictly_after_today() -> None:
    assert parse("sat") == datetime(2026, 12, 12, 4, 0, tzinfo=UTC)
    assert parse("mon 08:00") == datetime(2026, 12, 7, 3, 0, tzinfo=UTC)


def test_parse_clock_time_is_today_even_if_past() -> None:
    assert parse("09:00") == datetime(2026, 12, 5, 4, 0, tzinfo=UTC)


def test_parse_iso_forms() -> None:
    assert parse("2026-12-24", DUE_DEFAULT_TIME) == datetime(2026, 12, 24, 18, 59, tzinfo=UTC)
    assert parse("2026-12-24 17:00") == datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert parse("2026-12-24T17:00+00:00") == datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
    assert parse("2026-12-24T17:00Z") == datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
    result = parse("2026-12-24T17:00:00.123456+00:00")
    assert result.microsecond == 0


def test_parse_rejects_garbage_and_long_text() -> None:
    for bad in ("next friday evening", "2026-02-30", "25:00", "", "x" * 65):
        with pytest.raises(TimeParseError) as info:
            parse(bad)
        assert "Use e.g." in str(info.value)


def test_to_utc_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        to_utc(datetime(2026, 1, 1))


def test_storage_text_has_fixed_format() -> None:
    for value in (T0, datetime(2026, 1, 1, 5, 6, 7, 999, tzinfo=KHI)):
        text = storage_text(value)
        assert text is not None and text.endswith("+00:00") and len(text) == 25
        assert "." not in text
    assert storage_text(None) is None


def test_local_day_bounds_karachi_and_dst_day() -> None:
    assert local_day_bounds(T0, KHI) == (datetime(2026, 12, 4, 19, 0, tzinfo=UTC),
                                         datetime(2026, 12, 5, 19, 0, tzinfo=UTC))
    start, end = local_day_bounds(datetime(2026, 10, 25, 12, 0, tzinfo=UTC), LON)
    assert end - start == timedelta(hours=25)


def test_shift_local_keeps_wall_time_across_dst() -> None:
    before = datetime(2026, 10, 24, 8, 0, tzinfo=UTC)  # 09:00 BST
    assert shift_local(before, 1, LON) == datetime(2026, 10, 25, 9, 0, tzinfo=UTC)


def test_next_occurrence_steps_skips_missed_days() -> None:
    after = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)
    anchor = after - timedelta(days=10, hours=1)
    assert next_occurrence_steps(anchor, 1, UTC, after) == 11
    assert next_occurrence_steps(anchor, 7, UTC, after) == 2
    assert next_occurrence_steps(after + timedelta(days=3), 1, UTC, after) >= 1


def test_format_local_variants() -> None:
    assert format_local(T0, KHI, now=T0) == "14:30"
    due = datetime(2026, 12, 3, 18, 59, tzinfo=UTC)
    assert format_local(due, KHI, now=T0) == "Thu 03 Dec 23:59"
    assert format_local(datetime(2027, 12, 3, 18, 59, tzinfo=UTC), KHI,
                        now=T0) == "Fri 03 Dec 2027 23:59"


def test_resolve_timezone_order(tmp_path: Path) -> None:
    assert resolve_timezone("Europe/London", environ={"TZ": "Asia/Karachi"}) == LON
    with pytest.raises(ConfigurationError):
        resolve_timezone("No/Such_Zone")
    assert resolve_timezone(None, environ={"TZ": ":Europe/London"}).key == "Europe/London"
    zone_dir = tmp_path / "usr" / "share" / "zoneinfo" / "Asia"
    zone_dir.mkdir(parents=True)
    target = zone_dir / "Karachi"
    target.write_text("")
    link = tmp_path / "localtime"
    link.symlink_to(target)
    assert resolve_timezone(None, environ={}, localtime=link).key == "Asia/Karachi"
    plain = tmp_path / "plain"
    plain.write_text("")
    assert resolve_timezone(None, environ={"TZ": "Bad/Zone"}, localtime=plain) is not None


def test_tz_label_and_offset() -> None:
    assert tz_label(KHI, T0) == "Asia/Karachi"
    assert utc_offset_text(KHI, T0) == "UTC+05:00"
    assert utc_offset_text(ZoneInfo("America/New_York"), T0) == "UTC-05:00"
