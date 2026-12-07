import asyncio
import array

from hive.core.models import LanguageCode
from hive.voice.session import VoiceSession
from hive.voice.speech_text import is_exit, spoken_text
from hive.voice.vad import CHUNK_BYTES, collect_utterance


def pcm(level: int) -> bytes:
    return array.array("h", [level] * (CHUNK_BYTES // 2)).tobytes()


def feed(levels):
    items = iter(levels)

    async def read():
        return pcm(next(items, 0)) if True else b""
    return read


def test_vad_returns_wav_after_speech_then_silence():
    levels = [10] * 40 + [5000] * 10 + [10] * 40
    wav = asyncio.run(collect_utterance(feed(levels), silence_seconds=0.5))
    assert wav is not None and wav.startswith(b"RIFF")


def test_vad_times_out_without_speech():
    assert asyncio.run(collect_utterance(feed([10] * 2000), wait_seconds=1)) is None


def test_spoken_text_strips_markdown_and_truncates():
    out = spoken_text("**Hi** see https://x.com `code`\n```\nbig\n```\n- item", max_chars=500)
    assert "http" not in out and "*" not in out and "big" not in out
    assert spoken_text("word. " * 200, max_chars=200).endswith("screen par hai.")


def test_exit_phrases():
    assert is_exit("Okay, goodbye") and is_exit("band karo") and not is_exit("bandar karo")


class FakePipeline:
    def __init__(self, texts):
        self.texts, self.spoken = list(texts), []

    async def transcribe(self, audio):
        return self.texts.pop(0), LanguageCode.EN

    async def speak(self, text, *, language, output):
        self.spoken.append(text)
        output.write_bytes(b"RIFF")
        return output


class FakeReply:
    text = "It is **ten** o'clock."


class FakeManager:
    def __init__(self):
        self.asked = []

    async def ask(self, text):
        self.asked.append(text)
        return FakeReply()


def test_session_round_trip_and_exit(tmp_path):
    pipe, mgr, played, lines = FakePipeline(["what time", "goodbye"]), FakeManager(), [], []

    async def record():
        return b"RIFFaudio"

    async def play(path):
        played.append(path)

    session = VoiceSession(manager=mgr, pipeline=pipe, record=record, play=play,
                           out_dir=tmp_path, say=lines.append, settle_seconds=0)
    asyncio.run(session.run())
    assert mgr.asked == ["what time"]
    assert pipe.spoken[0] == "It is ten o'clock." and len(played) == 2
    assert not list(tmp_path.iterdir())


def test_session_skips_silence_and_survives_speech_failure(tmp_path):
    pipe, mgr, lines = FakePipeline(["hello", "exit"]), FakeManager(), []
    calls = iter([None, b"a", b"b"])

    async def record():
        return next(calls)

    async def play(path):
        raise RuntimeError("no speaker")

    asyncio.run(VoiceSession(manager=mgr, pipeline=pipe, record=record, play=play,
                             out_dir=tmp_path, say=lines.append, settle_seconds=0).run())
    assert mgr.asked == ["hello"] and any("speech output failed" in l for l in lines)


def test_session_ignores_its_own_echo(tmp_path):
    pipe = FakePipeline(["what time", "it is ten o'clock", "goodbye"])
    mgr, lines = FakeManager(), []

    async def record():
        return b"a"

    async def play(path):
        return None

    asyncio.run(VoiceSession(manager=mgr, pipeline=pipe, record=record, play=play,
                             out_dir=tmp_path, say=lines.append, settle_seconds=0).run())
    assert mgr.asked == ["what time"]


def test_vad_ignores_short_click():
    levels = [10] * 30 + [5000] * 2 + [10] * 60
    assert asyncio.run(collect_utterance(feed(levels), silence_seconds=0.5, wait_seconds=1)) is None
