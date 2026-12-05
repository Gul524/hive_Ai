"""Tests for notification channels and the dispatcher (fakes only; no notify-send)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence

import pytest

from hive.config.schema import HiveConfig
from hive.core.errors import StateError
from hive.daemon.inbox import InboxStore
from hive.daemon.notify import (DeliveryStatus, DesktopNotifier, InboxNotifier, Notification,
                                NotificationDispatcher, Notifier, desktop_argv)
from hive.daemon.state import DaemonStateStore
from hive.models.process import ProcessResult, ProcessRunner

UTC = timezone.utc
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)          # Sat 14:30 in Karachi


class FakeRunner(ProcessRunner):
    def __init__(self, *results: ProcessResult | BaseException) -> None:
        self.queue = list(results)
        self.calls: list[dict[str, object]] = []

    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult:
        self.calls.append({"argv": list(argv), "stdin_text": stdin_text, "timeout": timeout})
        item = self.queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeNotifier(Notifier):
    def __init__(self, channel: str, *script: DeliveryStatus) -> None:
        self.channel = channel
        self.script = list(script)
        self.sent: list[Notification] = []

    async def send(self, n: Notification) -> DeliveryStatus:
        self.sent.append(n)
        return self.script.pop(0) if self.script else "sent"


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def captured() -> Iterator[Capture]:
    logger = logging.getLogger("hive.daemon")
    handler, old = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old)


def cfg(**awareness: object) -> HiveConfig:
    return HiveConfig(core={"timezone": "Asia/Karachi"}, awareness=awareness)


def note(key: str = "reminder:abc:1", **kwargs: object) -> Notification:
    return Notification(kind=kwargs.pop("kind", "reminder"), title="Hi", body="Body",  # type: ignore[arg-type]
                        dedupe_key=key, **kwargs)  # type: ignore[arg-type]


def make(tmp_path: Path, notifiers: dict[str, Notifier] | None = None
         ) -> tuple[NotificationDispatcher, InboxStore, DaemonStateStore]:
    db = tmp_path / "hive.db"
    inbox, state = InboxStore(db, clock=lambda: T0), DaemonStateStore(db)
    return NotificationDispatcher(notifiers or {}, inbox, state), inbox, state


def deliver(d: NotificationDispatcher, n: Notification, config: HiveConfig):  # type: ignore[no-untyped-def]
    return asyncio.run(d.deliver(n, now=T0, config=config))


def test_desktop_argv_exact_and_escaped() -> None:
    n = Notification(kind="system", title="-x <b>", body="a & <i>\x07b\nc", dedupe_key="system:x")
    assert desktop_argv("notify-send", n) == [
        "notify-send", "--app-name=Hive", "--urgency=normal", "--", "-x <b>",
        "a &amp; &lt;i&gt; b\nc"]
    long = Notification(kind="system", title="t", body="x" * 1000, dedupe_key="system:x")
    body = desktop_argv("notify-send", long)[-1]
    assert len(body) == 400 and body.endswith("…")


def test_desktop_notifier_sends_through_runner() -> None:
    runner = FakeRunner(ProcessResult(0, "", ""))
    notifier = DesktopNotifier(runner, which=lambda c: "/usr/bin/notify-send")
    assert asyncio.run(notifier.send(note())) == "sent"
    call = runner.calls[0]
    assert call["argv"] == desktop_argv("notify-send", note())
    assert call["stdin_text"] == "" and call["timeout"] == 10.0


def test_desktop_notifier_missing_binary_is_unavailable(captured: Capture) -> None:
    runner = FakeRunner()
    notifier = DesktopNotifier(runner, which=lambda c: None)
    assert asyncio.run(notifier.send(note())) == "unavailable"
    assert asyncio.run(notifier.send(note())) == "unavailable"
    assert runner.calls == []
    assert captured.messages.count("daemon_channel_unavailable") == 1
    failing = DesktopNotifier(FakeRunner(FileNotFoundError("x")), which=lambda c: "/x")
    assert asyncio.run(failing.send(note())) == "unavailable"


def test_desktop_notifier_failure_and_timeout() -> None:
    runner = FakeRunner(ProcessResult(1, "", "boom"), ProcessResult(0, "", "", timed_out=True))
    notifier = DesktopNotifier(runner, which=lambda c: "/x")
    assert asyncio.run(notifier.send(note())) == "failed"
    assert asyncio.run(notifier.send(note())) == "failed"


def test_dispatcher_dedupes_per_channel(tmp_path: Path) -> None:
    desktop = FakeNotifier("desktop")
    d, inbox, state = make(tmp_path)
    d.notifiers = {"desktop": desktop, "chat": InboxNotifier(inbox)}
    config = cfg()
    first = deliver(d, note(), config)
    second = deliver(d, note(), config)
    assert len(desktop.sent) == 1 and len(inbox.list()) == 1
    assert first.statuses == {"desktop": "sent", "chat": "sent"}
    assert second.statuses == {"desktop": "sent", "chat": "sent"}


def test_dispatcher_quiet_hours_skip_desktop_keep_inbox(tmp_path: Path) -> None:
    desktop = FakeNotifier("desktop")
    d, inbox, _ = make(tmp_path)
    d.notifiers = {"desktop": desktop, "chat": InboxNotifier(inbox)}
    report = deliver(d, note(), cfg(quiet_hours="14:00-15:00"))
    assert report.statuses == {"desktop": "skipped", "chat": "sent"}
    assert desktop.sent == [] and len(inbox.list()) == 1


def test_dispatcher_inbox_fallback_when_nothing_sent(tmp_path: Path) -> None:
    d, inbox, _ = make(tmp_path, {"desktop": FakeNotifier("desktop", "failed")})
    report = deliver(d, note("reminder:a:1"), cfg(notify_channels=["desktop"]))
    assert report.fallback_used is True and len(inbox.list()) == 1
    report = deliver(d, note("reminder:b:1"), cfg(notify_channels=["voice"]))
    assert report.statuses == {"voice": "unavailable"} and report.fallback_used is True
    report = deliver(d, note("reminder:c:1"), cfg(notify_channels=[]))
    assert report.fallback_used is True and len(inbox.list()) == 3


def test_dispatcher_no_fallback_for_nag_and_single_inbox_row(tmp_path: Path) -> None:
    d, inbox, _ = make(tmp_path, {"desktop": FakeNotifier("desktop", "failed")})
    nag = Notification(kind="approvals", title="Hive: 1 approval waiting", body="b",
                       dedupe_key="approvals:t1", replace_in_inbox=True, inbox_fallback=False)
    report = deliver(d, nag, cfg(notify_channels=["desktop"]))
    assert report.fallback_used is False and inbox.list() == []
    d.notifiers = {"chat": InboxNotifier(inbox)}
    deliver(d, nag, cfg())
    inbox.mark_read([inbox.list()[0].message_id])
    second = nag.model_copy(update={"title": "Hive: 2 approvals waiting",
                                    "dedupe_key": "approvals:t2"})
    deliver(d, second, cfg())
    rows = inbox.list()
    assert len(rows) == 1 and rows[0].dedupe_key == "approvals:pending"
    assert rows[0].read_at is None and rows[0].title == "Hive: 2 approvals waiting"


def test_dispatcher_inbox_error_propagates(tmp_path: Path) -> None:
    class BrokenInbox(InboxStore):
        def add(self, *args: object, **kwargs: object) -> bool:  # type: ignore[override]
            raise StateError("db down")

    db = tmp_path / "hive.db"
    inbox = BrokenInbox(db, clock=lambda: T0)
    d = NotificationDispatcher({"chat": InboxNotifier(inbox)}, inbox, DaemonStateStore(db))
    with pytest.raises(StateError):
        deliver(d, note(), cfg())
