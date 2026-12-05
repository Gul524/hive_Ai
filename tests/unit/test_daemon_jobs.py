"""Tests for the daemon jobs, the brief renderer and the brief phraser (fakes only)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import pytest

from hive.agents.jobs import SubagentJobStore
from hive.agents.subagent import SubagentJob
from hive.awareness.activity import ActivityCounts, ActivitySource
from hive.config.schema import HiveConfig
from hive.core.errors import (RegisterStateError, SecretStoreError, StateError,
                              ProviderUnavailable)
from hive.daemon.brief import BRIEF_SYSTEM_PROMPT, BriefPhraser, model_available, render_brief
from hive.daemon.inbox import InboxStore
from hive.daemon.jobs import (ApprovalNagJob, CleanupJob, DaemonContext, DailyBriefJob,
                              NullOpportunityFinder, OpportunityFinder, OpportunityJob,
                              ReminderJob, default_jobs, reminder_notification)
from hive.daemon.notify import (DeliveryStatus, InboxNotifier, Notification,
                                NotificationDispatcher, Notifier)
from hive.daemon.state import BRIEF_DATE_KEY, NAG_KEY, DaemonStateStore
from hive.models.chat import (ChatMessage, ChatProvider, ChatRequest, ChatResult,
                              ProviderStatus)
from hive.models.cooldown import CooldownStore
from hive.models.pool import ProviderPool
from hive.paths import HivePaths
from hive.register.models import ItemDraft, Priority
from hive.register.service import RegisterService
from hive.register.store import RegisterStore
from hive.settings.secrets import SecretStore

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)          # Sat 14:30 in Karachi


def khi(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KHI)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeNotifier(Notifier):
    def __init__(self, channel: str, *script: DeliveryStatus) -> None:
        self.channel = channel
        self.script = list(script)
        self.sent: list[Notification] = []

    async def send(self, n: Notification) -> DeliveryStatus:
        self.sent.append(n)
        return self.script.pop(0) if self.script else "sent"


class FakeActivity(ActivitySource):
    def __init__(self, pending: int = 0) -> None:
        self.pending = pending

    def counts(self, now: datetime) -> ActivityCounts:
        return ActivityCounts(pending_approvals=self.pending)


class FakeProvider(ChatProvider):
    def __init__(self, name: str, script: list[ChatResult | Exception], *,
                 kind: str = "openai_compatible", supports_tools: bool = True) -> None:
        self.name, self.kind, self.supports_tools = name, kind, supports_tools
        self.script = list(script)
        self.requests: list[ChatRequest] = []

    async def chat(self, request: ChatRequest) -> ChatResult:
        self.requests.append(request)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, kind=self.kind, ok=True, detail="fake")


def reply(text: str, *, provider: str = "x") -> ChatResult:
    return ChatResult(text=text, provider=provider)


def make_pool(*providers: FakeProvider) -> ProviderPool:
    return ProviderPool({p.name: p for p in providers}, order=[p.name for p in providers],
                        allowed_private=[p.name for p in providers],
                        cooldowns=CooldownStore(None))


class CountingPhraser(BriefPhraser):
    def __init__(self) -> None:
        super().__init__(pool_factory=lambda c: pytest.fail("no model"), available=lambda c: False)
        self.calls = 0

    async def phrase(self, text: str, config: HiveConfig) -> tuple[str, str]:
        self.calls += 1
        return text, "fallback"


class Wrapped:
    """Delegates to a RegisterService but can make mark_reminded fail."""

    def __init__(self, inner: RegisterService, *failures: BaseException) -> None:
        self.inner = inner
        self.failures = list(failures)

    @property
    def tz(self) -> Any:
        return self.inner.tz

    def mark_reminded(self, ref: str, at: datetime | None = None) -> Any:
        if self.failures:
            raise self.failures.pop(0)
        return self.inner.mark_reminded(ref, at)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def make_ctx(tmp_path: Path, clock: FakeClock, *, notifiers: dict[str, Notifier] | None = None,
             pending: int = 0, phraser: BriefPhraser | None = None
             ) -> tuple[DaemonContext, RegisterService]:
    paths = HivePaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d", state_dir=tmp_path / "s")
    db = paths.database_file
    state, inbox = DaemonStateStore(db), InboxStore(db, clock=clock)
    register = RegisterService(RegisterStore(db), tz=KHI, clock=clock)
    ctx = DaemonContext(
        paths=paths, state=state, inbox=inbox,
        dispatcher=NotificationDispatcher(notifiers or {"desktop": FakeNotifier("desktop"),
                                                        "chat": InboxNotifier(inbox)},
                                          inbox, state),
        register=lambda cfg: register, activity=FakeActivity(pending),
        phraser=phraser or BriefPhraser(pool_factory=lambda c: pytest.fail("no model"),
                                        available=lambda c: False))
    return ctx, register


def cfg(**awareness: object) -> HiveConfig:
    return HiveConfig(core={"timezone": "Asia/Karachi"}, awareness=awareness)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def desktop_of(ctx: DaemonContext) -> FakeNotifier:
    return ctx.dispatcher.notifiers["desktop"]  # type: ignore[return-value]


# --- reminders ---------------------------------------------------------------------------

def test_reminder_job_notifies_and_marks(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    ctx, register = make_ctx(tmp_path, clock)
    item = register.add(ItemDraft(kind="reminder", title="Check LMS",
                                  remind_at=T0 - timedelta(minutes=1)))
    job = ReminderJob(ctx)
    assert run(job.run(T0, cfg())) == "1 reminder(s)"
    sent = desktop_of(ctx).sent
    assert len(sent) == 1 and sent[0].title == "Hive reminder: Check LMS"
    assert len(ctx.inbox.list()) == 1
    assert register.get(item.item_id).last_reminded_at == T0
    assert run(job.run(T0, cfg())) == "0 reminder(s)"
    assert len(desktop_of(ctx).sent) == 1


def test_reminder_job_recurring_moves_forward(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    ctx, register = make_ctx(tmp_path, clock)
    item = register.add(ItemDraft(kind="reminder", title="Gym", remind_at=khi(5, 14),
                                  recurrence="daily"))
    job = ReminderJob(ctx)
    run(job.run(T0, cfg()))
    assert register.get(item.item_id).remind_at == khi(6, 14)
    assert len(desktop_of(ctx).sent) == 1
    later = T0 + timedelta(days=1)
    clock.now = later
    run(job.run(later, cfg()))
    assert len(desktop_of(ctx).sent) == 2
    assert desktop_of(ctx).sent[0].dedupe_key != desktop_of(ctx).sent[1].dedupe_key


def test_reminder_crash_between_notify_and_mark_no_duplicate(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    ctx, register = make_ctx(tmp_path, clock)
    item = register.add(ItemDraft(kind="reminder", title="Call", remind_at=T0 - timedelta(minutes=1)))
    wrapped = Wrapped(register, RuntimeError("boom"))
    ctx.register = lambda cfg: wrapped  # type: ignore[assignment,return-value]
    job = ReminderJob(ctx)
    with pytest.raises(RuntimeError):
        run(job.run(T0, cfg()))
    assert run(job.run(T0, cfg())) == "1 reminder(s)"
    assert len(desktop_of(ctx).sent) == 1 and len(ctx.inbox.list()) == 1
    assert register.get(item.item_id).last_reminded_at == T0


def test_reminder_item_gone_is_skipped(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    ctx, register = make_ctx(tmp_path, clock)
    register.add(ItemDraft(kind="reminder", title="Call", remind_at=T0 - timedelta(minutes=1)))
    wrapped = Wrapped(register, RegisterStateError("done"))
    ctx.register = lambda cfg: wrapped  # type: ignore[assignment,return-value]
    assert run(ReminderJob(ctx).run(T0, cfg())) == "0 reminder(s)"


def test_reminder_notification_text(tmp_path: Path) -> None:
    clock = FakeClock(T0 - timedelta(hours=3))
    ctx, register = make_ctx(tmp_path, clock)
    item = register.add(ItemDraft(kind="todo", title="Pay bill", body="Use the app", due_at=khi(5, 18),
                                  remind_at=khi(5, 12, 30), priority=Priority.HIGH))
    n = reminder_notification(item, tz=KHI, now=T0)
    assert n.body.split("\n") == [
        f"[{item.short_id}] todo, due 18:00", "Late: it was set for 12:30", "Use the app",
        f"Done: hive register done {item.short_id} | Snooze: hive register snooze {item.short_id}"]
    assert n.urgency == "critical" and n.kind == "reminder"
    assert n.dedupe_key == f"reminder:{item.item_id}:2026-12-05T07:30:00+00:00"
    for i in range(3):
        register.add(ItemDraft(kind="reminder", title=f"r{i}",
                               remind_at=T0 - timedelta(minutes=i + 1)))
    clock.now = T0
    ctx.state.set("x", 1, now=T0)
    only = HiveConfig(core={"timezone": "Asia/Karachi"}, daemon={"max_reminders_per_tick": 2})
    # 4 reminders are due (the todo above too); only 2 may go out in one tick
    assert run(ReminderJob(ctx).run(T0, only)) == "2 reminder(s)"
    assert len(desktop_of(ctx).sent) == 2


# --- daily brief -------------------------------------------------------------------------

def test_brief_job_sends_once_per_day(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    ctx, _ = make_ctx(tmp_path, clock)
    job = DailyBriefJob(ctx)
    assert run(job.run(T0, cfg())).startswith("brief 2026-12-05")
    assert [m.kind for m in ctx.inbox.list()] == ["brief"]
    assert ctx.state.get(BRIEF_DATE_KEY) == "2026-12-05"
    assert run(job.run(T0, cfg())) == "not due"
    assert run(job.run(khi(6, 7), cfg())) == "not due"
    assert run(job.run(khi(6, 8), cfg())).startswith("brief 2026-12-06")
    assert len(ctx.inbox.list()) == 2


def test_brief_job_catch_up_after_sleep(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, FakeClock(T0))
    ctx.state.set(BRIEF_DATE_KEY, "2026-12-04", now=T0)
    job = DailyBriefJob(ctx)
    assert run(job.run(khi(5, 7), cfg())) == "not due"
    assert run(job.run(khi(5, 21), cfg())).startswith("brief 2026-12-05")
    assert run(job.run(khi(5, 21, 1), cfg())) == "not due"
    assert len(ctx.inbox.list()) == 1


def test_brief_job_disabled_and_draft_reused(tmp_path: Path) -> None:
    phraser = CountingPhraser()
    ctx, _ = make_ctx(tmp_path, FakeClock(T0), phraser=phraser)
    job = DailyBriefJob(ctx)
    assert run(job.run(T0, cfg(daily_brief_enabled=False))) == "disabled"
    real = ctx.dispatcher

    class FailOnce:
        def __init__(self) -> None:
            self.failed = False

        async def deliver(self, *args: Any, **kwargs: Any) -> Any:
            if not self.failed:
                self.failed = True
                raise StateError("down")
            return await real.deliver(*args, **kwargs)

    ctx.dispatcher = FailOnce()  # type: ignore[assignment]
    with pytest.raises(StateError):
        run(job.run(T0, cfg()))
    assert run(job.run(T0, cfg())).startswith("brief ")
    assert phraser.calls == 1


def make_brief_register(tmp_path: Path) -> tuple[Any, Any, Any, Any]:
    clock = FakeClock(T0 - timedelta(days=3))
    _, register = make_ctx(tmp_path, clock)
    d = register.add(ItemDraft(kind="deadline", title="DSA assignment", due_at=khi(3, 23, 59),
                               priority=Priority.HIGH))
    r = register.add(ItemDraft(kind="reminder", title="Check LMS", remind_at=khi(5, 21)))
    t = register.add(ItemDraft(kind="todo", title="Pay bill", due_at=khi(8, 11)))
    register.add(ItemDraft(kind="goal", title="Become a Flutter expert"))
    return register, d, r, t


def test_render_brief_golden(tmp_path: Path) -> None:
    register, d, r, t = make_brief_register(tmp_path)
    title, body = render_brief(register.daily_brief(T0), ActivityCounts(pending_approvals=2),
                               tz=KHI, now=T0)
    assert title == "Hive: aaj ka brief (Sat 05 Dec)"
    assert body == "\n".join([
        "Sat 2026-12-05, Asia/Karachi", "Overdue (1):",
        f"- [{d.short_id}] deadline: DSA assignment (due Thu 03 Dec 23:59, high)",
        "Aaj (1):", f"- [{r.short_id}] reminder: Check LMS (remind 21:00)",
        "Agle 7 din (1):", f"- [{t.short_id}] todo: Pay bill (due Tue 08 Dec 11:00)",
        "Goals: Become a Flutter expert", "Approvals pending: 2 (hive approval pending)"])


def test_render_brief_empty_and_caps(tmp_path: Path) -> None:
    clock = FakeClock(T0)
    _, register = make_ctx(tmp_path, clock)
    _, body = render_brief(register.daily_brief(T0), ActivityCounts(), tz=KHI, now=T0)
    assert body == "Sat 2026-12-05, Asia/Karachi\nOverdue: none\nAaj: kuch nahi"
    for i in range(8):
        register.add(ItemDraft(kind="todo", title=f"late {i}", due_at=T0 - timedelta(days=1, hours=i)))
    _, body = render_brief(register.daily_brief(T0), None, tz=KHI, now=T0)
    lines = body.split("\n")
    assert lines[1] == "Overdue (8):" and lines[7] == "- … +3 more" and lines[8] == "Aaj: kuch nahi"
    assert "Approvals" not in body


def test_brief_uses_model_when_available() -> None:
    text = "Sat 2026-12-05, Asia/Karachi\n- [a1b2c3d4] todo: Pay"
    provider = FakeProvider("cli", [reply("Salam! [a1b2c3d4] kal", provider="cli")])
    config = HiveConfig(subagents={"provider_order": ["cli"]})
    phraser = BriefPhraser(pool_factory=lambda c: make_pool(provider), available=lambda c: True)
    body, source = run(phraser.phrase(text, config))
    assert (body, source) == ("Salam! [a1b2c3d4] kal", "model:cli")
    request = provider.requests[0]
    assert request.tools == [] and request.private is True
    assert request.messages[0].content == BRIEF_SYSTEM_PROMPT
    assert request.messages[1].content.startswith("<brief>\n")


def test_brief_model_fallbacks() -> None:
    text = "- [a1b2c3d4] todo: Pay"
    config = HiveConfig(subagents={"provider_order": ["cli"]})
    for item in (ProviderUnavailable("cli", "usage_limit", "x"), reply("no ids here"),
                 reply("   "), TimeoutError()):
        provider = FakeProvider("cli", [item])
        phraser = BriefPhraser(pool_factory=lambda c, p=provider: make_pool(p),  # type: ignore[misc]
                               available=lambda c: True)
        assert run(phraser.phrase(text, config)) == (text, "fallback")
    phraser = BriefPhraser(pool_factory=lambda c: pytest.fail("pool built"),
                           available=lambda c: False)
    assert run(phraser.phrase(text, config)) == (text, "fallback")


class FakeSecrets(SecretStore):
    def __init__(self, values: dict[str, str] | None = None, fail: bool = False) -> None:
        self.values, self.fail = values or {}, fail

    def get(self, name: str) -> str | None:
        if self.fail:
            raise SecretStoreError("locked")
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> bool:
        return self.values.pop(name, None) is not None

    def names(self) -> list[str]:
        return sorted(self.values)

    def healthcheck(self) -> str:
        return "fake"


def test_model_available_rules() -> None:
    found, none = (lambda c: "/usr/bin/claude"), (lambda c: None)
    empty = lambda: FakeSecrets()  # noqa: E731
    assert model_available(HiveConfig(), secret_store=empty, which=found) is True
    assert model_available(HiveConfig(), secret_store=empty, which=none) is False
    off = HiveConfig(awareness={"brief_use_model": False})
    assert model_available(off, secret_store=empty, which=found) is False
    keyed = lambda: FakeSecrets({"gemini.api_key": "k"})  # noqa: E731
    open_cfg = HiveConfig(manager={"private": False})
    assert model_available(open_cfg, secret_store=keyed, which=none) is True
    assert model_available(HiveConfig(), secret_store=keyed, which=none) is False
    broken = lambda: FakeSecrets(fail=True)  # noqa: E731
    assert model_available(open_cfg, secret_store=broken, which=none) is False


# --- cleanup, nag, opportunities -----------------------------------------------------------

def test_cleanup_job_reaps_and_prunes(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, FakeClock(T0))
    db = ctx.paths.database_file
    SubagentJobStore(db).add(SubagentJob(kind="generic", task="x", status="running",
                                         created_at=T0 - timedelta(seconds=2000),
                                         started_at=T0 - timedelta(seconds=2000)))
    ctx.state.record_delivery("reminder:old:1", "chat", T0 - timedelta(days=40))
    ctx.state.record_delivery("reminder:new:1", "chat", T0)
    summary = run(CleanupJob(ctx).run(T0, cfg()))
    assert summary.startswith("reaped 1")
    assert SubagentJobStore(db).list()[0].status == "failed"
    assert not ctx.state.has_delivery("reminder:old:1", "chat")
    assert ctx.state.has_delivery("reminder:new:1", "chat")


def test_approval_nag_rate_limited(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, FakeClock(T0), pending=2)
    job = ApprovalNagJob(ctx)
    assert run(job.run(T0, cfg())) == "nagged 2"
    assert desktop_of(ctx).sent[0].title == "Hive: 2 approvals waiting"
    assert run(job.run(T0 + timedelta(minutes=10), cfg())) == "rate limited"
    assert run(job.run(T0 + timedelta(minutes=61), cfg())) == "nagged 2"
    assert len(ctx.inbox.list()) == 1 and len(desktop_of(ctx).sent) == 2
    ctx.activity.pending = 0  # type: ignore[attr-defined]
    assert run(job.run(T0 + timedelta(minutes=200), cfg())) == "none pending"


def test_approval_nag_disabled_and_quiet(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, FakeClock(T0), pending=1)
    job = ApprovalNagJob(ctx)
    assert run(job.run(T0, cfg(approval_nag_minutes=0))) == "disabled"
    assert run(job.run(T0, cfg(quiet_hours="14:00-15:00"))) == "quiet"
    assert ctx.state.get(NAG_KEY) is None


def test_opportunity_hook(tmp_path: Path) -> None:
    assert run(NullOpportunityFinder().find(T0, [])) == []
    ctx, _ = make_ctx(tmp_path, FakeClock(T0))
    assert [j.name for j in default_jobs(ctx)] == [
        "cleanup", "reminders", "daily_brief", "approval_nag"]

    class Finder(OpportunityFinder):
        async def find(self, now: datetime, goals: list[Any]) -> list[Notification]:
            return [Notification(kind="opportunity", title="Course", body="b",
                                 dedupe_key="opportunity:course1")]

    jobs = default_jobs(ctx, opportunity_finder=Finder())
    assert jobs[-1].name == "opportunities" and isinstance(jobs[-1], OpportunityJob)
    assert run(jobs[-1].run(T0, cfg())) == "1 suggestion(s)"
    assert run(jobs[-1].run(T0, cfg())) == "done today"
    assert run(jobs[-1].run(T0 + timedelta(days=1), cfg())) == "1 suggestion(s)"
    assert len(desktop_of(ctx).sent) == 1          # same dedupe key: the pop-up is not repeated
