"""Project overview for the manager: what Hive is, what is done, in progress and left."""

from __future__ import annotations

from pathlib import Path

import hive
from hive.manager.registry import ToolResult, fail

MAX_CHARS = 7000
SECTIONS = ("## 1. Overall status", "## 2. Discussion points", "## 4. New goal")


def tracking_file() -> Path:
    return Path(hive.__file__).resolve().parent.parent / "docs" / "TRACKING.md"


def pick_sections(text: str) -> str:
    """Keep the status, discussion and work-item sections; drop history and housekeeping."""
    parts = text.split("\n## ")
    head = parts[0].split("\n---")[0]
    keep = [p for p in parts[1:] if any(("## " + p).startswith(s) for s in SECTIONS)]
    return (head + "\n\n" + "\n\n".join("## " + p.strip() for p in keep)).strip()


def project_overview(path: Path | None = None) -> ToolResult:
    file = path or tracking_file()
    try:
        text = file.read_text(encoding="utf-8")
    except OSError:
        return fail("not_found", "The project tracking file is not available on this install")
    body = pick_sections(text)[:MAX_CHARS]
    return {"ok": True, "overview": body,
            "note": "Legend: ✅ done and tested, 🟡 code done, live check pending, ⚠️ partial, "
                    "⬜ not started. Summarize it for the user in their language."}
