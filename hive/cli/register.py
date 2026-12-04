"""`hive register`: add, list, show, done, snooze, cancel, edit, delete, today."""

from __future__ import annotations

import argparse
import json
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

from hive.awareness.activity import ActivitySource, DatabaseActivitySource
from hive.awareness.snapshot import build_situation_snapshot, render_snapshot
from hive.config.schema import HiveConfig
from hive.core.errors import RegisterError
from hive.paths import HivePaths
from hive.register.models import (ItemDraft, ItemFilter, ItemKind, ItemPatch, ItemStatus,
                                  Priority, Recurrence, RegisterItem, item_to_dict,
                                  validation_message)
from hive.register.service import RegisterService, open_register
from hive.register.timeutil import format_local, storage_text
from pydantic import ValidationError


def install_parsers(commands: argparse._SubParsersAction) -> None:
    register = commands.add_parser("register", help="Your to-dos, reminders, deadlines and goals")
    sub = register.add_subparsers(dest="register_command", required=True)
    priorities = [p.value for p in Priority]
    repeats = [r.value for r in Recurrence]

    add = sub.add_parser("add", help="Add an item")
    add.add_argument("kind", choices=[k.value for k in ItemKind])
    add.add_argument("title")
    add.add_argument("--body", default="")
    add.add_argument("--due", metavar="WHEN")
    add.add_argument("--remind", metavar="WHEN")
    add.add_argument("--priority", choices=priorities, default="normal")
    add.add_argument("--tag", action="append", default=[])
    add.add_argument("--repeat", choices=repeats, default="none")

    lst = sub.add_parser("list", help="List items")
    lst.add_argument("--kind", action="append", choices=[k.value for k in ItemKind])
    group = lst.add_mutually_exclusive_group()
    group.add_argument("--status", action="append", choices=[s.value for s in ItemStatus])
    group.add_argument("--all", action="store_true")
    lst.add_argument("--tag")
    lst.add_argument("--search")
    lst.add_argument("--overdue", action="store_true")
    lst.add_argument("--today", action="store_true")
    lst.add_argument("--limit", type=int, default=50)
    lst.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="Show one item")
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    sub.add_parser("done", help="Mark an item done").add_argument("id")
    snooze = sub.add_parser("snooze", help="Move the reminder of an item")
    snooze.add_argument("id")
    snooze.add_argument("when", nargs="?")
    sub.add_parser("cancel", help="Cancel an item").add_argument("id")

    edit = sub.add_parser("edit", help="Change an item")
    edit.add_argument("id")
    edit.add_argument("--title")
    edit.add_argument("--body")
    due = edit.add_mutually_exclusive_group()
    due.add_argument("--due", metavar="WHEN")
    due.add_argument("--clear-due", action="store_true")
    remind = edit.add_mutually_exclusive_group()
    remind.add_argument("--remind", metavar="WHEN")
    remind.add_argument("--clear-remind", action="store_true")
    edit.add_argument("--priority", choices=priorities)
    edit.add_argument("--tag", action="append")
    edit.add_argument("--clear-tags", action="store_true")
    edit.add_argument("--repeat", choices=repeats)

    delete = sub.add_parser("delete", help="Delete an item for good")
    delete.add_argument("id")
    delete.add_argument("--yes", action="store_true")
    today = sub.add_parser("today", help="Show the situation snapshot")
    today.add_argument("--max-chars", type=int)


def _say(console: Console, text: str) -> None:
    console.print(text, markup=False, highlight=False)


def _when(service: RegisterService, item: RegisterItem) -> str:
    value = item.due_at or item.remind_at
    return format_local(value, service.tz, now=service.now()) if value else ""


def _table(service: RegisterService, items: list[RegisterItem]) -> Table:
    table = Table()
    for name in ("ID", "Kind", "Title", "Due", "Remind", "Status", "Pri", "Tags"):
        table.add_column(name)
    now = service.now()

    def local(value: Any) -> str:
        return format_local(value, service.tz, now=now) if value else ""

    for i in items:
        cells = (i.short_id, i.kind.value, i.title, local(i.due_at), local(i.remind_at),
                 i.status.value, i.priority.value, ", ".join(i.tags))
        table.add_row(*(Text(c) for c in cells))
    return table


def _list(args: argparse.Namespace, service: RegisterService, console: Console) -> None:
    if args.today:
        items = service.overdue() + service.today()
    else:
        statuses = list(ItemStatus) if args.all else args.status
        try:
            flt = ItemFilter(kinds=args.kind, statuses=statuses, tag=args.tag, text=args.search,
                             overdue_only=args.overdue, limit=args.limit)
        except ValidationError as exc:
            raise RegisterError(validation_message(exc)) from None
        items = service.list(flt)
    if args.json:
        console.print(json.dumps([item_to_dict(i, service.tz) for i in items], indent=2,
                                 ensure_ascii=False), markup=False, highlight=False,
                      soft_wrap=True)
    elif not items:
        console.print("No register items.")
    else:
        console.print(_table(service, items))


def _show(args: argparse.Namespace, service: RegisterService, console: Console) -> None:
    item = service.get(args.id)
    if args.json:
        console.print(json.dumps(item_to_dict(item, service.tz), indent=2, ensure_ascii=False),
                      markup=False, highlight=False, soft_wrap=True)
        return

    def both(value: Any) -> str:
        if value is None:
            return "-"
        return f"{value.astimezone(service.tz).strftime('%Y-%m-%d %H:%M')} ({storage_text(value)})"

    rows = [("id", item.item_id), ("kind", item.kind.value), ("title", item.title),
            ("status", item.status.value), ("priority", item.priority.value),
            ("due", both(item.due_at)), ("remind", both(item.remind_at)),
            ("repeat", item.recurrence.value), ("tags", ", ".join(item.tags) or "-"),
            ("source", item.source), ("created", both(item.created_at)),
            ("updated", both(item.updated_at)), ("completed", both(item.completed_at)),
            ("last reminded", both(item.last_reminded_at))]
    for key, value in rows:
        _say(console, f"{key}: {value}")
    if item.body:
        _say(console, "")
        _say(console, item.body)


def _add(args: argparse.Namespace, service: RegisterService, console: Console) -> None:
    due = service.parse_time(args.due, due=True) if args.due else None
    remind = service.parse_time(args.remind, due=False) if args.remind else None
    try:
        draft = ItemDraft(kind=args.kind, title=args.title, body=args.body, due_at=due,
                          remind_at=remind, priority=args.priority, tags=args.tag,
                          recurrence=args.repeat, source="user")
    except ValidationError as exc:
        raise RegisterError(validation_message(exc)) from None
    item = service.add(draft)
    _say(console, f"Added {item.kind.value} {item.short_id}: {item.title}")
    now = service.now()
    if any(t is not None and t < now for t in (item.due_at, item.remind_at)):
        _say(console, "Note: that time is already past.")


def _edit(args: argparse.Namespace, service: RegisterService) -> RegisterItem:
    fields: dict[str, Any] = {}
    for name in ("title", "body", "priority"):
        if getattr(args, name) is not None:
            fields[name] = getattr(args, name)
    if args.due is not None:
        fields["due_at"] = service.parse_time(args.due, due=True)
    if args.clear_due:
        fields["due_at"] = None
    if args.remind is not None:
        fields["remind_at"] = service.parse_time(args.remind, due=False)
    if args.clear_remind:
        fields["remind_at"] = None
    if args.tag is not None:
        fields["tags"] = args.tag
    elif args.clear_tags:
        fields["tags"] = []
    if args.repeat is not None:
        fields["recurrence"] = args.repeat
    try:
        patch = ItemPatch(**fields)
    except ValidationError as exc:
        raise RegisterError(validation_message(exc)) from None
    return service.update(args.id, patch)


def handle(args: argparse.Namespace, config: HiveConfig, paths: HivePaths, console: Console, *,
           service: RegisterService | None = None,
           activity: ActivitySource | None = None) -> int:
    service = service or open_register(config, paths)
    command = args.register_command
    if command == "add":
        _add(args, service, console)
    elif command == "list":
        _list(args, service, console)
    elif command == "show":
        _show(args, service, console)
    elif command == "done":
        closed, following = service.complete(args.id)
        _say(console, f"Done {closed.short_id}: {closed.title}")
        if following is not None:
            _say(console, f"Next: {following.short_id} {_when(service, following)}")
    elif command == "snooze":
        until = service.parse_time(args.when, due=False) if args.when else None
        item = service.snooze(args.id, until)
        assert item.remind_at is not None
        _say(console, f"Snoozed {item.short_id} until "
                      f"{format_local(item.remind_at, service.tz, now=service.now())}")
    elif command == "cancel":
        item = service.cancel(args.id)
        _say(console, f"Cancelled {item.short_id}: {item.title}")
    elif command == "edit":
        item = _edit(args, service)
        _say(console, f"Updated {item.short_id}: {item.title}")
    elif command == "delete":
        if not args.yes:
            raise RegisterError("Refusing to delete without --yes")
        item = service.delete(args.id)
        _say(console, f"Deleted {item.short_id}: {item.title}")
    elif command == "today":
        source = activity or DatabaseActivitySource(paths.database_file)
        limit = args.max_chars or config.awareness.snapshot_max_chars
        try:
            text = render_snapshot(build_situation_snapshot(service, activity=source),
                                   max_chars=limit)
        except ValueError as exc:
            raise RegisterError(str(exc)) from None
        _say(console, text)
    return 0
