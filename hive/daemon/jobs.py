"""The daemon's jobs: cleanup, reminders, daily brief, approval nag, opportunities."""

from __future__ import annotations

import logging
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Callable, ClassVar

from hive.agents.jobs import SubagentJobStore
from hive.agents.scheduler import LockStore
from hive.awareness.activity import ActivitySource
from hive.awareness.snapshot import _clean
from hive.config.schema import HiveConfig
from hive.core.errors import HiveError, RegisterNotFound, RegisterStateError
from hive.daemon.brief import BriefPhraser, render_brief
from hive.daemon.inbox import InboxStore
from hive.daemon.notify import Notification, NotificationDispatcher
from hive.daemon.schedule import LATE_AFTER, QuietHours, brief_due
from hive.daemon.state import (BRIEF_DATE_KEY, BRIEF_DRAFT_KEY, NAG_KEY, OPPORTUNITY_DATE_KEY,
                               DaemonStateStore)
from hive.paths import HivePaths
from hive.register.models import Priority, RegisterItem
from hive.register.service import RegisterService
from hive.register.timeutil import format_local, resolve_timezone, storage_text

logger = logging.getLogger("hive.daemon")

MAX_REMINDER_BODY = 300


@dataclass
class DaemonContext:
    paths: HivePaths
    state: DaemonStateStore
    inbox: InboxStore
    dispatcher: NotificationDispatcher
    register: Callable[[HiveConfig], RegisterService]
    activity: ActivitySource
    phraser: BriefPhraser


class DaemonJob(ABC):
    name: ClassVar[str]

    def __init__(self, ctx: DaemonContext) -> None:
        self.ctx = ctx

    @abstractmethod
    def interval_seconds(self, config: HiveConfig) -> float: ...

    @abstractmethod
    async def run(self, now: datetime, config: HiveConfig) -> str:
        """Do the work; return a short summary without user text."""


class CleanupJob(DaemonJob):
    name = "cleanup"

    def interval_seconds(self, config: HiveConfig) -> float:
        return config.daemon.cleanup_minutes * 60

    async def run(self, now: datetime, config: HiveConfig) -> str:
        db, sub = self.ctx.paths.database_file, config.subagents
        reaped = SubagentJobStore(db).reap_stale(
            now, sub.timeout_seconds + sub.queue_wait_seconds + 120)
        locks = LockStore(db).prune_expired()
        deliveries = self.ctx.state.prune_deliveries(now - timedelta(days=30))
        messages = self.ctx.inbox.prune(now)
        return f"reaped {reaped}, locks {locks}, deliveries {deliveries}, inbox {messages}"


def _body_text(text: str) -> str:
    out = "".join(" " if c != "\n" and unicodedata.category(c).startswith("C") else c
                  for c in text)
    return out if len(out) <= MAX_REMINDER_BODY else out[:MAX_REMINDER_BODY - 1] + "…"


def reminder_notification(item: RegisterItem, *, tz: tzinfo, now: datetime) -> Notification:
    first = f"[{item.short_id}] {item.kind.value}"
    if item.due_at is not None:
        first += f", due {format_local(item.due_at, tz, now=now)}"
    lines = [first]
    if item.remind_at is not None and now - item.remind_at > LATE_AFTER:
        lines.append(f"Late: it was set for {format_local(item.remind_at, tz, now=now)}")
    if item.body:
        lines.append(_body_text(item.body))
    lines.append(f"Done: hive register done {item.short_id} | "
                 f"Snooze: hive register snooze {item.short_id}")
    return Notification(
        kind="reminder", title=f"Hive reminder: {_clean(item.title)}", body="\n".join(lines),
        dedupe_key=f"reminder:{item.item_id}:{storage_text(item.remind_at)}",
        urgency="critical" if item.priority == Priority.HIGH else "normal")


class ReminderJob(DaemonJob):
    name = "reminders"

    def interval_seconds(self, config: HiveConfig) -> float:
        return config.daemon.tick_seconds

    async def run(self, now: datetime, config: HiveConfig) -> str:
        ctx = self.ctx
        register = ctx.register(config)
        tz = register.tz
        items = register.due_reminders(now)[:config.daemon.max_reminders_per_tick]
        sent = 0
        for item in items:
            await ctx.dispatcher.deliver(reminder_notification(item, tz=tz, now=now),
                                         now=now, config=config)
            try:
                register.mark_reminded(item.item_id, at=now)
            except (RegisterNotFound, RegisterStateError):
                logger.info("daemon_reminder_gone", extra={"details": {"item": item.short_id}})
                continue
            sent += 1
        return f"{sent} reminder(s)"


class DailyBriefJob(DaemonJob):
    name = "daily_brief"

    def interval_seconds(self, config: HiveConfig) -> float:
        return config.daemon.tick_seconds

    async def run(self, now: datetime, config: HiveConfig) -> str:
        ctx, aw = self.ctx, config.awareness
        if not aw.daily_brief_enabled:
            return "disabled"
        register = ctx.register(config)
        tz = register.tz
        date = brief_due(now, tz, aw.daily_brief_time, ctx.state.get(BRIEF_DATE_KEY))
        if date is None:
            return "not due"
        draft = ctx.state.get(BRIEF_DRAFT_KEY)
        if not isinstance(draft, dict) or draft.get("date") != date:   # model called once per day
            try:
                activity = ctx.activity.counts(now)
            except HiveError:
                activity = None
            title, text = render_brief(register.daily_brief(now), activity, tz=tz, now=now)
            body, source = await ctx.phraser.phrase(text, config)
            draft = {"date": date, "title": title, "body": body, "source": source}
            ctx.state.set(BRIEF_DRAFT_KEY, draft, now=now)
        await ctx.dispatcher.deliver(
            Notification(kind="brief", title=draft["title"], body=draft["body"],
                         dedupe_key=f"brief:{date}", urgency="low"), now=now, config=config)
        ctx.state.set(BRIEF_DATE_KEY, date, now=now)
        logger.info("daemon_brief_sent", extra={"details": {"date": date,
                                                            "source": draft["source"]}})
        return f"brief {date} ({draft['source']})"


class ApprovalNagJob(DaemonJob):
    name = "approval_nag"

    def interval_seconds(self, config: HiveConfig) -> float:
        return 60

    async def run(self, now: datetime, config: HiveConfig) -> str:
        ctx = self.ctx
        minutes = config.awareness.approval_nag_minutes
        if minutes == 0:
            return "disabled"
        tz = resolve_timezone(config.core.timezone)
        quiet = QuietHours.parse(config.awareness.quiet_hours)
        if quiet is not None and quiet.contains(now, tz):
            return "quiet"                                      # nag_last_at unchanged
        n = ctx.activity.counts(now).pending_approvals
        if n == 0:
            return "none pending"
        last = ctx.state.get(NAG_KEY)
        if last is not None and now - datetime.fromisoformat(last) < timedelta(minutes=minutes):
            return "rate limited"
        s = "" if n == 1 else "s"
        await ctx.dispatcher.deliver(Notification(
            kind="approvals", title=f"Hive: {n} approval{s} waiting",
            body="Review: hive approval pending (Hive never approves on its own)",
            dedupe_key=f"approvals:{storage_text(now)}", replace_in_inbox=True,
            inbox_fallback=False), now=now, config=config)
        ctx.state.set(NAG_KEY, storage_text(now), now=now)
        return f"nagged {n}"


class OpportunityFinder(ABC):
    """Hook for M13 (awareness L3)."""

    @abstractmethod
    async def find(self, now: datetime, goals: list[RegisterItem]) -> list[Notification]: ...


class NullOpportunityFinder(OpportunityFinder):
    async def find(self, now: datetime, goals: list[RegisterItem]) -> list[Notification]:
        return []


class OpportunityJob(DaemonJob):
    name = "opportunities"

    def __init__(self, ctx: DaemonContext, finder: OpportunityFinder) -> None:
        super().__init__(ctx)
        self.finder = finder

    def interval_seconds(self, config: HiveConfig) -> float:
        return 3600

    async def run(self, now: datetime, config: HiveConfig) -> str:
        ctx = self.ctx
        register = ctx.register(config)
        date = now.astimezone(register.tz).date().isoformat()
        if ctx.state.get(OPPORTUNITY_DATE_KEY) == date:
            return "done today"
        found = await self.finder.find(now, register.open_goals())
        for notification in found:
            await ctx.dispatcher.deliver(notification, now=now, config=config)
        ctx.state.set(OPPORTUNITY_DATE_KEY, date, now=now)
        return f"{len(found)} suggestion(s)"


def default_jobs(ctx: DaemonContext, *,
                 opportunity_finder: OpportunityFinder | None = None) -> list[DaemonJob]:
    jobs: list[DaemonJob] = [CleanupJob(ctx), ReminderJob(ctx), DailyBriefJob(ctx),
                             ApprovalNagJob(ctx)]
    if opportunity_finder is not None:
        jobs.append(OpportunityJob(ctx, opportunity_finder))
    return jobs
