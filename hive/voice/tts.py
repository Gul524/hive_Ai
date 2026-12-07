from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import sys
import tempfile
from pathlib import Path

from hive.core.models import LanguageCode


class TextToSpeech(ABC):
    @abstractmethod
    async def synthesize(self, text: str, *, language: str) -> bytes: ...


class PiperTTS(TextToSpeech):
    def __init__(self, *, english_voice: Path | None, urdu_voice: Path | None,
                 binary: str | None = None, timeout_seconds: int = 60):
        self.english_voice = english_voice
        self.urdu_voice = urdu_voice
        self.binary = binary
        self.timeout_seconds = timeout_seconds

    async def synthesize(self, text: str, *, language: str) -> bytes:
        voice = self.urdu_voice if language == LanguageCode.UR_ROMAN else self.english_voice
        if voice is None or not voice.is_file():
            raise FileNotFoundError(f"Piper voice model is not configured for {language}")
        if not text.strip() or len(text) > 5000:
            raise ValueError("TTS text must contain 1 to 5000 characters")
        command = ([self.binary] if self.binary else [sys.executable, "-m", "piper"])
        with tempfile.TemporaryDirectory(prefix="hive-tts-") as temp_dir:
            output_path = Path(temp_dir) / "speech.wav"
            process = await asyncio.create_subprocess_exec(
                *command, "--model", str(voice.resolve()), "--output_file", str(output_path),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
            )
            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(text.encode("utf-8")), self.timeout_seconds)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                process.kill()
                await process.communicate()
                raise
            audio = output_path.read_bytes() if output_path.exists() else b""
            if process.returncode or not audio.startswith(b"RIFF"):
                raise RuntimeError(f"Piper synthesis failed: {stderr.decode(errors='replace')[:400]}")
            return audio


class EspeakTTS(TextToSpeech):
    """Fallback voice when no Piper model is configured (robotic but always available)."""

    def __init__(self, *, binary: str = "espeak-ng", timeout_seconds: int = 30):
        self.binary = binary
        self.timeout_seconds = timeout_seconds

    async def synthesize(self, text: str, *, language: str) -> bytes:
        if not text.strip() or len(text) > 5000:
            raise ValueError("TTS text must contain 1 to 5000 characters")
        voice = "ur" if language == LanguageCode.UR_ROMAN else "en-us"
        process = await asyncio.create_subprocess_exec(
            self.binary, "-v", voice, "--stdout", "--", text,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            audio, stderr = await asyncio.wait_for(process.communicate(), self.timeout_seconds)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            process.kill()
            await process.communicate()
            raise
        if process.returncode or not audio.startswith(b"RIFF"):
            raise RuntimeError(f"espeak-ng failed: {stderr.decode(errors='replace')[:300]}")
        return audio
