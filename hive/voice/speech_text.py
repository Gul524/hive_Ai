"""Turn a manager reply into short plain text that is pleasant to hear."""

from __future__ import annotations

import re

MORE_ON_SCREEN = " Baqi tafseel screen par hai."


def spoken_text(text: str, *, max_chars: int = 500) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"[*_#>|~]+", " ", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return (cut[: end + 1] if end > 100 else cut.rsplit(" ", 1)[0]) + MORE_ON_SCREEN


EXIT_PHRASES = ("exit", "quit", "goodbye", "good bye", "stop listening", "band karo",
                "bas karo", "khuda hafiz", "allah hafiz", "alvida")


def is_exit(text: str) -> bool:
    lowered = re.sub(r"[^a-z ]", "", text.lower()).strip()
    return any(lowered == p or lowered.startswith(p + " ") or lowered.endswith(" " + p)
               for p in EXIT_PHRASES)
