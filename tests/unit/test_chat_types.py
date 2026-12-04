"""Tests for the chat message/tool types."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hive.models.chat import ChatMessage, ChatProvider, ChatRequest, ToolCall, ToolSpec
from hive.models.openai_compatible_provider import OpenAICompatibleProvider
from hive.models.provider import ModelProvider, ModelRequest, ModelResponse


def test_tool_message_requires_tool_call_id() -> None:
    with pytest.raises(ValidationError, match="tool message needs tool_call_id"):
        ChatMessage(role="tool", content="x")
    assert ChatMessage(role="tool", content="x", tool_call_id="c1").tool_call_id == "c1"


def test_tool_calls_only_allowed_on_assistant() -> None:
    call = ToolCall(id="c1", name="search", arguments={"q": "a"})
    with pytest.raises(ValidationError, match="only assistant messages carry tool_calls"):
        ChatMessage(role="user", content="x", tool_calls=[call])
    assert ChatMessage(role="assistant", tool_calls=[call]).tool_calls[0].name == "search"


def test_chat_request_rejects_duplicate_and_invalid_tool_names() -> None:
    message = ChatMessage(role="user", content="hi")
    with pytest.raises(ValidationError, match="duplicate tool name"):
        ChatRequest(messages=[message], tools=[ToolSpec(name="a"), ToolSpec(name="a")])
    with pytest.raises(ValidationError):
        ToolSpec(name="bad name!")
    with pytest.raises(ValidationError):
        ToolCall(id="c", name="x" * 65)


def test_chat_request_requires_at_least_one_message() -> None:
    with pytest.raises(ValidationError):
        ChatRequest(messages=[])


def test_legacy_model_types_unchanged() -> None:
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}], model="m")
    assert request.max_tokens == 1024 and request.temperature == 0.2
    response = ModelResponse(text="t", model="m", provider="p")
    assert response.provider == "p"
    provider = OpenAICompatibleProvider("http://x", "k", timeout=5)
    assert isinstance(provider, ModelProvider)
    assert isinstance(provider, ChatProvider)
