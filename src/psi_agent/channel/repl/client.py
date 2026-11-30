from __future__ import annotations

import json
from contextlib import aclosing

from aiohttp import ClientConnectorError
from loguru import logger
from prompt_toolkit.shortcuts import PromptSession
from rich.console import Console
from rich.panel import Panel

from psi_agent.channel._core import ChannelCore
from psi_agent.channel._types import ReasoningChunk, TextChunk
from psi_agent.protocol import REASONING_KIND_APPROVAL


async def _ask(core: ChannelCore, prompt_session: PromptSession, console: Console, chunk: ReasoningChunk) -> None:
    request = json.loads(chunk.tool_args or "{}")
    args = json.dumps(request.get("args", {}), ensure_ascii=False)
    console.print(f"\n[yellow]Allow {request.get('tool')}({args})? [y/N][/yellow] ", end="")
    answer = await prompt_session.prompt_async("", multiline=False)
    await core.answer_approval(request["id"], answer.strip().lower() in ("y", "yes"))


async def run_repl(*, session_socket: str) -> None:
    console = Console(highlight=False)
    logger.info(f"Connecting to session at {session_socket}")

    prompt_session = PromptSession(multiline=True)

    try:
        async with ChannelCore(session_socket, interval=0.0) as core:
            logger.info("Connected to session. Enter for newline, Alt+Enter to send (Ctrl+D to exit).")
            console.print(Panel.fit("psi-agent REPL — Enter newline, Alt+Enter send"))
            console.print("[dim]Ctrl+D to exit[/dim]\n")

            while True:
                try:
                    user_input = await prompt_session.prompt_async("> ", prompt_continuation=". ")
                except (EOFError, KeyboardInterrupt):
                    console.print("\nGoodbye!")
                    break

                if not user_input.strip():
                    continue

                console.print()
                try:
                    async with aclosing(core.post([TextChunk(user_input)], approvals=True)) as stream:
                        async for chunk in stream:
                            if isinstance(chunk, ReasoningChunk) and chunk.kind == REASONING_KIND_APPROVAL:
                                await _ask(core, prompt_session, console, chunk)
                            elif isinstance(chunk, ReasoningChunk):
                                console.print(chunk.text, end="", style="dim")
                            elif isinstance(chunk, TextChunk):
                                console.print(chunk.text, end="")
                except Exception as e:
                    logger.error(f"REPL error: {e!r}")
                    console.print(f"\n[red]Error: {e}[/red]")
                console.print("\n")

    except ClientConnectorError as e:
        console.print(f"[red]Connection error: {e}[/red]")
        raise
    except Exception as e:
        logger.exception("Unexpected REPL error")
        console.print(f"[red]Unexpected error: {e}[/red]")
        raise
