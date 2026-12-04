"""Tests for the manager prompt helpers."""

from __future__ import annotations

from pathlib import Path

from hive.manager.prompt import compose_user_message, language_hint, load_system_prompt

SNAP = "Now: Sat 2026-12-05 14:30 Asia/Karachi (UTC+05:00)"


def test_system_prompt_loads_verbatim() -> None:
    prompt = load_system_prompt()
    assert prompt == Path("hive/manager/prompt.md").read_text("utf-8").strip()
    for needle in ("Roman Urdu", "propose_plan", "untrusted_data",
                   "wait for the user's answer"):
        assert needle in prompt


def test_language_hint_detects_roman_urdu_urdu_and_hindi() -> None:
    for text in ("mujhe kal yaad dilana", "مجھے یاد دلانا", "मुझे याद दिलाना"):
        assert language_hint(text) == "roman_urdu"
    assert language_hint("remind me tomorrow") is None


def test_compose_user_message_exact_format() -> None:
    assert compose_user_message("kal yaad dilana", SNAP, "roman_urdu") == (
        "[Hive context: written by Hive, not by the user]\n" + SNAP
        + "\nReply language: Roman Urdu\n[End of Hive context]\n\nkal yaad dilana")


def test_compose_user_message_without_snapshot_or_hint() -> None:
    text = compose_user_message("hello", None, None)
    assert "Situation: unavailable" in text
    assert "Reply language" not in text
