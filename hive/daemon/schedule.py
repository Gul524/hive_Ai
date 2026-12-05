"""Pure time helpers for the daemon: brief timing, quiet hours, backoff."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo

LATE_AFTER = timedelta(minutes=15)


def parse_hhmm(text: str) -> time:
    """`"08:05"` -> `time(8, 5)`; raises ValueError otherwise."""
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() and len(p) == 2 for p in parts):
        raise ValueError(f"Invalid time '{text}', expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if hour > 23 or minute > 59:
        raise ValueError(f"Invalid time '{text}', expected HH:MM")
    return time(hour, minute)


def brief_due(now: datetime, tz: tzinfo, brief_time: str,
              last_sent_date: str | None) -> str | None:
    """Return the local date to send a brief for, or None when nothing is due."""
    local = now.astimezone(tz)
    today = local.date().isoformat()
    if last_sent_date == today:
        return None
    target = datetime.combine(local.date(), parse_hhmm(brief_time), tzinfo=tz)
    return today if local >= target else None


@dataclass(frozen=True)
class QuietHours:
    start: time
    end: time

    @classmethod
    def parse(cls, text: str | None) -> "QuietHours | None":
        if text is None:
            return None
        start, _, end = text.partition("-")
        return cls(parse_hhmm(start), parse_hhmm(end))

    def contains(self, now: datetime, tz: tzinfo) -> bool:
        t = now.astimezone(tz).time().replace(second=0, microsecond=0)
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end


def backoff_delay(failures: int, base: float, cap: float) -> float:
    if failures < 1:
        raise ValueError("failures must be at least 1")
    return min(cap, base * 2 ** (failures - 1))


def stale_after_seconds(tick_seconds: int, model_timeout_seconds: int) -> int:
    return 3 * tick_seconds + model_timeout_seconds + 30
