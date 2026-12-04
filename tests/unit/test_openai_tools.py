"""Tests for OpenAICompatibleProvider tool calling, errors and key handling (MockTransport only)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Callable

import httpx
import pytest

from hive.core.errors import ProviderRequestError, ProviderUnavailable
from hive.models.chat import ChatMessage, ChatRequest, ToolCall, ToolSpec
from hive.models.openai_compatible_provider import (OpenAICompatibleProvider, to_openai_message,
                                                    to_openai_tool)
from hive.models.provider import ModelRequest
from hive.settings.secrets import FileSecretStore

BASE = "https://api.example.test/v1"


def make(tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response],
         key: str | None = "sk-stored-key-0001", name: str = "gemini_free"
         ) -> tuple[OpenAICompatibleProvider, FileSecretStore]:
    store = FileSecretStore(tmp_path / "cfg")
    if key is not None:
        store.set("test.api_key", key)
    provider = OpenAICompatibleProvider(
        BASE, None, name=name, model="m1", secret_store=store, secret_name="test.api_key",
        transport=httpx.MockTransport(handler))
    return provider, store


def user() -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content="hi")])


def completion(message: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"model": "m1-actual", "choices": [
        {"message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3}})


def test_chat_sends_tools_and_parses_tool_calls(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return completion({"content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "search", "arguments": '{"q": "x"}'}}]})

    provider, _ = make(tmp_path, handler)
    request = ChatRequest(messages=[ChatMessage(role="user", content="hi")],
                          tools=[ToolSpec(name="search", description="d")],
                          private=True, session_id="sess")
    result = asyncio.run(provider.chat(request))
    body = json.loads(seen[0].content)
    assert body["tools"][0]["type"] == "function" and body["tool_choice"] == "auto"
    assert seen[0].headers["Authorization"] == "Bearer sk-stored-key-0001"
    assert "private" not in body and "session_id" not in body
    assert seen[0].url.path.endswith("/chat/completions")
    assert result.text == ""
    assert result.tool_calls == [ToolCall(id="c1", name="search", arguments={"q": "x"})]
    assert (result.usage.input_tokens, result.usage.output_tokens) == (7, 3)
    assert result.provider == "gemini_free" and result.model == "m1-actual"


def test_message_conversion_for_tool_round_trip() -> None:
    assistant = ChatMessage(role="assistant", tool_calls=[
        ToolCall(id="c1", name="search", arguments={"q": "é"})])
    converted = to_openai_message(assistant)
    call = converted["tool_calls"][0]
    assert call["id"] == "c1" and call["type"] == "function"
    assert json.loads(call["function"]["arguments"]) == {"q": "é"}
    assert isinstance(call["function"]["arguments"], str)
    tool = to_openai_message(ChatMessage(role="tool", content="r", tool_call_id="c1", name="search"))
    assert tool == {"role": "tool", "tool_call_id": "c1", "content": "r", "name": "search"}
    assert to_openai_message(ChatMessage(role="user", content="u")) == {"role": "user", "content": "u"}
    assert to_openai_tool(ToolSpec(name="t"))["function"]["name"] == "t"


def test_key_is_read_from_secret_store_on_every_call(tmp_path: Path) -> None:
    auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth.append(request.headers["Authorization"])
        return completion({"content": "ok"})

    provider, store = make(tmp_path, handler)
    asyncio.run(provider.chat(user()))
    store.set("test.api_key", "second-key-value")
    asyncio.run(provider.chat(user()))
    assert auth == ["Bearer sk-stored-key-0001", "Bearer second-key-value"]


def test_missing_key_is_not_configured_and_sends_nothing(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return completion({"content": "ok"})

    provider, _ = make(tmp_path, handler, key=None)
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(provider.chat(user()))
    assert info.value.reason == "not_configured" and calls == []


@pytest.mark.parametrize("status,body,reason,unavailable", [
    (401, "{}", "auth", True), (403, "{}", "auth", True), (402, "{}", "usage_limit", True),
    (429, "{}", "rate_limit", True), (429, "quota PerDay exceeded", "usage_limit", True),
    (400, "{}", "invalid_request", False), (404, "{}", "invalid_request", False),
    (500, "{}", "server_error", True), (529, "{}", "rate_limit", True),
])
def test_http_status_mapping(tmp_path: Path, status: int, body: str, reason: str,
                             unavailable: bool) -> None:
    provider, _ = make(tmp_path, lambda r: httpx.Response(status, text=body))
    expected = ProviderUnavailable if unavailable else ProviderRequestError
    with pytest.raises(expected) as info:
        asyncio.run(provider.chat(user()))
    assert type(info.value) is expected and info.value.reason == reason


def test_retry_after_from_header_and_gemini_body(tmp_path: Path) -> None:
    provider, _ = make(tmp_path, lambda r: httpx.Response(429, headers={"Retry-After": "7"}, text="{}"))
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(provider.chat(user()))
    assert info.value.retry_after == 7.0
    body = '{"error": {"status": "RESOURCE_EXHAUSTED", "details": [{"retryDelay": "30s"}]}}'
    provider, _ = make(tmp_path, lambda r: httpx.Response(429, text=body))
    with pytest.raises(ProviderUnavailable) as info2:
        asyncio.run(provider.chat(user()))
    assert info2.value.retry_after == 30.0


def test_errors_never_contain_key_or_body_text(tmp_path: Path) -> None:
    key = "sk-" + "a" * 24
    body = {"error": {"code": "bad_thing", "message": "private user words"}}
    provider, _ = make(tmp_path, lambda r: httpx.Response(400, json=body), key=key)
    with pytest.raises(ProviderRequestError) as info:
        asyncio.run(provider.chat(user()))
    text = str(info.value)
    assert key not in text and "private user words" not in text
    assert "bad_thing" in text and "HTTP 400" in text


def test_bad_response_and_bad_tool_arguments(tmp_path: Path) -> None:
    provider, _ = make(tmp_path, lambda r: httpx.Response(200, text="not json"))
    with pytest.raises(ProviderRequestError) as info:
        asyncio.run(provider.chat(user()))
    assert info.value.reason == "bad_response"
    bad = completion({"content": "", "tool_calls": [
        {"id": "c", "function": {"name": "t", "arguments": "{not json"}}]})
    provider, _ = make(tmp_path, lambda r: bad)
    with pytest.raises(ProviderRequestError) as info2:
        asyncio.run(provider.chat(user()))
    assert info2.value.reason == "bad_response"


def test_timeout_and_network_errors(tmp_path: Path) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def network(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    provider, _ = make(tmp_path, timeout)
    with pytest.raises(ProviderUnavailable) as info:
        asyncio.run(provider.chat(user()))
    assert info.value.reason == "timeout"
    provider, _ = make(tmp_path, network)
    with pytest.raises(ProviderUnavailable) as info2:
        asyncio.run(provider.chat(user()))
    assert info2.value.reason == "network"


def test_legacy_complete_still_works() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer k"
        return completion({"content": "legacy"})

    provider = OpenAICompatibleProvider(BASE, "k", transport=httpx.MockTransport(handler))
    response = asyncio.run(provider.complete(ModelRequest(
        messages=[{"role": "user", "content": "x"}], model="m")))
    assert response.text == "legacy" and response.provider == "openai_compatible"
    assert asyncio.run(provider.ping()) is True


def test_check_uses_models_endpoint_without_tokens(tmp_path: Path) -> None:
    paths: list[str] = []
    status_code = [200]

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(status_code[0], json={"data": []})

    provider, _ = make(tmp_path, handler)
    assert asyncio.run(provider.check()).ok is True
    status_code[0] = 401
    assert asyncio.run(provider.check()).ok is False
    assert paths == ["/v1/models", "/v1/models"]
    assert not any("chat/completions" in p for p in paths)
