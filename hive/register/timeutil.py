"""Time helpers for the register: clock, time zones, parsing, formatting, recurrence math."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hive.core.errors import ConfigurationError, TimeParseError

Clock = Callable[[], datetime]  # must return an aware datetime

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DUE_DEFAULT_TIME = time(23, 59)  # "--due 2026-12-24" means end of that day
REMIND_DEFAULT_TIME = time(9, 0)  # "--remind tomorrow" means 09:00

_CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_RELATIVE = re.compile(r"\+(\d{1,4})([mhdw])")
_DAY_WORD = re.compile(
    r"(today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday"
    r"|mon|tue|wed|thu|fri|sat|sun)(?: (" + _CLOCK + r"))?")
_CLOCK_ONLY = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


def to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc).replace(microsecond=0)


def storage_text(value: datetime | None) -> str | None:
    return None if value is None else to_utc(value).isoformat()


def resolve_timezone(name: str | None, *, environ: Mapping[str, str] | None = None,
                     localtime: Path = Path("/etc/localtime")) -> tzinfo:
    if name is not None:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigurationError(f"Unknown time zone: {name}") from exc
    env = os.environ if environ is None else environ
    tz_name = env.get("TZ", "").lstrip(":")
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    try:
        if localtime.is_symlink():
            parts = localtime.resolve().parts
            if "zoneinfo" in parts:
                index = len(parts) - 1 - parts[::-1].index("zoneinfo")
                return ZoneInfo("/".join(parts[index + 1:]))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def utc_offset_text(tz: tzinfo, at: datetime) -> str:
    offset = at.astimezone(tz).utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{rest:02d}"


def tz_label(tz: tzinfo, at: datetime) -> str:
    key = getattr(tz, "key", None)
    if key:
        return str(key)
    name = at.astimezone(tz).tzname()
    return name if name else utc_offset_text(tz, at)


def local_day_bounds(now: datetime, tz: tzinfo) -> tuple[datetime, datetime]:
    day = now.astimezone(tz).date()
    start = datetime.combine(day, time(0), tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
    return to_utc(start), to_utc(end)


def shift_local(value: datetime, days: int, tz: tzinfo) -> datetime:
    """Move by whole days keeping the local wall-clock time (stable across DST)."""
    loc = value.astimezone(tz)
    return to_utc(datetime.combine(loc.date() + timedelta(days=days),
                                   loc.time().replace(tzinfo=None), tzinfo=tz))


def next_occurrence_steps(anchor: datetime, step_days: int, tz: tzinfo, after: datetime) -> int:
    n = max(1, (after - anchor).days // step_days)
    while n > 1 and shift_local(anchor, (n - 1) * step_days, tz) > after:
        n -= 1
    while shift_local(anchor, n * step_days, tz) <= after:
        n += 1
    return n


def format_local(value: datetime, tz: tzinfo, *, now: datetime) -> str:
    loc = value.astimezone(tz)
    today = now.astimezone(tz).date()
    clock = f"{loc.hour:02d}:{loc.minute:02d}"
    if loc.date() == today:
        return clock
    stamp = f"{WEEKDAYS[loc.weekday()]} {loc.day:02d} {MONTHS[loc.month - 1]}"
    if loc.year != today.year:
        stamp += f" {loc.year}"
    return f"{stamp} {clock}"


def _error(text: str) -> TimeParseError:
    return TimeParseError(
        f"Cannot read time '{text.strip()[:64]}'. "
        "Use e.g. 2026-12-24 17:00, tomorrow 09:00, fri 18:00, 17:30, +2h")


def _local(day: date, at: time, tz: tzinfo) -> datetime:
    return datetime.combine(day, at, tzinfo=tz)


def _clock_value(text: str) -> time:
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def parse_when(text: str, *, now: datetime, tz: tzinfo, default_time: time) -> datetime:
    t = text.strip().lower()
    if not t or len(t) > 64:
        raise _error(text)
    now = to_utc(now)
    today = now.astimezone(tz).date()
    if t == "now":
        return now
    if m := _RELATIVE.fullmatch(t):
        amount = int(m.group(1))
        if amount == 0:
            raise _error(text)
        return to_utc(now + timedelta(**{_UNITS[m.group(2)]: amount}))
    if m := _DAY_WORD.fullmatch(t):
        word = m.group(1)
        if word == "today":
            day = today
        elif word == "tomorrow":
            day = today + timedelta(days=1)
        else:
            target = [d.lower() for d in WEEKDAYS].index(word[:3])
            day = today + timedelta(days=(target - today.weekday() - 1) % 7 + 1)
        at = _clock_value(m.group(2)) if m.group(2) else default_time
        return to_utc(_local(day, at, tz))
    if _CLOCK_ONLY.fullmatch(t):
        return to_utc(_local(today, _clock_value(t), tz))
    if _DATE_ONLY.fullmatch(t):
        try:
            return to_utc(_local(date.fromisoformat(t), default_time, tz))
        except ValueError:
            raise _error(text) from None
    if ":" in t:
        try:
            parsed = datetime.fromisoformat(text.strip())
        except ValueError:
            raise _error(text) from None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return to_utc(parsed)
    raise _error(text)
