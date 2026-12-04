"""Register data models: enums, RegisterItem, drafts, patches, filters and helpers."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (BaseModel, ConfigDict, Field, ValidationError, field_validator,
                      model_validator)

from hive.config.schema import StrictModel
from hive.observability.logger import redact
from hive.register.timeutil import storage_text, to_utc


class ItemKind(StrEnum):
    TODO = "todo"
    REMINDER = "reminder"
    DEADLINE = "deadline"
    PLAN = "plan"
    GOAL = "goal"
    NOTE = "note"


class ItemStatus(StrEnum):
    OPEN = "open"
    DONE = "done"
    CANCELLED = "cancelled"
    SNOOZED = "snoozed"


class Priority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


class Recurrence(StrEnum):
    NONE = "none"
    DAILY = "daily"
    WEEKLY = "weekly"


ACTIVE_STATUSES: frozenset[ItemStatus] = frozenset({ItemStatus.OPEN, ItemStatus.SNOOZED})
PRIORITY_RANK: dict[Priority, int] = {Priority.HIGH: 1, Priority.NORMAL: 2, Priority.LOW: 3}
RECURRENCE_DAYS: dict[Recurrence, int] = {Recurrence.DAILY: 1, Recurrence.WEEKLY: 7}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

Source = Annotated[str, Field(pattern=r"^(user|manager|system|agent:[a-z0-9][a-z0-9_-]{0,39})$")]
Tag = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]


@dataclass(frozen=True)
class KindRule:
    needs_due: bool
    needs_remind: bool
    may_due: bool
    may_remind: bool
    may_repeat: bool


KIND_RULES: dict[ItemKind, KindRule] = {
    ItemKind.TODO: KindRule(False, False, True, True, True),
    ItemKind.REMINDER: KindRule(False, True, True, True, True),
    ItemKind.DEADLINE: KindRule(True, False, True, True, True),
    ItemKind.PLAN: KindRule(False, False, True, True, False),
    ItemKind.GOAL: KindRule(False, False, True, False, False),
    ItemKind.NOTE: KindRule(False, False, False, False, False),
}


def _has_control(text: str, allowed: str = "") -> bool:
    return any(unicodedata.category(c).startswith("C") and c not in allowed for c in text)


class RegisterItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    kind: ItemKind
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=4000)
    status: ItemStatus = ItemStatus.OPEN
    priority: Priority = Priority.NORMAL
    tags: list[Tag] = Field(default_factory=list, max_length=10)
    source: Source = "user"
    recurrence: Recurrence = Recurrence.NONE
    series_id: str | None = None  # item_id of the first item of a repeating series
    due_at: datetime | None = None
    remind_at: datetime | None = None
    last_reminded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None  # time the item was closed (done OR cancelled)

    @property
    def short_id(self) -> str:
        return self.item_id[:8]

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def effective_at(self) -> datetime | None:
        times = [t for t in (self.due_at, self.remind_at) if t is not None]
        return min(times) if times else None

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            if _has_control(value):
                raise ValueError("title must be one line of text")
        return value

    @field_validator("body", mode="before")
    @classmethod
    def _clean_body(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            if _has_control(value, "\n\t"):
                raise ValueError("body contains control characters")
        return value

    @field_validator("tags", mode="before")
    @classmethod
    def _clean_tags(cls, value: Any) -> Any:
        if isinstance(value, list):
            return list(dict.fromkeys(str(t).strip().lower() for t in value))
        return value

    @field_validator("due_at", "remind_at", "last_reminded_at", "created_at", "updated_at",
                     "completed_at")
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)

    @model_validator(mode="after")
    def _check_rules(self) -> "RegisterItem":
        if redact(self.title) != self.title or redact(self.body) != self.body:
            raise ValueError(
                "text looks like a secret; store secrets with 'hive settings secret set'")
        rule, kind = KIND_RULES[self.kind], self.kind.value
        if rule.needs_due and self.due_at is None:
            raise ValueError(f"{kind} needs a due time (--due)")
        if rule.needs_remind and self.remind_at is None:
            raise ValueError(f"{kind} needs a reminder time (--remind)")
        if self.due_at is not None and not rule.may_due:
            raise ValueError(f"{kind} cannot have a due time")
        if self.remind_at is not None and not rule.may_remind:
            raise ValueError(f"{kind} cannot have a reminder time")
        if self.recurrence != Recurrence.NONE:
            if not rule.may_repeat:
                raise ValueError(f"{kind} cannot repeat")
            if self.due_at is None and self.remind_at is None:
                raise ValueError("a repeating item needs a due or reminder time")
        closed = self.status in (ItemStatus.DONE, ItemStatus.CANCELLED)
        if closed != (self.completed_at is not None):
            raise ValueError("completed_at does not match status")
        return self


class ItemDraft(StrictModel):
    """Input for RegisterService.add()."""

    kind: ItemKind
    title: str
    body: str = ""
    due_at: datetime | None = None
    remind_at: datetime | None = None
    priority: Priority = Priority.NORMAL
    tags: list[str] = Field(default_factory=list)
    source: str = "user"
    recurrence: Recurrence = Recurrence.NONE


class ItemPatch(StrictModel):
    """Input for RegisterService.update(); a field that is not set means keep."""

    title: str | None = None
    body: str | None = None
    due_at: datetime | None = None
    remind_at: datetime | None = None
    priority: Priority | None = None
    tags: list[str] | None = None
    recurrence: Recurrence | None = None


class ItemFilter(StrictModel):
    kinds: list[ItemKind] | None = None
    statuses: list[ItemStatus] | None = None  # None = ACTIVE_STATUSES
    tag: str | None = None
    text: str | None = Field(default=None, max_length=200)
    overdue_only: bool = False
    limit: int = Field(default=50, ge=1, le=500)


def validation_message(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors()[:3]:
        msg = str(error["msg"])
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        parts.append(f"{'.'.join(map(str, error['loc'])) or 'item'}: {msg}")
    return "Invalid register item: " + "; ".join(parts)


def sort_key(item: RegisterItem) -> tuple:
    return (item.effective_at is None, item.effective_at or EPOCH,
            PRIORITY_RANK[item.priority], item.created_at, item.item_id)


def item_to_dict(item: RegisterItem, tz: tzinfo) -> dict[str, Any]:
    def local(value: datetime | None) -> str | None:
        return None if value is None else value.astimezone(tz).isoformat()

    return {
        "id": item.item_id, "short_id": item.short_id, "kind": item.kind.value,
        "title": item.title, "body": item.body, "status": item.status.value,
        "priority": item.priority.value, "tags": list(item.tags), "source": item.source,
        "recurrence": item.recurrence.value, "series_id": item.series_id,
        "due_at": storage_text(item.due_at), "due_local": local(item.due_at),
        "remind_at": storage_text(item.remind_at), "remind_local": local(item.remind_at),
        "last_reminded_at": storage_text(item.last_reminded_at),
        "created_at": storage_text(item.created_at), "updated_at": storage_text(item.updated_at),
        "completed_at": storage_text(item.completed_at),
    }
