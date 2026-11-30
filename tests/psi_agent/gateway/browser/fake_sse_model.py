"""A one-reply OpenAI-style ``/chat/completions`` server for the spreadsheet replay.

Every request gets the same single ``stop`` reply, so a Session pointed at it answers
any user message with a fixed text. The text carries a ``[SEND:path]`` marker, which
the Gateway turns into a ``blob`` SSE chunk: that is how the SPA receives a file to
preview without any product hook.
"""

from __future__ import annotations

import json
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from aiohttp import web


@asynccontextmanager
async def serve_reply(content: str) -> AsyncIterator[str]:
    """Serve *content* as the model's reply; yield the base URL."""
    chunk = {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
    }

    async def handler(request: web.Request) -> web.StreamResponse:
        await request.json()
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    try:
        await runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            await web.SockSite(runner, sock).start()
        except BaseException:
            sock.close()
            raise
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        # Shielded so a cancelled test still stops the server; also covers a failed startup.
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
