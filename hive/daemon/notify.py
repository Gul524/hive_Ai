"""Notification channels (desktop, chat inbox, unsupported) and the dispatcher."""

from __future__ import annotations

import html
import logging
import re
import shutil
import unicodedata
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Callable, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field

from hive.config.schema import HiveConfig
from hive.core.errors import HiveError
from hive.daemon.inbox import InboxStore
from hive.daemon.schedule import QuietHours
from hive.daemon.state import DaemonStateStore
from hive.models.process import ProcessRunner
from hive.register.timeutil import resolve_timezone

logger = logging.getLogger("hive.daemon")

NotificationKind = Literal["reminder", "brief", "approvals", "opportunity", "system"]
DeliveryStatus = Literal["sent", "skipped", "unavailable", "failed"]
_KEY = r"^[a-z_]+:[A-Za-z0-9:._+-]{1,180}$"
MAX_DESKTOP_BODY = 400
NAG_INBOX_KEY = "approvals:pending"


class Notification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: NotificationKind
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(default="", max_length=4000)
    dedupe_key: str = Field(pattern=_KEY)
    urgency: Literal["low", "normal", "critical"] = "normal"
    replace_in_inbox: bool = False      # nag: keep one inbox row, refreshed
    inbox_fallback: bool = True         # write to the inbox if no channel delivered


class Notifier(ABC):
    channel: str

    @abstractmethod
    async def send(self, notification: Notification) -> DeliveryStatus: ...


def _clean_text(text: str, *, keep_newlines: bool) -> str:
    chars = []
    for c in text:
        if c == "\n" and keep_newlines:
            chars.append(c)
        elif unicodedata.category(c).startswith("C"):
            chars.append(" ")
        else:
            chars.append(c)
    return re.sub(r" {2,}", " ", "".join(chars)).strip()


def desktop_argv(command: str, notification: Notification) -> list[str]:
    n = notification
    title = _clean_text(n.title, keep_newlines=False)
    body = html.escape(_clean_text(n.body, keep_newlines=True), quote=False)
    if len(body) > MAX_DESKTOP_BODY:
        body = body[:MAX_DESKTOP_BODY - 1] + "…"
    return [command, "--app-name=Hive", f"--urgency={n.urgency}", "--", title, body]


class DesktopNotifier(Notifier):
    channel = "desktop"

    def __init__(self, runner: ProcessRunner, *, which: Callable[[str], str | None] = shutil.which,
                 command: str = "notify-send", timeout: float = 10.0) -> None:
        self._runner, self._which = runner, which
        self._command, self._timeout = command, timeout
        self._warned = False

    def _unavailable(self) -> DeliveryStatus:
        if not self._warned:
            self._warned = True
            logger.warning("daemon_channel_unavailable", extra={"details": {"channel": "desktop"}})
        return "unavailable"

    async def send(self, notification: Notification) -> DeliveryStatus:
        if self._which(self._command) is None:
            return self._unavailable()
        try:
            result = await self._runner.run(desktop_argv(self._command, notification),
                                            stdin_text="", timeout=self._timeout)
        except OSError:
            return self._unavailable()
        if result.timed_out or result.returncode != 0:
            logger.warning("daemon_notify_failed", extra={"details": {
                "channel": "desktop", "returncode": result.returncode}})
            return "failed"
        return "sent"


class InboxNotifier(Notifier):
    channel = "chat"

    def __init__(self, inbox: InboxStore) -> None:
        self._inbox = inbox

    async def send(self, notification: Notification) -> DeliveryStatus:
        n = notification
        key = NAG_INBOX_KEY if n.kind == "approvals" else n.dedupe_key
        self._inbox.add(n.kind, n.title, n.body, key, replace=n.replace_in_inbox)
        return "sent"


class UnsupportedNotifier(Notifier):
    def __init__(self, channel: str) -> None:
        self.channel = channel

    async def send(self, notification: Notification) -> DeliveryStatus:
        return "unavailable"


class DeliveryReport(BaseModel):
    statuses: dict[str, DeliveryStatus]
    fallback_used: bool


class NotificationDispatcher:
    def __init__(self, notifiers: Mapping[str, Notifier], inbox: InboxStore,
                 state: DaemonStateStore) -> None:
        self.notifiers = notifiers
        self.inbox = inbox
        self.state = state

    async def deliver(self, notification: Notification, *, now: datetime,
                      config: HiveConfig) -> DeliveryReport:
        n, state = notification, self.state
        tz = resolve_timezone(config.core.timezone)
        quiet = QuietHours.parse(config.awareness.quiet_hours)
        in_quiet = quiet is not None and quiet.contains(now, tz)
        statuses: dict[str, DeliveryStatus] = {}
        for channel in config.awareness.notify_channels:
            notifier = self.notifiers.get(channel) or UnsupportedNotifier(channel)
            if state.has_delivery(n.dedupe_key, channel):
                statuses[channel] = "sent"
                continue                                            # dedupe after a crash
            if in_quiet and channel != "chat":
                statuses[channel] = "skipped"
                continue
            try:
                status = await notifier.send(n)
            except HiveError as exc:                                # e.g. StateError from the inbox
                logger.warning("daemon_notify_failed", extra={"details": {
                    "channel": channel, "error": type(exc).__name__}})
                status = "failed"
            if status == "sent":
                state.record_delivery(n.dedupe_key, channel, now)
            statuses[channel] = status
        fallback = False
        if n.inbox_fallback and "sent" not in statuses.values():
            self.inbox.add(n.kind, n.title, n.body, n.dedupe_key, replace=n.replace_in_inbox)
            state.record_delivery(n.dedupe_key, "inbox_fallback", now)
            fallback = True
        logger.info("daemon_notify", extra={"details": {
            "kind": n.kind, "statuses": statuses, "fallback": fallback}})
        return DeliveryReport(statuses=statuses, fallback_used=fallback)
