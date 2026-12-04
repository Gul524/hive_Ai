"""The manager loop: one user message in, one reply out, tools executed through the registry."""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel

from hive.config.schema import HiveConfig
from hive.core.errors import AllProvidersFailed, HiveError, ManagerError, ProviderError
from hive.manager.history import (build_messages, needs_summary, render_summary_input,
                                  resumable_session, select_window, split_for_summary)
from hive.manager.prompt import SUMMARY_SYSTEM_PROMPT, compose_user_message, language_hint
from hive.manager.registry import ToolContext, ToolRegistry, fail, wrap_tool_result
from hive.manager.store import ConversationStore, check_name
from hive.models.chat import ChatMessage, ChatRequest, ChatResult
from hive.models.pool import ProviderPool

MAX_CALLS_PER_STEP = 8
MAX_MESSAGE_CHARS = 8000
STOPPED_TEXT = ("I stopped after {n} tool steps without a final answer. "
                "Tell me how you want to continue.")

logger = logging.getLogger("hive.manager")


class ManagerReply(BaseModel):
    text: str
    provider: str
    conversation: str
    steps: int                      # number of pool.chat calls in this turn (excl. summary)
    tools_used: list[str]           # tool names executed by Hive (API path), in order
    asked_user: bool
    finish_reason: Literal["reply", "ask_user", "max_steps"]


class Manager:
    def __init__(self, *, pool: ProviderPool, registry: ToolRegistry, ctx: ToolContext,
                 store: ConversationStore, config: HiveConfig, system_prompt: str,
                 conversation: str = "main") -> None:
        self.pool = pool
        self.registry = registry
        self.ctx = ctx
        self.store = store
        self.config = config
        self.system_prompt = system_prompt
        self._conversation = check_name(conversation)

    @property
    def conversation(self) -> str:
        return self._conversation

    def reset(self) -> int:
        return self.store.reset(self._conversation)

    def _run_tools(self, result: ChatResult, messages: list[ChatMessage],
                   tools_used: list[str]) -> dict[str, Any] | None:
        asked: dict[str, Any] | None = None
        for index, call in enumerate(result.tool_calls):
            if index >= MAX_CALLS_PER_STEP:
                out = fail("too_many_calls", f"At most {MAX_CALLS_PER_STEP} tool calls per step")
            else:
                out = self.registry.call(call.name, call.arguments, self.ctx)
                tools_used.append(call.name)
            messages.append(ChatMessage(role="tool", tool_call_id=call.id, name=call.name,
                                        content=wrap_tool_result(call.name, out)))
            if call.name == "ask_user" and out.get("ok") and out.get("status") == "asked":
                asked = out
        return asked

    async def ask(self, text: str) -> ManagerReply:
        cfg = self.config.manager
        name = self._conversation
        text = text.strip()
        if not text:
            raise ManagerError("Message is empty")
        if len(text) > MAX_MESSAGE_CHARS:
            raise ManagerError("Message is longer than 8000 characters")
        conv = self.store.get(name)
        turns = self.store.turns_after(name, conv.summary_upto)
        window = select_window(turns, max_turns=cfg.history_max_turns,
                               max_chars=cfg.history_max_chars)
        session_id = resumable_session(conv, turns)
        if session_id is not None:
            session_provider = self.pool.provider(conv.session_provider or "")
            if session_provider is None or session_provider.kind != "claude_cli":
                session_id = None
        try:
            snap: str | None = self.ctx.snapshot()
        except HiveError:
            snap = None
        current = compose_user_message(text, snap, language_hint(text))
        messages = build_messages(self.system_prompt, conv.summary, window, current)
        request = ChatRequest(messages=messages, tools=self.registry.specs(), private=cfg.private,
                              max_tokens=cfg.max_reply_tokens, session_id=session_id)
        steps = 0
        sticky: str | None = None
        tools_used: list[str] = []
        retried = False
        finish: Literal["reply", "ask_user", "max_steps"] = "reply"
        asked_user = False
        while True:
            try:
                result = await self.pool.chat(request, only=sticky)
            except AllProvidersFailed as exc:
                if (steps == 0 and request.session_id and not retried
                        and any(reason == "session_not_found" for _, reason in exc.attempts)):
                    self.store.set_session(name, None, None)
                    request = request.model_copy(update={"session_id": None})
                    retried = True
                    continue
                raise
            steps += 1
            if not result.tool_calls:
                final_text = result.text
                break
            sticky = result.provider
            messages.append(ChatMessage(role="assistant", content=result.text,
                                        tool_calls=result.tool_calls))
            asked = self._run_tools(result, messages, tools_used)
            if asked is not None:
                lead = result.text.strip()
                final_text = (lead + "\n\n" if lead else "") + asked["question"]
                if asked["options"]:
                    final_text += "\n" + "\n".join(
                        f"{i}. {o}" for i, o in enumerate(asked["options"], 1))
                finish, asked_user = "ask_user", True
                break
            if steps >= cfg.max_tool_steps:
                final_text = result.text.strip() or STOPPED_TEXT.format(n=steps)
                finish = "max_steps"
                break
            request = request.model_copy(update={"messages": list(messages),
                                                 "session_id": None})
        self.store.add_exchange(name, text, final_text, provider=result.provider)
        self._update_session(conv.session_provider, result)
        await self._maybe_summarize()
        logger.info("manager_turn", extra={"details": {
            "provider": result.provider, "steps": steps, "tools": len(tools_used),
            "finish": finish}})
        return ManagerReply(text=final_text, provider=result.provider, conversation=name,
                            steps=steps, tools_used=tools_used, asked_user=asked_user,
                            finish_reason=finish)

    def _update_session(self, previous_provider: str | None, result: ChatResult) -> None:
        name = self._conversation
        provider = self.pool.provider(result.provider)
        is_cli = provider is not None and provider.kind == "claude_cli"
        if is_cli and result.session_id:
            self.store.set_session(name, result.session_id, result.provider)
        elif not is_cli:
            self.store.set_session(name, None, None)
        error = self.pool.last_errors.get(previous_provider) if previous_provider else None
        if (error is not None and error.reason == "session_not_found"
                and result.provider != previous_provider):
            self.store.set_session(name, None, None)

    async def _maybe_summarize(self) -> None:
        cfg = self.config.manager
        name = self._conversation
        try:
            conv = self.store.get(name)
            turns = self.store.turns_after(name, conv.summary_upto)
            if not needs_summary(turns, max_turns=cfg.history_max_turns,
                                 max_chars=cfg.history_max_chars):
                return
            old, _ = split_for_summary(turns, cfg.history_keep_turns)
            if not old:
                return
            request = ChatRequest(
                messages=[ChatMessage(role="system", content=SUMMARY_SYSTEM_PROMPT),
                          ChatMessage(role="user",
                                      content=render_summary_input(conv.summary, old))],
                private=cfg.private, max_tokens=800, temperature=0.2)
            result = await self.pool.chat(request, order=self.config.subagents.provider_order)
            self.store.set_summary(name, result.text.strip(), old[-1].turn_id)
        except ProviderError as exc:
            logger.warning("manager_summary_failed", extra={"details": {"reason": exc.reason}})
        except HiveError as exc:
            logger.warning("manager_summary_failed",
                           extra={"details": {"reason": type(exc).__name__}})
