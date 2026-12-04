"""Minimal sub-agent runtime: runs queued jobs with bounded slots, timeouts and cheap-first order."""

from __future__ import annotations

import asyncio
import functools
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Sequence

from hive.agents.jobs import SubagentJobStore
from hive.agents.registry import Agent, AgentRegistry, AgentStatus
from hive.agents.scheduler import LockBusyError, LockStore, Scheduler
from hive.agents.subagent import Subagent, SubagentContext, SubagentJob
from hive.core.errors import HiveError, ProviderError
from hive.core.models import utc_now
from hive.models.pool import ProviderPool
from hive.observability.logger import redact

MAX_RESULT_CHARS = 20000
SLOT_KEY = "subagent-slot-{}"


class SubagentRuntime:
    def __init__(self, store: SubagentJobStore, pool: ProviderPool, *,
                 subagents: Mapping[str, Subagent], order: Sequence[str], locks: LockStore,
                 agents: AgentRegistry, scheduler: Scheduler, max_slots: int,
                 timeout_seconds: float, queue_wait_seconds: float, workspace_root: Path,
                 clock: Callable[[], datetime] = utc_now,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 poll_seconds: float = 2.0) -> None:
        self.store = store
        self.pool = pool
        self.subagents = subagents
        self.order = list(order)
        self.locks = locks
        self.agents = agents
        self.scheduler = scheduler
        self.max_slots = max_slots
        self.timeout_seconds = timeout_seconds
        self.queue_wait_seconds = queue_wait_seconds
        self.workspace_root = workspace_root
        self.clock = clock
        self.sleep = sleep
        self.poll_seconds = poll_seconds

    async def run_jobs(self, job_ids: Sequence[str]) -> list[SubagentJob | None]:
        return await self.scheduler.run([functools.partial(self.run_job, j) for j in job_ids])

    async def run_job(self, job_id: str) -> SubagentJob | None:
        job = self.store.claim(job_id, self.clock())
        if job is None:
            return None
        agent = self.agents.add(Agent(
            objective=f"{job.kind}: {job.task[:150]}", status=AgentStatus.WORKING,
            workspace=self.workspace_root / job.job_id, latest_action="started"))
        job.agent_id = agent.agent_id
        self.store.save(job)
        slot = await self._acquire_slot(job, agent.agent_id)
        if slot is None:
            job.status = "failed"
            job.error = f"no free sub-agent slot after {self.queue_wait_seconds:g}s"
        else:
            try:
                await self._execute(job)
            finally:
                self.locks.release(slot, agent_id=agent.agent_id)
        job.finished_at = self.clock()
        self.store.save(job)
        agent.status = AgentStatus.IDLE if job.status == "done" else AgentStatus.FAILED
        agent.latest_action = job.status
        self.agents.update(agent)
        return job

    async def _execute(self, job: SubagentJob) -> None:
        try:
            output = await asyncio.wait_for(
                self.subagents[job.kind].run(job, SubagentContext(self.pool, self.order)),
                self.timeout_seconds)
            text = output.text
            if len(text) > MAX_RESULT_CHARS:
                text = text[:MAX_RESULT_CHARS] + "\n…[truncated]"
            job.status = "done"
            job.result = text
            job.provider = output.provider
        except TimeoutError:
            job.status = "failed"
            job.error = f"timed out after {self.timeout_seconds:g}s"
        except ProviderError as exc:
            job.status = "failed"
            job.error = str(exc)
        except HiveError as exc:
            job.status = "failed"
            job.error = redact(str(exc))[:500]
        except Exception as exc:  # a worker must never leave a job running
            job.status = "failed"
            job.error = f"internal error: {type(exc).__name__}"

    async def _acquire_slot(self, job: SubagentJob, agent_id: str) -> str | None:
        waited = 0.0
        while True:
            for i in range(self.max_slots):
                key = SLOT_KEY.format(i)
                try:
                    self.locks.acquire(key, agent_id=agent_id, task_id=job.job_id,
                                       ttl_seconds=int(self.timeout_seconds) + 60)
                    return key
                except LockBusyError:
                    continue
            if waited >= self.queue_wait_seconds:
                return None
            await self.sleep(self.poll_seconds)
            waited += self.poll_seconds
