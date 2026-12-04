"""Pure helpers for the Claude CLI: stream-json parsing, failure classification, prompts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Sequence

from hive.core.errors import ProviderRequestError
from hive.models.chat import ChatMessage, Usage

SESSION_NOT_FOUND = re.compile(r"no conversation found", re.I)
USAGE_LIMIT = re.compile(
    r"usage limit|hit your limit|(?:5-hour|weekly|session) limit|out of extra usage", re.I)
AUTH_ERROR = re.compile(r"/login|not logged in|invalid api key|oauth token (?:has )?expired|"
                        r"authentication_error|unauthori[sz]ed|\b401\b|\b403\b", re.I)
RATE_LIMIT = re.compile(r"rate.?limit|overloaded|\b429\b|\b529\b", re.I)
RESET_EPOCH = re.compile(r"\|(\d{10})\b")          # "Claude AI usage limit reached|1767225600"
MAX_NOISE_CHARS = 4000


@dataclass(frozen=True)
class StreamOutcome:
    has_result: bool
    result_text: str | None
    assistant_text: str
    is_error: bool
    subtype: str | None
    session_id: str | None
    model: str | None
    usage: Usage
    noise: str


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _usage(raw: Any, cost: Any) -> Usage:
    data = raw if isinstance(raw, dict) else {}
    input_tokens = (_int(data.get("input_tokens")) + _int(data.get("cache_read_input_tokens"))
                    + _int(data.get("cache_creation_input_tokens")))
    cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    return Usage(input_tokens=input_tokens, output_tokens=_int(data.get("output_tokens")),
                 cost_usd=cost_usd)


def parse_stream(stdout: str) -> StreamOutcome:
    has_result = False
    result_text: str | None = None
    assistant: list[str] = []
    is_error = False
    subtype: str | None = None
    session_id: str | None = None
    model: str | None = None
    usage = Usage()
    noise: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            noise.append(line)
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            if isinstance(event.get("session_id"), str):
                session_id = event["session_id"]
            if isinstance(event.get("model"), str):
                model = event["model"]
        elif kind == "assistant":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "text" \
                        and isinstance(block.get("text"), str):
                    assistant.append(block["text"])
        elif kind == "result":
            has_result = True
            result_text = event["result"] if isinstance(event.get("result"), str) else None
            is_error = bool(event.get("is_error"))
            subtype = event["subtype"] if isinstance(event.get("subtype"), str) else None
            if isinstance(event.get("session_id"), str):
                session_id = event["session_id"]
            usage = _usage(event.get("usage"), event.get("total_cost_usd"))
    return StreamOutcome(
        has_result=has_result, result_text=result_text, assistant_text="".join(assistant),
        is_error=is_error, subtype=subtype, session_id=session_id, model=model, usage=usage,
        noise="\n".join(noise)[-MAX_NOISE_CHARS:])


def classify_failure(text: str, *, now: float) -> tuple[str, float | None]:
    retry: float | None = None
    match = RESET_EPOCH.search(text)
    if match and int(match.group(1)) - now > 0:
        retry = float(int(match.group(1)) - now)
    if SESSION_NOT_FOUND.search(text):
        return "session_not_found", None
    if USAGE_LIMIT.search(text):
        return "usage_limit", retry
    if AUTH_ERROR.search(text):
        return "auth", None
    if RATE_LIMIT.search(text):
        return "rate_limit", retry
    return "cli_error", None


def render_cli_prompt(messages: Sequence[ChatMessage], *, resume: bool) -> tuple[str | None, str]:
    system = [m.content for m in messages if m.role == "system"]
    system_prompt = "\n\n".join(system) if system else None
    rest = [m for m in messages if m.role != "system"]
    if not rest or rest[-1].role != "user":
        raise ProviderRequestError("claude_cli", "invalid_request",
                                   "last message must be from the user")
    if resume:
        return system_prompt, rest[-1].content
    if len(rest) == 1:
        return system_prompt, rest[0].content
    blocks: list[str] = []
    for message in rest:
        if message.role == "user":
            blocks.append(f"User: {message.content}")
        elif message.role == "assistant":
            calls = "".join(f" [called tool {call.name}]" for call in message.tool_calls)
            blocks.append(f"Assistant: {message.content}{calls}")
        else:
            label = message.name or message.tool_call_id
            blocks.append(f"Tool result ({label}): {message.content}")
    return system_prompt, ("Conversation so far:\n\n" + "\n\n".join(blocks)
                           + "\n\nReply to the last User message.")
