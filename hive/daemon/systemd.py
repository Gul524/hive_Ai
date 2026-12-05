"""Render, write and remove the systemd user unit. Never starts a process."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

from pydantic import BaseModel

from hive.core.errors import DaemonError
from hive.paths import HivePaths

logger = logging.getLogger("hive.daemon")

UNIT_NAME = "hive-daemon.service"
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_./@+:=-]+$")
_SAFE_DIR = re.compile(r"^/[A-Za-z0-9_./@+-]*$")
_ENV_KEY = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def systemd_user_dir(*, environ: Mapping[str, str] | None = None,
                     home: Path | None = None) -> Path:
    env = os.environ if environ is None else environ
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (home or Path.home()) / ".config"
    return base / "systemd" / "user"


def unit_path(*, environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    return systemd_user_dir(environ=environ, home=home) / UNIT_NAME


def clean_path_env(value: str) -> str:
    seen: list[str] = []
    for entry in value.split(":"):
        if _SAFE_DIR.match(entry) and entry not in seen:
            seen.append(entry)
    return ":".join(seen)


def unit_environment(base_paths: HivePaths, environ: Mapping[str, str]) -> list[tuple[str, str]]:
    env: list[tuple[str, str]] = [("PYTHONUNBUFFERED", "1")]
    path = clean_path_env(environ.get("PATH", ""))
    if path:
        env.append(("PATH", path))
    env.append(("HIVE_CONFIG_DIR", str(base_paths.config_dir)))
    if environ.get("HIVE_DATA_DIR"):
        env.append(("HIVE_DATA_DIR", str(base_paths.data_dir)))
    if environ.get("HIVE_STATE_DIR"):
        env.append(("HIVE_STATE_DIR", str(base_paths.state_dir)))
    return env


def _bad_path(value: str) -> DaemonError:
    return DaemonError(
        f"Path '{value}' has characters a systemd unit cannot hold safely; move Hive to a path "
        "with letters, digits, '/', '.', '_', '-' only", code="bad_path")


def render_unit(*, python: str, environment: Sequence[tuple[str, str]],
                restart_seconds: int) -> str:
    if not _SAFE_DIR.match(python):
        raise _bad_path(python)
    for key, value in environment:
        if not _ENV_KEY.match(key):
            raise _bad_path(key)
        if not _SAFE_VALUE.match(value):
            raise _bad_path(value)
    if not 1 <= restart_seconds <= 600:
        raise ValueError("restart_seconds must be between 1 and 600")
    lines = [
        "# Written by `hive daemon install`. Re-run it after moving Hive; do not edit by hand.",
        "[Unit]",
        "Description=Hive AI awareness daemon (reminders, daily brief)",
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={python} -m hive daemon run",
        *[f"Environment={k}={v}" for k, v in environment],
        "Restart=always",
        f"RestartSec={restart_seconds}",
        "RestartPreventExitStatus=3",
        "TimeoutStopSec=30",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    return "\n".join(lines) + "\n"


class InstallResult(BaseModel):
    path: Path
    changed: bool


def install_unit(text: str, path: Path, *, force: bool = False) -> InstallResult:
    try:
        if path.exists():
            if path.read_text(encoding="utf-8") == text:
                return InstallResult(path=path, changed=False)
            if not force:
                raise DaemonError(f"{path} already exists with different content; "
                                  "re-run with --force to replace it", code="unit_exists")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         delete=False) as handle:
            handle.write(text)
            temp = Path(handle.name)
        os.replace(temp, path)
        os.chmod(path, 0o644)
    except OSError:
        raise DaemonError(f"Cannot write {path}", code="storage") from None
    return InstallResult(path=path, changed=True)


def uninstall_unit(path: Path, *, force: bool = False) -> bool:
    wants = path.parent / "default.target.wants" / UNIT_NAME
    if (wants.exists() or wants.is_symlink()) and not force:
        raise DaemonError("The service is still enabled. Run first: "
                          "systemctl --user disable --now hive-daemon.service",
                          code="unit_enabled")
    if not path.exists():
        return False
    try:
        path.unlink()
    except OSError:
        raise DaemonError(f"Cannot remove {path}", code="storage") from None
    return True


def install_steps_text(result: InstallResult) -> str:
    head = (f"Wrote {result.path}" if result.changed
            else f"Unit file already up to date: {result.path}")
    return "\n".join([
        head,
        "Next steps (Hive does not run these for you):",
        "  systemctl --user daemon-reload",
        "  systemctl --user enable --now hive-daemon.service",
        "Optional, to keep Hive running while you are logged out:",
        "  loginctl enable-linger",
        "Then check: hive daemon status",
    ])


def uninstall_steps_text(path: Path, removed: bool) -> str:
    if removed:
        return (f"Removed {path}\nNext step (run it yourself):\n"
                "  systemctl --user daemon-reload")
    return f"No unit file at {path}; nothing to remove."
