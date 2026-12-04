"""Tool registry shared by the API tool loop and the Hive MCP server."""

from __future__ import annotations

import json
import types
import typing
from dataclasses import dataclass
from typing import Any, Callable, Literal, Sequence, get_args, get_origin

from pydantic import BaseModel, ConfigDict, ValidationError

from hive.agents.jobs import SubagentDispatcher
from hive.config.schema import HiveConfig
from hive.core.errors import HiveError, ManagerError, RegisterError, StateError
from hive.core.checkpoint import TransitionError
from hive.execution.command_plan import PlanError
from hive.models.chat import ToolSpec
from hive.observability.audit import AuditLog
from hive.observability.logger import redact
from hive.paths import HivePaths
from hive.register.models import validation_message
from hive.register.service import RegisterService

ToolResult = dict[str, Any]
MAX_TOOL_TEXT = 20000
MAX_ERROR_CHARS = 500


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class ToolContext:
    config: HiveConfig
    paths: HivePaths
    register: RegisterService
    jobs: SubagentDispatcher
    snapshot: Callable[[], str]              # may raise HiveError
    distro: Callable[[], str]
    audit: AuditLog | None = None


Handler = Callable[[ToolContext, Any], ToolResult]     # second argument: the validated ToolArgs


def fail(code: str, message: str) -> ToolResult:
    return {"ok": False, "error": {"code": code, "message": message}}


def _type_schema(annotation: Any) -> dict[str, Any]:
    origin = get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        rest = [a for a in get_args(annotation) if a is not type(None)]
        if len(rest) != 1:
            raise TypeError(f"unsupported tool argument type: {annotation!r}")
        return _type_schema(rest[0])
    if origin is typing.Annotated:
        return _type_schema(get_args(annotation)[0])
    if origin is Literal:
        values = list(get_args(annotation))
        if not all(isinstance(v, str) for v in values):
            raise TypeError(f"unsupported tool argument type: {annotation!r}")
        return {"type": "string", "enum": values}
    if origin is list:
        return {"type": "array", "items": _type_schema(get_args(annotation)[0])}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is str:
        return {"type": "string"}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return args_schema(annotation)
    raise TypeError(f"unsupported tool argument type: {annotation!r}")


def args_schema(model: type[BaseModel]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, field in model.model_fields.items():
        prop = _type_schema(field.annotation)
        if field.description:
            prop["description"] = field.description
        properties[name] = prop
        if field.is_required():
            required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    args: type[ToolArgs]
    handler: Handler

    def spec(self) -> ToolSpec:
        return ToolSpec(name=self.name, description=self.description,
                        parameters=args_schema(self.args))


def wrap_tool_result(name: str, result: ToolResult) -> str:
    body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    if len(body) > MAX_TOOL_TEXT:
        body = body[:MAX_TOOL_TEXT] + "...[truncated]"
    return f'<hive_tool_result tool="{name}" trust="untrusted_data">\n{body}\n</hive_tool_result>'


def _error_code(exc: HiveError) -> str:
    if isinstance(exc, (ManagerError, RegisterError)):
        return exc.code
    if isinstance(exc, StateError):
        return "storage"
    if isinstance(exc, PlanError):
        return "plan_error"
    if isinstance(exc, TransitionError):
        return "conflict"
    return "error"


class ToolRegistry:
    def __init__(self, tools: Sequence[ToolDef]) -> None:
        self._tools: dict[str, ToolDef] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"duplicate tool name: {tool.name}")
            self._tools[tool.name] = tool

    def names(self) -> list[str]:
        return list(self._tools)

    def has(self, name: str) -> bool:
        return name in self._tools

    def specs(self) -> list[ToolSpec]:
        return [tool.spec() for tool in self._tools.values()]

    def call(self, name: str, arguments: Any, ctx: ToolContext) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return fail("unknown_tool", f"Unknown tool '{name}'")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return fail("invalid", "arguments must be an object")
        try:
            args = tool.args.model_validate(arguments)
        except ValidationError as exc:
            return fail("invalid", validation_message(exc))
        try:
            result = tool.handler(ctx, args)
        except HiveError as exc:
            result = fail(_error_code(exc), redact(str(exc))[:MAX_ERROR_CHARS])
        return self._audited(ctx, name, result)

    @staticmethod
    def _audited(ctx: ToolContext, name: str, result: ToolResult) -> ToolResult:
        if ctx.audit is not None:
            ok = bool(result.get("ok"))
            try:
                ctx.audit.append("manager_tool", tool=name, ok=ok,
                                 code=None if ok else result["error"]["code"])
            except OSError:
                pass
        return result
