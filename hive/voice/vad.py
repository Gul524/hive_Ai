"""Hands-free recording: start on speech, stop after silence (pure-Python energy detector)."""

from __future__ import annotations

import array
import asyncio
import io
import math
import wave
from typing import Awaitable, Callable

RATE = 16000
CHUNK_MS = 30
CHUNK_BYTES = RATE * CHUNK_MS // 1000 * 2

ChunkSource = Callable[[], Awaitable[bytes]]


def rms(chunk: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(chunk[: len(chunk) // 2 * 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def to_wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


async def collect_utterance(read_chunk: ChunkSource, *, silence_seconds: float = 1.0,
                            max_seconds: int = 30, wait_seconds: int = 12,
                            min_threshold: float = 350.0, flush_seconds: float = 0.5,
                            min_speech_chunks: int = 8) -> bytes | None:
    """Return WAV bytes of one utterance, or None when nobody spoke within wait_seconds."""
    chunks_per_second = 1000 / CHUNK_MS
    silence_limit = int(silence_seconds * chunks_per_second)
    for _ in range(int(flush_seconds * chunks_per_second)):   # drop stale buffered audio
        await read_chunk()
    noise = [rms(await read_chunk()) for _ in range(10)]   # ~0.3 s calibration
    threshold = max(min_threshold, 2.0 * (sum(noise) / len(noise)))
    pre: list[bytes] = []
    voiced: list[bytes] = []
    quiet = loud_chunks = 0
    waited = 0
    speaking = False
    while True:
        chunk = await read_chunk()
        if not chunk:
            break
        loud = rms(chunk) >= threshold
        if not speaking:
            pre = (pre + [chunk])[-8:]
            waited += 1
            if loud:
                speaking, voiced, loud_chunks = True, list(pre), 0
            elif waited > wait_seconds * chunks_per_second:
                return None
            continue
        voiced.append(chunk)
        quiet = 0 if loud else quiet + 1
        loud_chunks += loud
        if quiet >= silence_limit or len(voiced) > max_seconds * chunks_per_second:
            if loud_chunks < min_speech_chunks:      # click or echo burst, not speech
                speaking, voiced, quiet = False, [], 0
                continue
            break
    return to_wav(b"".join(voiced)) if speaking else None


async def record_utterance(*, silence_seconds: float = 1.0, max_seconds: int = 30,
                           wait_seconds: int = 12) -> bytes | None:
    process = await asyncio.create_subprocess_exec(
        "parecord", "--raw", f"--rate={RATE}", "--channels=1", "--format=s16le",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    assert process.stdout is not None
    stdout = process.stdout

    async def read_chunk() -> bytes:
        try:
            return await stdout.readexactly(CHUNK_BYTES)
        except asyncio.IncompleteReadError:
            return b""

    try:
        return await collect_utterance(read_chunk, silence_seconds=silence_seconds,
                                       max_seconds=max_seconds, wait_seconds=wait_seconds)
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
