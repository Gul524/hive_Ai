"""OpenAI-compatible HTTP provider: legacy `ModelProvider` API plus tool-calling `ChatProvider`."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping

import httpx

from hive.core.errors import (ProviderError, ProviderRequestError, ProviderUnavailable)
from hive.models.chat import (ChatMessage, ChatProvider, ChatRequest, ChatResult, ProviderStatus,
                              ToolCall, ToolSpec, Usage)
from hive.models.provider import ModelProvider, ModelRequest, ModelResponse
from hive.settings.secrets import SecretStore

RETRY_DELAY_BODY = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"')
PER_DAY = re.compile(r"per\s?day", re.I)
UNAVAILABLE_REASONS = {"auth", "usage_limit", "rate_limit", "server_error"}


def to_openai_message(message: ChatMessage) -> dict[str, Any]:
    if message.role == "tool":
        data: dict[str, Any] = {"role": "tool", "tool_call_id": message.tool_call_id,
                                "content": message.content}
        if message.name:
            data["name"] = message.name
        return data
    data = {"role": message.role, "content": message.content}
    if message.tool_calls:
        data["tool_calls"] = [
            {"id": call.id, "type": "function",
             "function": {"name": call.name,
                          "arguments": json.dumps(call.arguments, ensure_ascii=False)}}
            for call in message.tool_calls]
    return data


def to_openai_tool(tool: ToolSpec) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": tool.name, "description": tool.description, "parameters": tool.parameters}}


def parse_tool_calls(raw: Any, provider: str) -> list[ToolCall]:
    if not raw:
        return []
    try:
        calls: list[ToolCall] = []
        for index, item in enumerate(raw):
            function = item["function"]
            args = function.get("arguments")
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
            calls.append(ToolCall(id=item.get("id") or f"call_{index}",
                                  name=function["name"], arguments=args))
        return calls
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProviderRequestError(provider, "bad_response",
                                   "invalid tool call from model") from None


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
        if isinstance(body, list) and body:
            body = body[0]
        error = body.get("error") if isinstance(body, dict) else None
    except ValueError:
        return None
    if not isinstance(error, dict):
        return None
    for key in ("code", "status", "type"):
        if isinstance(error.get(key), str) and error[key]:
            return error[key][:60]
    return None


def _retry_after(response: httpx.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if header is not None:
        try:
            return float(header)
        except ValueError:
            pass
    match = RETRY_DELAY_BODY.search(response.text)
    return float(match.group(1)) if match else None


def error_from_response(response: httpx.Response, provider: str, *, now: float) -> ProviderError:
    status = response.status_code
    if status in (401, 403):
        reason = "auth"
    elif status == 402:
        reason = "usage_limit"
    elif status == 429:
        reason = "usage_limit" if PER_DAY.search(response.text) else "rate_limit"
    elif status == 529:
        reason = "rate_limit"
    elif 500 <= status <= 599:
        reason = "server_error"
    else:
        reason = "invalid_request"
    message = f"HTTP {status}"
    code = _error_code(response)
    if code:
        message += f" ({code})"
    if status == 404:
        message += " (check the model name and base URL)"
    retry = _retry_after(response)
    cls = ProviderUnavailable if reason in UNAVAILABLE_REASONS else ProviderRequestError
    return cls(provider, reason, message, retry_after=retry)


class OpenAICompatibleProvider(ModelProvider, ChatProvider):
    kind = "openai_compatible"
    supports_tools = True

    def __init__(self, base_url: str, api_key: str | None = None, *, timeout: float = 120,
                 name: str = "openai_compatible", model: str | None = None,
                 secret_store: SecretStore | None = None, secret_name: str | None = None,
                 extra_headers: Mapping[str, str] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.name = name
        self.model = model
        self.secret_store = secret_store
        self.secret_name = secret_name
        self.extra_headers = dict(extra_headers or {})
        self.transport = transport

    def _api_key(self) -> str:
        key = self.api_key
        if key is None and self.secret_store is not None and self.secret_name:
            key = self.secret_store.get(self.secret_name)
        if not key:
            raise ProviderUnavailable(
                self.name, "not_configured",
                f"No API key stored. Run: hive settings secret set {self.secret_name}")
        return key

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key()}", **self.extra_headers}

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self.transport)

    async def ping(self) -> bool:
        try:
            async with self._client(5) as client:
                response = await client.get(f"{self.base_url}/models", headers=self._headers())
                return response.is_success
        except (httpx.HTTPError, ProviderError):
            return False

    async def complete(self, request: ModelRequest) -> ModelResponse:
        async with self._client(self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json={"model": request.model, "messages": request.messages,
                      "temperature": request.temperature, "max_tokens": request.max_tokens},
            )
            response.raise_for_status()
            data = response.json()
            return ModelResponse(text=data["choices"][0]["message"]["content"],
                                 model=data.get("model", request.model), provider="openai_compatible")

    async def chat(self, request: ChatRequest) -> ChatResult:
        name = self.name
        model = request.model or self.model
        if model is None:
            raise ProviderUnavailable(name, "not_configured", "No model configured")
        headers = self._headers()
        body: dict[str, Any] = {
            "model": model, "messages": [to_openai_message(m) for m in request.messages],
            "temperature": request.temperature, "max_tokens": request.max_tokens}
        if request.tools:
            body["tools"] = [to_openai_tool(t) for t in request.tools]
            body["tool_choice"] = "auto"
        try:
            async with self._client(self.timeout) as client:
                response = await client.post(f"{self.base_url}/chat/completions",
                                             headers=headers, json=body)
        except httpx.TimeoutException:
            raise ProviderUnavailable(name, "timeout", "request timed out") from None
        except httpx.TransportError as exc:
            raise ProviderUnavailable(
                name, "network", f"network error ({type(exc).__name__})") from None
        if not response.is_success:
            raise error_from_response(response, name, now=time.time())
        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            content = message.get("content")
            usage_raw = data.get("usage") or {}
            usage = Usage(input_tokens=usage_raw.get("prompt_tokens") or 0,
                          output_tokens=usage_raw.get("completion_tokens") or 0)
            finish = choice.get("finish_reason")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ProviderRequestError(name, "bad_response", "unexpected response shape") from None
        if content is None:
            text = ""
        elif isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(p.get("text", "") for p in content
                           if isinstance(p, dict) and p.get("type") == "text"
                           and isinstance(p.get("text"), str))
        else:
            raise ProviderRequestError(name, "bad_response", "unexpected response shape")
        tool_calls = parse_tool_calls(message.get("tool_calls"), name)
        try:
            return ChatResult(text=text, tool_calls=tool_calls, usage=usage, provider=name,
                              model=data.get("model", model),
                              finish_reason=finish if isinstance(finish, str) else None)
        except ValueError:
            raise ProviderRequestError(name, "bad_response", "unexpected response shape") from None

    async def check(self) -> ProviderStatus:
        def status(ok: bool, detail: str) -> ProviderStatus:
            return ProviderStatus(name=self.name, kind=self.kind, ok=ok, detail=detail)

        try:
            headers = self._headers()
        except ProviderUnavailable as exc:
            return status(False, str(exc).removeprefix(f"{self.name}: "))
        try:
            async with self._client(10) as client:
                response = await client.get(f"{self.base_url}/models", headers=headers)
        except httpx.HTTPError as exc:
            return status(False, f"network error ({type(exc).__name__})")
        if response.is_success:
            return status(True, f"reachable, model {self.model}")
        if response.status_code in (401, 403):
            return status(False, f"API key rejected (HTTP {response.status_code})")
        return status(False, f"HTTP {response.status_code}")
