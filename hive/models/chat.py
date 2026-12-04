"""Chat types and the `ChatProvider` interface used by the provider pool.

Session contract: callers always send the full message list. A provider that keeps
server-side state (Claude CLI) may send only the last user message when `session_id` is
set; API providers ignore `session_id` and send all messages. This is what lets the pool
fall back mid-conversation.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Role = Literal["system", "user", "assistant", "tool"]
TOOL_NAME = r"^[A-Za-z0-9_-]{1,64}$"


class ToolCall(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(pattern=TOOL_NAME)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessage(BaseModel):
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None      # required when role == "tool"
    name: str | None = None              # tool name, for role == "tool" (optional)

    @model_validator(mode="after")
    def _check_roles(self) -> "ChatMessage":
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("tool message needs tool_call_id")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only assistant messages carry tool_calls")
        return self


class ToolSpec(BaseModel):
    name: str = Field(pattern=TOOL_NAME)
    description: str = Field(default="", max_length=2000)
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}})   # JSON Schema


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[ToolSpec] = Field(default_factory=list)
    model: str | None = None             # overrides the provider's configured model
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_tokens: int = Field(default=1024, gt=0)
    private: bool = False                # True -> only privacy.allowed_private_providers
    session_id: str | None = None        # Claude CLI --resume id; API providers ignore it

    @field_validator("tools")
    @classmethod
    def _unique_tools(cls, value: list[ToolSpec]) -> list[ToolSpec]:
        names = [tool.name for tool in value]
        if len(set(names)) != len(names):
            raise ValueError("duplicate tool name")
        return value


class Usage(BaseModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = None


class ChatResult(BaseModel):
    text: str
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    provider: str                        # the provider *name*, e.g. "gemini_free"
    model: str | None = None
    session_id: str | None = None
    finish_reason: str | None = None


class ProviderStatus(BaseModel):
    name: str
    kind: str
    ok: bool
    detail: str                          # short, safe for printing (no keys, no e-mail)


class ChatProvider(ABC):
    name: str
    kind: str
    supports_tools: bool = False

    @abstractmethod
    async def chat(self, request: ChatRequest) -> ChatResult: ...

    @abstractmethod
    async def check(self) -> ProviderStatus: ...   # cheap health check, never a model call
