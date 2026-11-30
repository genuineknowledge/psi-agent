#!/usr/bin/env python3
"""Standalone mock model: ``POST /chat/completions`` replies with fixed SSE text.

Usage:
    fake_openai_sse.py --socket PATH [--text shim-ok]

Listens on the Unix socket PATH and answers every ``POST /chat/completions``
with one content chunk (``--text``, default ``shim-ok``), a ``stop`` chunk and
``[DONE]``. It keeps no state and never looks at the request body.

Interface kept stable on purpose: other tests launch this file as a subprocess
with ``--socket``. Do not rename the flag or change the default text.
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import suppress

import anyio
from aiohttp import web

DEFAULT_TEXT = "shim-ok"


def _frame(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n"


def make_app(text: str) -> web.Application:
    async def handler(request: web.Request) -> web.StreamResponse:
        await request.read()
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        content = {"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}
        stop = {"index": 0, "delta": {}, "finish_reason": "stop"}
        base = {"id": "fake-1", "object": "chat.completion.chunk", "created": 0, "model": "fake"}
        await resp.write(_frame({**base, "choices": [content]}))
        await resp.write(_frame({**base, "choices": [stop]}))
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    return app


async def serve(socket_path: str, text: str) -> None:
    runner = web.AppRunner(make_app(text))
    await runner.setup()
    try:
        await web.UnixSite(runner, socket_path).start()
        await anyio.sleep_forever()
    finally:
        with anyio.CancelScope(shield=True):
            await runner.cleanup()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, help="Unix socket path to listen on")
    parser.add_argument("--text", default=DEFAULT_TEXT, help="fixed reply text")
    args = parser.parse_args(argv)
    with suppress(KeyboardInterrupt):
        anyio.run(serve, args.socket, args.text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
