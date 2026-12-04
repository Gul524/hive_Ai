"""Register business rules: add, update, complete, snooze, time queries, M12 API."""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from typing import Any

from pydantic import BaseModel, ValidationError

from hive.config.schema import HiveConfig
from hive.core.errors import RegisterError, RegisterStateError
from hive.core.models import new_id
from hive.paths import HivePaths
from hive.register.models import (ACTIVE_STATUSES, KIND_RULES, PRIORITY_RANK, RECURRENCE_DAYS,
                                  ItemDraft, ItemFilter, ItemKind, ItemPatch, ItemStatus,
                                  Recurrence, RegisterItem, item_to_dict, sort_key,
                                  validation_message)
from hive.register.store import RegisterStore
from hive.register.timeutil import (DUE_DEFAULT_TIME, REMIND_DEFAULT_TIME, WEEKDAYS, Clock,
                                    local_day_bounds, next_occurrence_steps, parse_when,
                                    resolve_timezone, shift_local, system_clock, to_utc,
                                    tz_label)

_NOT_NULLABLE = ("title", "body", "priority", "tags", "recurrence")


class BriefData(BaseModel):
    date_local: str
    weekday: str
    timezone: str
    overdue: list[RegisterItem]
    today: list[RegisterItem]
    upcoming: list[RegisterItem]
    goals: list[RegisterItem]

    def to_dict(self, tz: tzinfo) -> dict[str, Any]:
        data: dict[str, Any] = {"date_local": self.date_local, "weekday": self.weekday,
                                "timezone": self.timezone}
        for name in ("overdue", "today", "upcoming", "goals"):
            data[name] = [item_to_dict(i, tz) for i in getattr(self, name)]
        return data


def _build(data: dict[str, Any]) -> RegisterItem:
    try:
        return RegisterItem.model_validate(data)
    except ValidationError as exc:
        raise RegisterError(validation_message(exc)) from None


class RegisterService:
    def __init__(self, store: RegisterStore, *, tz: tzinfo, clock: Clock = system_clock,
                 default_snooze_minutes: int = 60) -> None:
        self._store = store
        self._clock = clock
        self.tz = tz
        self.default_snooze_minutes = default_snooze_minutes

    def now(self) -> datetime:
        return to_utc(self._clock())

    def parse_time(self, text: str, *, due: bool) -> datetime:
        return parse_when(text, now=self.now(), tz=self.tz,
                          default_time=DUE_DEFAULT_TIME if due else REMIND_DEFAULT_TIME)

    @staticmethod
    def _require_active(item: RegisterItem) -> None:
        if not item.is_active:
            raise RegisterStateError(
                f"Item {item.short_id} is {item.status.value}; "
                "only open or snoozed items can be changed")

    def _change(self, ref: str, apply: Any) -> tuple[RegisterItem, RegisterItem | None]:
        """Run `apply(item) -> (new, extra)` on the locked row after the active check."""
        def change(current: RegisterItem) -> tuple[RegisterItem, RegisterItem | None]:
            self._require_active(current)
            return apply(current)
        return self._store.apply(self._store.resolve_ref(ref), change)

    # --- basic operations -------------------------------------------------------------
    def add(self, draft: ItemDraft) -> RegisterItem:
        now, item_id = self.now(), new_id()
        series = item_id if draft.recurrence != Recurrence.NONE else None
        item = _build({**draft.model_dump(), "item_id": item_id, "status": ItemStatus.OPEN,
                       "created_at": now, "updated_at": now, "series_id": series})
        return self._store.insert(item)

    def get(self, ref: str) -> RegisterItem:
        return self._store.get(self._store.resolve_ref(ref))

    def list(self, flt: ItemFilter | None = None) -> list[RegisterItem]:
        flt = flt or ItemFilter()
        now = self.now()
        items = self._store.select(kinds=flt.kinds, statuses=flt.statuses or ACTIVE_STATUSES)
        if flt.tag is not None:
            items = [i for i in items if flt.tag.lower() in i.tags]
        if flt.text:
            needle = flt.text.lower()
            items = [i for i in items if needle in i.title.lower() or needle in i.body.lower()]
        if flt.overdue_only:
            items = [i for i in items if self.is_overdue(i, now)]
        return sorted(items, key=sort_key)[:flt.limit]

    def update(self, ref: str, patch: ItemPatch) -> RegisterItem:
        fields = patch.model_fields_set
        if not fields:
            raise RegisterError("Nothing to change")
        for name in _NOT_NULLABLE:
            if name in fields and getattr(patch, name) is None:
                raise RegisterError(f"{name} cannot be empty")
        changes = {name: getattr(patch, name) for name in fields}
        now = self.now()

        def apply(current: RegisterItem) -> tuple[RegisterItem, None]:
            data = {**current.model_dump(), **changes, "updated_at": now}
            if "remind_at" in changes and current.status == ItemStatus.SNOOZED:
                data["status"] = ItemStatus.OPEN
            if (changes.get("recurrence", Recurrence.NONE) != Recurrence.NONE
                    and current.series_id is None):
                data["series_id"] = current.item_id
            return _build(data), None

        return self._change(ref, apply)[0]

    def complete(self, ref: str) -> tuple[RegisterItem, RegisterItem | None]:
        now = self.now()

        def apply(current: RegisterItem) -> tuple[RegisterItem, RegisterItem | None]:
            closed = _build({**current.model_dump(), "status": ItemStatus.DONE,
                             "completed_at": now, "updated_at": now})
            if current.recurrence == Recurrence.NONE or current.kind == ItemKind.REMINDER:
                return closed, None
            days = RECURRENCE_DAYS[current.recurrence]
            anchor = current.due_at or current.remind_at
            assert anchor is not None  # guaranteed by the "repeating item" rule
            steps = next_occurrence_steps(anchor, days, self.tz, now) * days
            data = {**current.model_dump(), "item_id": new_id(), "status": ItemStatus.OPEN,
                    "last_reminded_at": None, "completed_at": None,
                    "created_at": now, "updated_at": now}
            for name in ("due_at", "remind_at"):
                if data[name] is not None:
                    data[name] = shift_local(data[name], steps, self.tz)
            return closed, _build(data)

        return self._change(ref, apply)

    def snooze(self, ref: str, until: datetime | None = None) -> RegisterItem:
        now = self.now()
        until = to_utc(until) if until else now + timedelta(minutes=self.default_snooze_minutes)
        if until <= now:
            raise RegisterError("Snooze time must be in the future")

        def apply(current: RegisterItem) -> tuple[RegisterItem, None]:
            if not KIND_RULES[current.kind].may_remind:
                raise RegisterError(f"A {current.kind.value} cannot be snoozed")
            return _build({**current.model_dump(), "remind_at": until,
                           "status": ItemStatus.SNOOZED, "updated_at": now}), None

        return self._change(ref, apply)[0]

    def cancel(self, ref: str) -> RegisterItem:
        now = self.now()
        return self._change(ref, lambda cur: (_build({
            **cur.model_dump(), "status": ItemStatus.CANCELLED,
            "completed_at": now, "updated_at": now}), None))[0]

    def delete(self, ref: str) -> RegisterItem:
        item = self.get(ref)
        self._store.delete(item.item_id)
        return item

    # --- time queries -----------------------------------------------------------------
    def is_overdue(self, item: RegisterItem, now: datetime) -> bool:
        if not item.is_active:
            return False
        if item.due_at is not None:
            return item.due_at < now
        return item.remind_at is not None and item.remind_at < local_day_bounds(now, self.tz)[0]

    def is_today(self, item: RegisterItem, now: datetime) -> bool:
        if not item.is_active or self.is_overdue(item, now):
            return False
        start, end = local_day_bounds(now, self.tz)
        return any(t is not None and start <= t < end for t in (item.due_at, item.remind_at))

    def _active(self) -> list[RegisterItem]:
        return self._store.select(statuses=ACTIVE_STATUSES)

    def overdue(self, now: datetime | None = None) -> list[RegisterItem]:
        now = to_utc(now) if now else self.now()
        return sorted((i for i in self._active() if self.is_overdue(i, now)), key=sort_key)

    def today(self, now: datetime | None = None) -> list[RegisterItem]:
        now = to_utc(now) if now else self.now()
        return sorted((i for i in self._active() if self.is_today(i, now)), key=sort_key)

    def upcoming(self, now: datetime | None = None, *, days: int = 7) -> list[RegisterItem]:
        if not 1 <= days <= 60:
            raise RegisterError("days must be between 1 and 60")
        now = to_utc(now) if now else self.now()
        _, end = local_day_bounds(now, self.tz)
        limit = end + timedelta(days=days)

        def inside(item: RegisterItem) -> bool:
            return any(t is not None and end <= t < limit for t in (item.due_at, item.remind_at))

        return sorted((i for i in self._active() if inside(i)
                       and not self.is_overdue(i, now) and not self.is_today(i, now)),
                      key=sort_key)

    def open_goals(self) -> list[RegisterItem]:
        goals = [i for i in self._active() if i.kind == ItemKind.GOAL]
        return sorted(goals, key=lambda i: (PRIORITY_RANK[i.priority], i.created_at))

    def due_reminders(self, now: datetime | None = None) -> list[RegisterItem]:
        now = to_utc(now) if now else self.now()
        due = [i for i in self._active() if i.remind_at is not None and i.remind_at <= now
               and (i.last_reminded_at is None or i.last_reminded_at < i.remind_at)]
        return sorted(due, key=lambda i: i.remind_at or now)

    # --- API for M12 ------------------------------------------------------------------
    def mark_reminded(self, ref: str, at: datetime | None = None) -> RegisterItem:
        now = self.now()
        at = to_utc(at) if at else now

        def apply(current: RegisterItem) -> tuple[RegisterItem, None]:
            data = {**current.model_dump(), "last_reminded_at": at, "updated_at": now}
            if current.status == ItemStatus.SNOOZED:
                data["status"] = ItemStatus.OPEN
            if (current.kind == ItemKind.REMINDER and current.recurrence != Recurrence.NONE
                    and current.remind_at is not None):
                days = RECURRENCE_DAYS[current.recurrence]
                steps = next_occurrence_steps(current.remind_at, days, self.tz, at) * days
                for name in ("remind_at", "due_at"):
                    if data[name] is not None:
                        data[name] = shift_local(data[name], steps, self.tz)
            return _build(data), None

        return self._change(ref, apply)[0]

    def daily_brief(self, now: datetime | None = None) -> BriefData:
        now = to_utc(now) if now else self.now()
        local = now.astimezone(self.tz)
        return BriefData(
            date_local=local.date().isoformat(), weekday=WEEKDAYS[local.weekday()],
            timezone=tz_label(self.tz, now), overdue=self.overdue(now), today=self.today(now),
            upcoming=self.upcoming(now, days=7)[:10], goals=self.open_goals()[:5])


def open_register(config: HiveConfig, paths: HivePaths, *, clock: Clock = system_clock,
                  tz: tzinfo | None = None) -> RegisterService:
    return RegisterService(RegisterStore(paths.database_file),
                           tz=tz or resolve_timezone(config.core.timezone), clock=clock,
                           default_snooze_minutes=config.register.default_snooze_minutes)
