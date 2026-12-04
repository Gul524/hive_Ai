"""Manager-facing register functions: JSON in, JSON-serializable dicts out, never raise."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from hive.core.errors import RegisterError, StateError
from hive.register.models import (ItemDraft, ItemFilter, ItemPatch, item_to_dict,
                                  validation_message)
from hive.register.service import RegisterService

ToolResult = dict[str, Any]
TOOL_SOURCES = re.compile(r"^(manager|system|agent:[a-z0-9][a-z0-9_-]{0,39})$")
_CLEARABLE = {"due": ("due_at", None), "remind": ("remind_at", None),
              "body": ("body", ""), "tags": ("tags", [])}


def _fail(code: str, message: str) -> ToolResult:
    return {"ok": False, "error": {"code": code, "message": message}}


def _run(action: Callable[[], ToolResult]) -> ToolResult:
    try:
        return action()
    except ValidationError as exc:
        return _fail("invalid", validation_message(exc))
    except RegisterError as exc:
        return _fail(exc.code, str(exc))
    except StateError as exc:
        return _fail("storage", str(exc))


def register_add(service: RegisterService, *, kind: str, title: str, body: str = "",
                 due: str | None = None, remind: str | None = None, priority: str = "normal",
                 tags: list[str] | None = None, recurrence: str = "none",
                 source: str = "manager") -> ToolResult:
    def action() -> ToolResult:
        if not TOOL_SOURCES.match(source):
            return _fail("invalid",
                         "source must be 'manager', 'system' or 'agent:<name>'")
        draft = ItemDraft(
            kind=kind, title=title, body=body, priority=priority, tags=tags or [],
            recurrence=recurrence, source=source,
            due_at=service.parse_time(due, due=True) if due else None,
            remind_at=service.parse_time(remind, due=False) if remind else None)
        return {"ok": True, "item": item_to_dict(service.add(draft), service.tz)}
    return _run(action)


def register_list(service: RegisterService, *, kinds: list[str] | None = None,
                  statuses: list[str] | None = None, tag: str | None = None,
                  text: str | None = None, overdue_only: bool = False,
                  limit: int = 20) -> ToolResult:
    def action() -> ToolResult:
        if not 1 <= limit <= 100:
            return _fail("invalid", "limit must be between 1 and 100")
        flt = ItemFilter(kinds=kinds, statuses=statuses, tag=tag, text=text,
                         overdue_only=overdue_only, limit=limit)
        items = [item_to_dict(i, service.tz) for i in service.list(flt)]
        return {"ok": True, "items": items, "count": len(items)}
    return _run(action)


def register_get(service: RegisterService, *, item_id: str) -> ToolResult:
    return _run(lambda: {"ok": True, "item": item_to_dict(service.get(item_id), service.tz)})


def register_update(service: RegisterService, *, item_id: str, title: str | None = None,
                    body: str | None = None, due: str | None = None, remind: str | None = None,
                    priority: str | None = None, tags: list[str] | None = None,
                    recurrence: str | None = None, clear: list[str] | None = None) -> ToolResult:
    def action() -> ToolResult:
        given = {"title": title, "body": body, "due": due, "remind": remind,
                 "priority": priority, "tags": tags, "recurrence": recurrence}
        for name in clear or []:
            if name not in _CLEARABLE:
                return _fail("invalid", f"cannot clear '{name}'; allowed: due, remind, body, tags")
            if given.get(name) is not None:
                return _fail("invalid", f"cannot set and clear {name}")
        fields: dict[str, Any] = {}
        for name, value in given.items():
            if value is None:
                continue
            if name == "due":
                fields["due_at"] = service.parse_time(value, due=True)
            elif name == "remind":
                fields["remind_at"] = service.parse_time(value, due=False)
            else:
                fields[name] = value
        for name in clear or []:
            field, empty = _CLEARABLE[name]
            fields[field] = empty
        item = service.update(item_id, ItemPatch(**fields))
        return {"ok": True, "item": item_to_dict(item, service.tz)}
    return _run(action)


def register_complete(service: RegisterService, *, item_id: str) -> ToolResult:
    def action() -> ToolResult:
        closed, following = service.complete(item_id)
        return {"ok": True, "item": item_to_dict(closed, service.tz),
                "next_item": item_to_dict(following, service.tz) if following else None}
    return _run(action)


def register_snooze(service: RegisterService, *, item_id: str,
                    until: str | None = None) -> ToolResult:
    def action() -> ToolResult:
        when = service.parse_time(until, due=False) if until else None
        return {"ok": True, "item": item_to_dict(service.snooze(item_id, when), service.tz)}
    return _run(action)


def register_cancel(service: RegisterService, *, item_id: str) -> ToolResult:
    return _run(lambda: {"ok": True, "item": item_to_dict(service.cancel(item_id), service.tz)})


def register_due(service: RegisterService) -> ToolResult:
    def action() -> ToolResult:
        now = service.now()
        render = lambda items: [item_to_dict(i, service.tz) for i in items]  # noqa: E731
        return {"ok": True, "now_local": now.astimezone(service.tz).isoformat(),
                "overdue": render(service.overdue(now)), "today": render(service.today(now)),
                "due_reminders": render(service.due_reminders(now))}
    return _run(action)
