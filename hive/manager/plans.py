"""`propose_plan`: create a task, plan and pending approvals. Nothing is approved or run."""

from __future__ import annotations

from hive.core.checkpoint import TaskStore, TransitionError
from hive.core.operator import ProposedAction, _action_plan
from hive.core.orchestrator import prepare_task_for_approval
from hive.execution.command_plan import PlanError, PlanStore
from hive.manager.registry import ToolArgs, ToolContext, ToolResult, fail
from hive.observability.logger import redact

from pydantic import Field


class ProposePlanArgs(ToolArgs):
    summary: str = Field(min_length=1, max_length=300,
                         description="One-line summary of the change")
    action: ProposedAction = Field(description="The system action to plan")


def propose_plan(ctx: ToolContext, args: ProposePlanArgs) -> ToolResult:
    if ctx.distro() != "fedora":
        return fail("unsupported", "System plans currently support Fedora only")
    try:
        _action_plan(args.action, task_id="pending", agent_id="manager")
    except (TransitionError, ValueError) as exc:
        return fail("invalid", redact(str(exc))[:500])
    except PlanError as exc:
        return fail("plan_error", redact(str(exc))[:500])
    db = ctx.paths.database_file
    task = TaskStore(db).create(f"Manager: {args.summary.strip()}", agent_id="manager")
    plan = _action_plan(args.action, task_id=task.task_id, agent_id="manager")
    approvals = PlanStore(db, audit_file=ctx.paths.state_dir / "audit.jsonl").add(
        plan, approval_minutes=ctx.config.approval.approval_expiry_minutes)
    prepare_task_for_approval(db, plan, [a.approval_id for a in approvals])
    return {"ok": True, "status": "awaiting_approval", "task_id": task.task_id,
            "plan_id": plan.plan_id, "summary": plan.summary,
            "risk_level": plan.risk_level.value,
            "approval_ids": [a.approval_id for a in approvals],
            "expires_at": approvals[0].expires_at.isoformat(),
            "user_instructions": (
                f"Review: hive approval show {approvals[0].approval_id} · "
                f"approve: hive approval approve <id> (each id) · run: hive run {plan.plan_id}")}
