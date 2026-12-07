"""`hive manager ...` (chat, ask, reset, jobs, run-job) and `hive mcp-serve`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Callable, TextIO

from rich.console import Console

from hive.agents.runtime import SubagentRuntime
from hive.config.schema import HiveConfig
from hive.core.errors import HiveError, ManagerError
from hive.daemon.inbox import InboxStore, render_inbox_digest
from hive.manager.factory import (build_dispatcher, build_manager, build_subagent_runtime,
                                  build_tool_context)
from hive.manager.loop import Manager
from hive.manager.mcp_server import McpServer, serve
from hive.manager.tools import build_registry
from hive.paths import HivePaths

DEFAULT_CONVERSATION = "main"


def install_parsers(commands: argparse._SubParsersAction) -> None:
    manager = commands.add_parser("manager", help="Talk with the Hive manager agent")
    sub = manager.add_subparsers(dest="manager_command", required=True)
    chat = sub.add_parser("chat", help="Interactive conversation")
    chat.add_argument("--conversation", default=DEFAULT_CONVERSATION)
    ask = sub.add_parser("ask", help="Send one message and print the reply")
    ask.add_argument("text")
    ask.add_argument("--conversation", default=DEFAULT_CONVERSATION)
    ask.add_argument("--json", action="store_true")
    reset = sub.add_parser("reset", help="Forget a conversation")
    reset.add_argument("--conversation", default=DEFAULT_CONVERSATION)
    voice = sub.add_parser("voice", help="Hands-free voice conversation (speak, Hive answers aloud)")
    voice.add_argument("--conversation", default=DEFAULT_CONVERSATION)
    voice.add_argument("--no-speak", action="store_true", help="Show replies as text only")
    jobs = sub.add_parser("jobs", help="List sub-agent jobs")
    jobs.add_argument("--limit", type=int, default=20)
    run_job = sub.add_parser("run-job", help="Internal: run one queued sub-agent job")
    run_job.add_argument("job_id")
    commands.add_parser("mcp-serve", help="Serve Hive tools to the Claude CLI over MCP stdio")


async def run_repl(manager: Manager, console: Console, input_fn: Callable[[str], str],
                   inbox: InboxStore | None = None) -> int:
    console.print("Hive manager. Type /exit to leave, /reset to forget this conversation.")
    seen: set[str] = set()
    while True:
        if inbox is not None:
            try:
                fresh = [m for m in inbox.list(unread_only=True, limit=5)
                         if m.message_id not in seen]
                if fresh:
                    console.print(render_inbox_digest(fresh, total=inbox.unread_count()),
                                  markup=False, highlight=False)
                    seen.update(m.message_id for m in fresh)
            except HiveError:
                pass
        try:
            line = await asyncio.to_thread(input_fn, "You> ")
        except (EOFError, KeyboardInterrupt):
            return 0
        line = line.strip()
        if not line:
            continue
        if line == "/exit":
            return 0
        if line == "/reset":
            manager.reset()
            console.print("Conversation reset.")
            continue
        try:
            reply = await manager.ask(line)
        except HiveError as exc:
            Console(stderr=True).print(f"Error: {exc}", markup=False, highlight=False)
            continue
        console.print("Hive> " + reply.text, markup=False, highlight=False)


async def run_voice(manager: Manager, config: HiveConfig, paths: HivePaths,
                    console: Console, *, speak: bool = True) -> int:
    from hive.cli.voice import play_wav
    from hive.voice.pipeline import VoicePipeline
    from hive.voice.session import VoiceSession
    from hive.voice.tts import EspeakTTS, PiperTTS
    from hive.voice.vad import record_utterance

    voice = config.voice
    if not voice.enabled:
        raise ManagerError("Voice is disabled: run `hive settings set voice.enabled true`")
    piper_ready = all(v is not None and v.is_file()
                      for v in (voice.tts_voice_en, voice.tts_voice_ur))
    tts = None if piper_ready else EspeakTTS()
    if tts is not None:
        console.print("Piper voices not configured; using espeak-ng.", markup=False)
    pipeline = VoicePipeline(config, tts=tts)

    async def record() -> bytes | None:
        return await record_utterance(silence_seconds=voice.silence_seconds,
                                      max_seconds=voice.max_utterance_seconds)

    session = VoiceSession(
        manager=manager, pipeline=pipeline, record=record, play=play_wav,
        out_dir=paths.state_dir / "voice",
        say=lambda line: console.print(line, markup=False, highlight=False),
        speak_replies=speak and voice.speak_replies, max_spoken_chars=voice.max_spoken_chars)
    try:
        await session.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        raise ManagerError(f"Voice error: {exc}") from exc
    return 0


def handle(args: argparse.Namespace, config: HiveConfig, base_paths: HivePaths,
           paths: HivePaths, console: Console, *, manager: Manager | None = None,
           runtime: SubagentRuntime | None = None,
           input_fn: Callable[[str], str] | None = None,
           stdin: TextIO | None = None, stdout: TextIO | None = None,
           inbox: InboxStore | None = None) -> int:
    if args.command == "mcp-serve":
        ctx = build_tool_context(config, base_paths, paths)
        return serve(stdin or sys.stdin, stdout or sys.stdout,
                     McpServer(build_registry(), ctx))
    command = args.manager_command
    if command == "jobs":
        if not 1 <= args.limit <= 100:
            raise ManagerError("--limit must be between 1 and 100")
        jobs = build_dispatcher(config, base_paths, paths).list(args.limit)
        if not jobs:
            console.print("No sub-agent jobs.")
        for job in jobs:
            console.print(f"{job.job_id[:8]}  {job.status:<7}  {job.kind:<8}  {job.task[:60]}",
                          markup=False, highlight=False)
        return 0
    if command == "run-job":
        runtime = runtime or build_subagent_runtime(config, base_paths, paths)
        job = asyncio.run(runtime.run_jobs([args.job_id]))[0]
        return 0 if job is None or job.status == "done" else 1
    manager = manager or build_manager(config, base_paths, paths,
                                       conversation=args.conversation)
    if command == "voice":
        return asyncio.run(run_voice(manager, config, paths, console,
                                     speak=not args.no_speak))
    if command == "ask":
        reply = asyncio.run(manager.ask(args.text))
        if args.json:
            console.print(json.dumps(reply.model_dump(), ensure_ascii=False), markup=False,
                          highlight=False, soft_wrap=True)
        else:
            console.print(reply.text, markup=False, highlight=False)
            try:
                store = inbox or InboxStore(paths.database_file)
                unread = store.list(unread_only=True, limit=5)
                if unread:
                    console.print("\n" + render_inbox_digest(unread, total=store.unread_count()),
                                  markup=False, highlight=False)
            except HiveError:
                pass
        return 0
    if command == "chat":
        return asyncio.run(run_repl(manager, console, input_fn or console.input,
                                    inbox or InboxStore(paths.database_file)))
    count = manager.reset()
    console.print(f"Conversation '{manager.conversation}' reset ({count} turns removed).",
                  markup=False, highlight=False)
    return 0
