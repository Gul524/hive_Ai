"""Single-instance lock: flock on a pidfile in the state directory."""

from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

from hive.core.errors import DaemonError

logger = logging.getLogger("hive.daemon")

LOCK_FILE = "daemon/daemon.pid"              # under paths.state_dir


def lock_path(state_dir: Path) -> Path:
    return state_dir / LOCK_FILE


def _read_pid(fd: int) -> int | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return int(os.read(fd, 64).decode("ascii", "replace").strip())
    except (OSError, ValueError):
        return None


class InstanceLock:
    def __init__(self, path: Path, *, pid: int | None = None) -> None:
        self.path = path
        self.pid = os.getpid() if pid is None else pid
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            raise DaemonError("Daemon lock is already held by this object", code="invalid")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            raise DaemonError("Cannot create the daemon lock file", code="storage") from None
        try:
            os.chmod(self.path, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                other = _read_pid(fd)
                os.close(fd)
                raise DaemonError(
                    f"Hive daemon is already running (pid {other or 'unknown'})",
                    code="already_running") from None
            os.ftruncate(fd, 0)
            os.write(fd, f"{self.pid}\n".encode())
            os.fsync(fd)
        except DaemonError:
            raise
        except OSError:
            os.close(fd)
            raise DaemonError("Cannot create the daemon lock file", code="storage") from None
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def probe_lock(path: Path) -> tuple[bool, int | None]:
    """Return (held_by_someone, pid_in_file) without taking the lock."""
    if not path.exists():
        return (False, None)
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return (False, None)
    try:
        pid = _read_pid(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return (True, pid)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return (False, pid)
    finally:
        os.close(fd)
