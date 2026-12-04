"""Injectable subprocess runner; all subprocess use in the provider layer goes through it."""

from __future__ import annotations

import asyncio
import os
import signal
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

MAX_OUTPUT_CHARS = 8_000_000
TERMINATE_GRACE_SECONDS = 3.0


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class ProcessRunner(ABC):
    @abstractmethod
    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult: ...


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


async def terminate_process_group(process: asyncio.subprocess.Process) -> None:
    """SIGTERM the whole process group, then SIGKILL after a grace period."""
    if process.returncode is not None:
        return
    _killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), TERMINATE_GRACE_SECONDS)
    except TimeoutError:
        _killpg(process.pid, signal.SIGKILL)
        await process.wait()


class AsyncioProcessRunner(ProcessRunner):
    async def run(self, argv: Sequence[str], *, stdin_text: str, timeout: float,
                  cwd: Path | None = None, env: Mapping[str, str] | None = None) -> ProcessResult:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=cwd,
            env=dict(env) if env is not None else None, start_new_session=True)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin_text.encode("utf-8")), timeout)
        except TimeoutError:
            await terminate_process_group(process)
            return ProcessResult(returncode=-1, stdout="", stderr="", timed_out=True)
        except BaseException:
            await terminate_process_group(process)
            raise
        return ProcessResult(process.returncode if process.returncode is not None else -1,
                             stdout.decode("utf-8", errors="replace"),
                             stderr.decode("utf-8", errors="replace"))
