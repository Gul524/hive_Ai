"""Tests for `hive register` through main() and handle()."""

from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from rich.console import Console

import hive.cli.app
from hive.awareness.activity import ActivityCounts, ActivitySource
from hive.cli.app import main
from hive.cli.register import handle
from hive.config.schema import HiveConfig
from hive.paths import resolve_paths
from hive.register.models import ItemDraft
from hive.register.service import RegisterService
from hive.register.store import RegisterStore

UTC = timezone.utc
KHI = ZoneInfo("Asia/Karachi")
T0 = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeActivity(ActivitySource):
    def counts(self, now: datetime) -> ActivityCounts:
        return ActivityCounts()


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HIVE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HIVE_SECRET_BACKEND", "file")
    return tmp_path


def make_service(tmp_path: Path, clock: FakeClock) -> RegisterService:
    return RegisterService(RegisterStore(tmp_path / "data" / "hive.db"), tz=KHI, clock=clock)


def run(service: RegisterService, tmp_path: Path, *argv: str) -> str:
    args = hive.cli.app._parser().parse_args(["register", *argv])
    console = Console(file=io.StringIO(), width=200)
    assert handle(args, HiveConfig(), resolve_paths(), console, service=service,
                  activity=FakeActivity()) == 0
    assert isinstance(console.file, io.StringIO)
    return console.file.getvalue()


def added_id(out: str) -> str:
    match = re.search(r"Added \w+ ([0-9a-f]{8}):", out)
    assert match, out
    return match.group(1)


def test_cli_add_list_show_done_via_main(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["register", "add", "todo", "Buy milk", "--due", "2030-01-01T10:00+00:00",
                 "--tag", "home"]) == 0
    out = capsys.readouterr().out
    assert "Added todo" in out
    short = added_id(out)
    assert main(["register", "list"]) == 0
    assert "Buy milk" in capsys.readouterr().out
    assert main(["register", "show", short]) == 0
    assert "home" in capsys.readouterr().out
    assert main(["register", "done", short]) == 0
    assert "Done" in capsys.readouterr().out
    assert main(["register", "list"]) == 0
    assert "No register items." in capsys.readouterr().out


def test_cli_list_json_is_exact(capsys: pytest.CaptureFixture[str]) -> None:
    title = "A very long title " * 8 + "[x]"
    assert main(["register", "add", "note", title]) == 0
    capsys.readouterr()
    assert main(["register", "list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1 and data[0]["title"] == title.strip()


def test_cli_title_with_brackets_printed_verbatim(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["register", "add", "note", "[bold]x[/bold]"]) == 0
    assert "[bold]x[/bold]" in capsys.readouterr().out
    assert main(["register", "list"]) == 0
    assert "[bold]x[/bold]" in capsys.readouterr().out


def test_cli_errors_exit_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["register", "done", "ffff"]) == 1
    assert "Error:" in capsys.readouterr().err
    assert main(["register", "add", "deadline", "X"]) == 1
    assert "needs a due time" in capsys.readouterr().err
    assert main(["register", "add", "todo", "X", "--due", "someday"]) == 1
    assert "Cannot read time" in capsys.readouterr().err
    assert main(["register", "add", "todo", "keep"]) == 0
    short = added_id(capsys.readouterr().out)
    assert main(["register", "delete", short]) == 1
    assert "Refusing to delete without --yes" in capsys.readouterr().err
    assert main(["register", "delete", short, "--yes"]) == 0
    assert "Deleted" in capsys.readouterr().out


def test_cli_edit_and_clear(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["register", "add", "todo", "Old", "--due", "2030-01-01T10:00+00:00"]) == 0
    short = added_id(capsys.readouterr().out)
    assert main(["register", "edit", short, "--title", "New", "--clear-due"]) == 0
    assert "Updated" in capsys.readouterr().out
    assert main(["register", "show", short, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["title"] == "New" and shown["due_at"] is None
    assert main(["register", "edit", short]) == 1
    assert "Nothing to change" in capsys.readouterr().err
    with pytest.raises(SystemExit) as info:
        main(["register", "edit", short, "--due", "fri", "--clear-due"])
    assert info.value.code == 2


def test_cli_snooze_default_and_cancel_with_fake_clock(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeClock(T0))
    item = service.add(ItemDraft(kind="todo", title="Plan"))
    assert f"Snoozed {item.short_id} until 15:30" in run(service, tmp_path, "snooze", item.short_id)
    assert "Cancelled" in run(service, tmp_path, "cancel", item.short_id)
    other = service.add(ItemDraft(kind="reminder", title="R", remind_at=T0 + timedelta(hours=1),
                                  recurrence="daily"))
    out = run(service, tmp_path, "done", other.short_id)
    assert out.startswith(f"Done {other.short_id}: R")


def test_cli_today_prints_capped_snapshot(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeClock(T0))
    for n in range(30):
        service.add(ItemDraft(kind="todo", title=f"Late task number {n} " + "x" * 80,
                              due_at=T0 - timedelta(days=1 + n)))
    out = run(service, tmp_path, "today")
    assert out.startswith("Now: Sat 2026-12-05 14:30 Asia/Karachi (UTC+05:00)")
    assert len(run(service, tmp_path, "today", "--max-chars", "300").strip()) <= 300


def test_cli_help_runs() -> None:
    with pytest.raises(SystemExit) as info:
        main(["register", "--help"])
    assert info.value.code == 0
