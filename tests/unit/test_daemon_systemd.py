"""Tests for the systemd user unit rendering and install/uninstall (no systemctl, ever)."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from hive.core.errors import DaemonError
from hive.daemon.systemd import (UNIT_NAME, InstallResult, install_steps_text, install_unit,
                                 render_unit, systemd_user_dir, uninstall_steps_text,
                                 uninstall_unit, unit_environment)
from hive.paths import HivePaths

GOLDEN = """# Written by `hive daemon install`. Re-run it after moving Hive; do not edit by hand.
[Unit]
Description=Hive AI awareness daemon (reminders, daily brief)
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=/opt/hive/.venv/bin/python -m hive daemon run
Environment=PYTHONUNBUFFERED=1
Environment=PATH=/home/u/.local/bin:/usr/bin
Environment=HIVE_CONFIG_DIR=/home/u/.config/hive
Environment=HIVE_DATA_DIR=/home/u/.local/share/hive
Environment=HIVE_STATE_DIR=/home/u/.local/state/hive
Restart=always
RestartSec=10
RestartPreventExitStatus=3
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
"""

ENV = [("PYTHONUNBUFFERED", "1"), ("PATH", "/home/u/.local/bin:/usr/bin"),
       ("HIVE_CONFIG_DIR", "/home/u/.config/hive"), ("HIVE_DATA_DIR", "/home/u/.local/share/hive"),
       ("HIVE_STATE_DIR", "/home/u/.local/state/hive")]


def test_render_unit_golden_text() -> None:
    text = render_unit(python="/opt/hive/.venv/bin/python", environment=ENV, restart_seconds=10)
    assert text == GOLDEN and text.endswith("[Install]\nWantedBy=default.target\n")
    assert not text.endswith("\n\n")


def test_render_unit_rejects_unsafe_paths() -> None:
    for python, env in (("/opt/my hive/python", ENV), ("hive/python", ENV),
                        ("/opt/hive/python", [("HIVE_DATA_DIR", "/data/100%")])):
        with pytest.raises(DaemonError) as info:
            render_unit(python=python, environment=env, restart_seconds=10)
        assert info.value.code == "bad_path"


def test_systemd_user_dir_and_environment(tmp_path: Path) -> None:
    assert systemd_user_dir(environ={"XDG_CONFIG_HOME": "/x"}) == Path("/x/systemd/user")
    assert systemd_user_dir(environ={}, home=tmp_path) == tmp_path / ".config/systemd/user"
    paths = HivePaths(config_dir=Path("/c"), data_dir=Path("/d"), state_dir=Path("/s"))
    env = unit_environment(paths, {"PATH": "/usr/bin:/my bin:rel/bin:/usr/bin:/opt/x",
                                   "HIVE_DATA_DIR": "/d"})
    assert env == [("PYTHONUNBUFFERED", "1"), ("PATH", "/usr/bin:/opt/x"),
                   ("HIVE_CONFIG_DIR", "/c"), ("HIVE_DATA_DIR", "/d")]
    assert unit_environment(paths, {}) == [("PYTHONUNBUFFERED", "1"), ("HIVE_CONFIG_DIR", "/c")]


def test_install_writes_unit_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "xdg" / "systemd" / "user" / UNIT_NAME
    first = install_unit(GOLDEN, path)
    assert first.changed is True and path.read_text() == GOLDEN
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    second = install_unit(GOLDEN, path)
    assert second.changed is False
    steps = ["Next steps (Hive does not run these for you):",
             "  systemctl --user daemon-reload",
             "  systemctl --user enable --now hive-daemon.service",
             "Optional, to keep Hive running while you are logged out:",
             "  loginctl enable-linger", "Then check: hive daemon status"]
    assert install_steps_text(first) == "\n".join([f"Wrote {path}"] + steps)
    assert install_steps_text(second) == "\n".join([f"Unit file already up to date: {path}"] + steps)


def test_install_refuses_different_unit_without_force(tmp_path: Path) -> None:
    path = tmp_path / UNIT_NAME
    path.write_text("old\n")
    with pytest.raises(DaemonError) as info:
        install_unit(GOLDEN, path)
    assert info.value.code == "unit_exists" and "--force" in str(info.value)
    assert install_unit(GOLDEN, path, force=True).changed is True
    assert path.read_text() == GOLDEN


def test_uninstall_refuses_when_enabled(tmp_path: Path) -> None:
    path = tmp_path / UNIT_NAME
    path.write_text(GOLDEN)
    wants = tmp_path / "default.target.wants"
    wants.mkdir()
    (wants / UNIT_NAME).symlink_to(tmp_path / "missing-target")
    with pytest.raises(DaemonError) as info:
        uninstall_unit(path)
    assert info.value.code == "unit_enabled" and path.exists()
    assert uninstall_unit(path, force=True) is True and not path.exists()


def test_uninstall_removes_and_missing_ok(tmp_path: Path) -> None:
    path = tmp_path / UNIT_NAME
    path.write_text(GOLDEN)
    assert uninstall_unit(path) is True
    assert uninstall_unit(path) is False
    assert uninstall_steps_text(path, True) == (
        f"Removed {path}\nNext step (run it yourself):\n  systemctl --user daemon-reload")
    assert uninstall_steps_text(path, False) == f"No unit file at {path}; nothing to remove."
    assert isinstance(InstallResult(path=path, changed=True), InstallResult)
