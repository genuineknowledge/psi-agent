from __future__ import annotations

import json
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

import pytest
from aiohttp import web

from psi_agent import Agent, McpServer, Model, Tool, ToolPermissions, tool


def _chunk(delta: dict[str, Any], finish: str | None = None) -> str:
    return json.dumps(
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
    )


def _tool_call(name: str, arguments: dict[str, Any]) -> list[str]:
    call = {
        "index": 0,
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    return [_chunk({"role": "assistant", "tool_calls": [call]}), _chunk({}, "tool_calls")]


def _answer(text: str) -> list[str]:
    return [_chunk({"role": "assistant", "content": text}), _chunk({}, "stop")]


class Upstream:
    """OpenAI-compatible server that replies to each request with the next scripted response."""

    def __init__(self) -> None:
        self.replies: list[list[str]] = []
        self.requests: list[dict[str, Any]] = []
        self.base_url = ""

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(await request.json())
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for line in self.replies.pop(0):
            await resp.write(f"data: {line}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp


@pytest.fixture
async def upstream() -> AsyncIterator[Upstream]:
    server = Upstream()
    app = web.Application()
    app.router.add_post("/chat/completions", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()
    server.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    try:
        yield server
    finally:
        await runner.cleanup()


@tool
async def add(a: int, b: int) -> str:
    """Add two integers.

    Args:
        a: First number.
        b: Second number.
    """
    return str(a + b)


def _model(upstream: Upstream) -> Model:
    return Model(model="m", provider="openai", api_key="k", base_url=upstream.base_url)


def test_tool_builds_its_schema_at_definition() -> None:
    assert isinstance(add, Tool)
    assert add.name == "add"
    assert add.definition.description == "Add two integers."
    assert add.definition.parameters["required"] == ["a", "b"]
    assert add.definition.parameters["properties"]["a"] == {"type": "integer", "description": "First number."}


def test_tool_accepts_overrides_and_constraints() -> None:
    @tool(name="lookup", description="Look a word up.")
    async def find(word: Annotated[str, {"maxLength": 20}]) -> str:
        return word

    assert find.name == "lookup"
    assert find.definition.description == "Look a word up."
    assert find.definition.parameters["properties"]["word"]["maxLength"] == 20


def test_tool_rejects_a_sync_function() -> None:
    def sync(x: int) -> str:
        return str(x)

    untyped: Any = sync
    with pytest.raises(TypeError, match="async"):
        tool(untyped)


def test_tool_rejects_an_unsupported_annotation() -> None:
    async def bad(x: dict[str, int]) -> str:
        return ""

    with pytest.raises(TypeError, match="Unsupported"):
        tool(bad)


def test_agent_rejects_duplicate_tool_names() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        Agent("m", tools=[add, add])


def test_agent_rejects_a_sync_hook() -> None:
    class Hooks:
        def turn_context_builder(self) -> str:
            return ""

    with pytest.raises(TypeError, match="must be async"):
        Agent("m", hooks=Hooks())


async def test_run_calls_the_tool_and_returns_the_answer(upstream: Upstream) -> None:
    upstream.replies = [_tool_call("add", {"a": 2, "b": 3}), _answer("2 + 3 = 5")]
    async with Agent(_model(upstream), tools=[add], system_prompt="Use tools.") as agent:
        result = await agent.run("What is 2 + 3?")

    assert result.output == "2 + 3 = 5"
    first, second = upstream.requests
    assert first["messages"][0] == {"role": "system", "content": "Use tools."}
    assert [t["function"]["name"] for t in first["tools"]] == ["add"]
    tool_rows = [m for m in second["messages"] if m["role"] == "tool"]
    assert [m["content"] for m in tool_rows] == ["5"]


async def test_history_carries_across_turns(upstream: Upstream) -> None:
    upstream.replies = [_answer("Hi."), _answer("You said hello.")]
    async with Agent(_model(upstream)) as agent:
        await agent.run("hello")
        await agent.run("what did I say?")

    contents = [m["content"] for m in upstream.requests[1]["messages"] if m["role"] in ("user", "assistant")]
    assert contents[:2] == ["hello", "Hi."]
    assert [m["role"] for m in agent.messages if m["role"] != "system"] == ["user", "assistant", "user", "assistant"]


async def test_run_stream_yields_content_chunks(upstream: Upstream) -> None:
    upstream.replies = [[_chunk({"role": "assistant", "content": "a"}), _chunk({"content": "b"}), _chunk({}, "stop")]]
    async with Agent(_model(upstream)) as agent:
        parts = [c.content async for c in agent.run_stream("x") if c.content]

    assert "".join(parts) == "ab"


async def test_hooks_run_around_the_turn(upstream: Upstream) -> None:
    seen: list[str] = []

    class Hooks:
        async def turn_context_builder(self) -> str:
            return "CTX"

        async def system_after_turn(self, user: dict[str, Any], assistant: dict[str, Any]) -> None:
            seen.append(assistant["content"])

    upstream.replies = [_answer("done")]
    async with Agent(_model(upstream), hooks=Hooks()) as agent:
        await agent.run("go")

    assert seen == ["done"]
    assert "CTX" in json.dumps(upstream.requests[0]["messages"])


async def test_history_path_persists_the_conversation(upstream: Upstream, tmp_path: Path) -> None:
    path = tmp_path / "chat.jsonl"
    upstream.replies = [_answer("saved")]
    async with Agent(_model(upstream), history_path=path) as agent:
        await agent.run("keep this")

    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [r["content"] for r in rows if r["role"] in ("user", "assistant")] == ["keep this", "saved"]


async def test_run_starts_the_agent_without_a_context_manager(upstream: Upstream) -> None:
    upstream.replies = [_answer("ok")]
    agent = Agent(_model(upstream))
    try:
        assert (await agent.run("hi")).output == "ok"
    finally:
        await agent.close()


async def test_permissions_ask_the_approver_before_the_tool_runs(upstream: Upstream) -> None:
    asked: list[str] = []

    async def approver(name: str, args: dict[str, Any]) -> bool:
        asked.append(name)
        return False

    upstream.replies = [_tool_call("add", {"a": 1, "b": 1}), _answer("not allowed")]
    permissions = ToolPermissions.parse("add=ask", approver=approver)
    async with Agent(_model(upstream), tools=[add], permissions=permissions) as agent:
        await agent.run("1 + 1?")

    assert asked == ["add"]
    (row,) = [m for m in upstream.requests[1]["messages"] if m["role"] == "tool"]
    assert "declined" in row["content"]


NOTES_SERVER = Path(__file__).resolve().parents[2] / "examples" / "mcp-server" / "notes_server.py"


async def test_mcp_server_tools_reach_the_model(upstream: Upstream) -> None:
    server = McpServer(name="notes", command=(sys.executable, str(NOTES_SERVER)))
    upstream.replies = [_tool_call("notes_add_note", {"title": "t", "body": "b"}), _answer("saved")]
    async with Agent(_model(upstream), mcp_servers=[server]) as agent:
        await agent.run("save t")

    first, second = upstream.requests
    assert "notes_add_note" in [t["function"]["name"] for t in first["tools"]]
    (row,) = [m for m in second["messages"] if m["role"] == "tool"]
    assert row["content"] == "saved 't'"
