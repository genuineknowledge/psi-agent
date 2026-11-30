"""README examples must work when a reader copies them.

The hook example is run inside a real ``SessionAgent`` turn against a loopback mock
model, which is stronger than ``test_readme_hook_examples`` (that one only calls the
coroutines): a block that compiles and returns a string but never reaches the model
would pass there and fail here.
"""

from __future__ import annotations

import json
import re
import socket
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web

from psi_agent.session.agent import SessionAgent

REPO = Path(__file__).resolve().parents[1]
READMES = ("README.md", "README_en.md")
_SELECTOR = "async def turn_context_builder"

# The label each README's example prints before the time. Both contain no marker
# that could appear in the user message, so a hit in the request tail is the hook.
_CLOCK_LABEL = {"README.md": "当前时间\uff1a", "README_en.md": "Current time: "}


async def _hook_example(filename: str) -> str:
    text = await anyio.Path(REPO / filename).read_text(encoding="utf-8")
    blocks = [block for block in re.findall(r"```python\n(.*?)```", text, re.S) if _SELECTOR in block]
    assert len(blocks) == 1, f"{filename}: expected exactly one hook example, found {len(blocks)}"
    return blocks[0]


@pytest.mark.anyio
@pytest.mark.parametrize("filename", READMES)
async def test_turn_context_builder_example_runs_in_a_turn(filename: str, tmp_path: Path) -> None:
    workspace = anyio.Path(tmp_path) / "ws"
    await (workspace / "systems").mkdir(parents=True)
    await (workspace / "systems" / "system.py").write_text(await _hook_example(filename), encoding="utf-8")

    bodies: list[dict[str, Any]] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        chunk = {
            "id": "t",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "t",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        }
        await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    try:
        await web.SockSite(runner, sock).start()
        agent = await SessionAgent.create(
            ai_socket=f"http://127.0.0.1:{sock.getsockname()[1]}",
            workspace_path=Path(workspace),
            appdata_root=str(tmp_path / "appdata"),
        )
        async for _ in agent.run({"role": "user", "content": "hello readme"}):
            pass
    finally:
        with anyio.CancelScope(shield=True):
            await runner.cleanup()

    assert len(bodies) == 1
    messages = bodies[0]["messages"]
    system = next(m for m in messages if m["role"] == "system")
    user = messages[-1]
    assert user["role"] == "user"
    label = _CLOCK_LABEL[filename]
    assert user["content"].startswith("hello readme"), "the block must follow the message body, not precede it"
    assert label in user["content"], f"{filename}: the example's block never reached the request"
    assert user["content"].rstrip().endswith("UTC")
    # The block rides on the user message; it must not leak into the prompt prefix.
    assert label not in system["content"]


@pytest.mark.parametrize("filename", READMES)
def test_readme_does_not_quote_an_exact_line_count(filename: str) -> None:
    # An exact line count for a file that changes every week is wrong within days;
    # the README may say a file is large, not how many lines it has.
    text = (REPO / filename).read_text(encoding="utf-8")
    quoted = re.findall(r"[^\n]*agent\.py[^\n]*", text)
    offenders = [line for line in quoted if re.search(r"\d[\d,]*\s*(行|lines)\b", line)]
    assert not offenders, f"{filename} quotes an exact line count for agent.py: {offenders}"
