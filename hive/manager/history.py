"""Pure helpers for the manager's conversation window and rolling summary."""

from __future__ import annotations

from typing import Sequence

from hive.manager.prompt import SUMMARY_PREFIX
from hive.manager.store import Conversation, Turn
from hive.models.chat import ChatMessage


def select_window(turns: Sequence[Turn], *, max_turns: int, max_chars: int) -> list[Turn]:
    chosen: list[Turn] = []
    total = 0
    for turn in reversed(turns):
        if len(chosen) + 1 > max_turns or total + len(turn.content) > max_chars:
            break
        chosen.append(turn)
        total += len(turn.content)
    chosen.reverse()
    while chosen and chosen[0].role != "user":
        chosen.pop(0)
    return chosen


def needs_summary(turns: Sequence[Turn], *, max_turns: int, max_chars: int) -> bool:
    return len(turns) > max_turns or sum(len(t.content) for t in turns) > max_chars


def split_for_summary(turns: Sequence[Turn], keep: int) -> tuple[list[Turn], list[Turn]]:
    if len(turns) <= keep:
        return [], list(turns)
    cut = len(turns) - keep
    while cut < len(turns) and turns[cut].role != "user":
        cut += 1
    return list(turns[:cut]), list(turns[cut:])


def render_summary_input(previous: str, old: Sequence[Turn]) -> str:
    parts = ["Previous summary:\n" + previous] if previous else []
    lines = "\n".join(f"{'User' if t.role == 'user' else 'Hive'}: {t.content[:2000]}"
                      for t in old)
    parts.append("New part of the conversation:\n" + lines)
    return "\n\n".join(parts)


def build_messages(system_prompt: str, summary: str, window: Sequence[Turn],
                   current: str) -> list[ChatMessage]:
    messages = [ChatMessage(role="system", content=system_prompt)]
    if summary:
        messages.append(ChatMessage(role="system", content=SUMMARY_PREFIX + summary))
    messages.extend(ChatMessage(role=t.role, content=t.content) for t in window)
    messages.append(ChatMessage(role="user", content=current))
    return messages


def resumable_session(conversation: Conversation, turns: Sequence[Turn]) -> str | None:
    if not conversation.cli_session_id or not conversation.session_provider:
        return None
    last = next((t for t in reversed(turns) if t.role == "assistant"), None)
    if last is not None and last.provider != conversation.session_provider:
        return None
    return conversation.cli_session_id
