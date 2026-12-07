"""Hands-free voice conversation with the manager: listen, think, speak, repeat."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Awaitable, Callable, Protocol

from hive.core.errors import HiveError
from hive.core.models import LanguageCode, new_id
from hive.voice.speech_text import is_exit, spoken_text

logger = logging.getLogger("hive.voice")

Recorder = Callable[[], Awaitable[bytes | None]]
Player = Callable[[Path], Awaitable[None]]


class Transcriber(Protocol):
    async def transcribe(self, audio: bytes) -> tuple[str, LanguageCode]: ...
    async def speak(self, text: str, *, language: LanguageCode, output: Path) -> Path: ...


class Asker(Protocol):
    async def ask(self, text: str): ...


class VoiceSession:
    def __init__(self, *, manager: Asker, pipeline: Transcriber, record: Recorder,
                 play: Player, out_dir: Path, say: Callable[[str], None],
                 speak_replies: bool = True, max_spoken_chars: int = 500,
                 settle_seconds: float = 0.6) -> None:
        self.manager, self.pipeline = manager, pipeline
        self.record, self.play = record, play
        self.out_dir, self.say = out_dir, say
        self.speak_replies, self.max_spoken_chars = speak_replies, max_spoken_chars
        self.settle_seconds = settle_seconds
        self._last_spoken: set[str] = set()

    def _is_echo(self, text: str) -> bool:
        """True when the heard words are (almost) all words Hive just said itself."""
        words = re.findall(r"\w+", text.lower())
        if len(words) < 3 or not self._last_spoken:
            return False
        return sum(w in self._last_spoken for w in words) / len(words) >= 0.8

    async def _speak(self, text: str, language: LanguageCode) -> None:
        if not self.speak_replies or not text:
            return
        output = self.out_dir / f"{new_id()}.wav"
        self._last_spoken = set(re.findall(r"\w+", text.lower()))
        try:
            await self.pipeline.speak(text, language=language, output=output)
            await self.play(output)
            await asyncio.sleep(self.settle_seconds)   # let the room echo die out
        except Exception as exc:   # voice output must never kill the conversation
            logger.warning("voice_speak_failed", extra={"details": {"error": type(exc).__name__}})
            self.say(f"(speech output failed: {type(exc).__name__})")
        finally:
            output.unlink(missing_ok=True)

    async def turn(self) -> bool:
        """One listen/answer cycle. Returns False when the user asked to stop."""
        self.say("Listening...")
        audio = await self.record()
        if audio is None:
            return True
        text, language = await self.pipeline.transcribe(audio)
        if not text.strip():
            return True
        if self._is_echo(text):
            return True
        self.say(f"You> {text}")
        if is_exit(text):
            await self._speak("Khuda hafiz.", LanguageCode.UR_ROMAN)
            return False
        try:
            reply = await self.manager.ask(text)
        except HiveError as exc:
            self.say(f"Error: {exc}")
            await self._speak("Mujhe masla aa gaya hai, screen dekhiye.", LanguageCode.UR_ROMAN)
            return True
        self.say(f"Hive> {reply.text}")
        await self._speak(spoken_text(reply.text, max_chars=self.max_spoken_chars), language)
        return True

    async def run(self) -> None:
        self.say("Voice mode. Bolein; 'band karo' ya 'goodbye' kehne par band hoga. Ctrl+C bhi chalega.")
        while await self.turn():
            pass
