"""A scripted OpenAI-style ``/chat/completions`` server for browser replays.

Each request gets the
next scripted response (the last one repeats), and every request body is recorded
so a test can assert **no model request happened** during some window.
"""

from __future__ import annotations

import json
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
from aiohttp import web


def tool_calls_chunk(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": f"call_{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for index, (name, args) in enumerate(calls)
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def error_chunk() -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
    }


def stop_chunk(content: str) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
    }


class FakeModel:
    """Base URL plus the bodies of every request the model server has received.

    ``hold`` maps a request index to an event: that request is received (and
    recorded) but its reply is withheld until the event is set. That is how a test
    makes the model go silent mid-turn, then lets it answer later.
    """

    def __init__(self, base_url: str, hold: dict[int, anyio.Event]) -> None:
        self.base_url = base_url
        self.requests: list[dict[str, Any]] = []
        self.hold = hold
        self._arrived: dict[int, anyio.Event] = {}

    def arrival(self, index: int) -> anyio.Event:
        """Set once the request with this 0-based index has reached the server."""
        return self._arrived.setdefault(index, anyio.Event())


@asynccontextmanager
async def serve_fake_model(
    responses: list[dict[str, Any]],
    *,
    hold: dict[int, anyio.Event] | None = None,
) -> AsyncIterator[FakeModel]:
    model = FakeModel("", hold or {})

    async def handler(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        model.requests.append(body)
        model.arrival(len(model.requests) - 1).set()
        index = min(len(model.requests) - 1, len(responses) - 1)
        gate = model.hold.get(len(model.requests) - 1)
        if gate is not None:
            await gate.wait()
        response = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(f"data: {json.dumps(responses[index])}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    model.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    await web.SockSite(runner, sock).start()
    try:
        yield model
    finally:
        await runner.cleanup()
