"""Tests for the pure Claude CLI stream helpers."""

from __future__ import annotations

import pytest

from hive.core.errors import ProviderRequestError
from hive.models.chat import ChatMessage, ToolCall
from hive.models.claude_stream import classify_failure, parse_stream, render_cli_prompt

OK_STREAM = "\n".join([
    '{"type":"system","subtype":"init","session_id":"sess-1","model":"claude-test"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Hello"}]},"session_id":"sess-1"}',
    '{"type":"result","subtype":"success","is_error":false,"result":"Hello","session_id":"sess-1",'
    '"usage":{"input_tokens":10,"output_tokens":2,"cache_read_input_tokens":5},"total_cost_usd":0.01}',
])
LIMIT_STREAM = ('{"type":"result","subtype":"success","is_error":true,'
                '"result":"Claude AI usage limit reached|1767225600","session_id":"sess-1"}')


def test_parse_stream_success_extracts_text_session_usage_model() -> None:
    outcome = parse_stream(OK_STREAM)
    assert outcome.has_result and not outcome.is_error
    assert outcome.result_text == "Hello"
    assert outcome.assistant_text == "Hello"
    assert outcome.session_id == "sess-1"
    assert outcome.model == "claude-test"
    assert outcome.usage.input_tokens == 15
    assert outcome.usage.output_tokens == 2
    assert outcome.usage.cost_usd == 0.01
    assert outcome.subtype == "success"


def test_parse_stream_collects_noise_lines() -> None:
    outcome = parse_stream("warning: something\n\n" + OK_STREAM + "\n[1, 2]\n")
    assert "warning: something" in outcome.noise
    assert "[1, 2]" in outcome.noise
    assert outcome.result_text == "Hello"


def test_parse_stream_without_result_event() -> None:
    outcome = parse_stream("\n".join(OK_STREAM.splitlines()[:2]))
    assert outcome.has_result is False
    assert outcome.result_text is None
    assert outcome.assistant_text == "Hello"


def test_classify_usage_limit_with_reset_epoch() -> None:
    assert classify_failure("Claude AI usage limit reached|1767225600", now=1767225000) == (
        "usage_limit", 600.0)


def test_classify_auth_error() -> None:
    assert classify_failure("Invalid API key · Please run /login", now=0)[0] == "auth"


def test_classify_rate_limit_and_overloaded() -> None:
    assert classify_failure("overloaded_error", now=0)[0] == "rate_limit"
    assert classify_failure("API Error: 429", now=0)[0] == "rate_limit"


def test_classify_session_not_found() -> None:
    assert classify_failure("No conversation found with session ID: x", now=0) == (
        "session_not_found", None)


def test_classify_unknown_is_cli_error() -> None:
    assert classify_failure("something odd", now=0) == ("cli_error", None)


def test_render_prompt_single_user_message() -> None:
    assert render_cli_prompt([ChatMessage(role="user", content="hi")], resume=False) == (None, "hi")


def test_render_prompt_transcript_with_system_and_tools() -> None:
    messages = [
        ChatMessage(role="system", content="S1"), ChatMessage(role="system", content="S2"),
        ChatMessage(role="user", content="q1"),
        ChatMessage(role="assistant", content="a1",
                    tool_calls=[ToolCall(id="c1", name="search")]),
        ChatMessage(role="tool", content="r1", tool_call_id="c1", name="search"),
        ChatMessage(role="user", content="q2"),
    ]
    system, text = render_cli_prompt(messages, resume=False)
    assert system == "S1\n\nS2"
    assert "User: q1" in text and "Assistant: a1 [called tool search]" in text
    assert "Tool result (search): r1" in text
    assert text.startswith("Conversation so far:")
    assert text.endswith("Reply to the last User message.")


def test_render_prompt_resume_sends_only_last_user_message() -> None:
    messages = [ChatMessage(role="user", content="q1"),
                ChatMessage(role="assistant", content="a1"),
                ChatMessage(role="user", content="q2")]
    assert render_cli_prompt(messages, resume=True) == (None, "q2")


def test_render_prompt_requires_last_user_message() -> None:
    with pytest.raises(ProviderRequestError) as info:
        render_cli_prompt([ChatMessage(role="user", content="q"),
                           ChatMessage(role="assistant", content="a")], resume=False)
    assert info.value.reason == "invalid_request"
    with pytest.raises(ProviderRequestError):
        render_cli_prompt([ChatMessage(role="system", content="s")], resume=False)
