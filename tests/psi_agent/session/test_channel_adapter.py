from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from typing import Any, cast

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent import _turn_receipt
from psi_agent._sockets import create_site, resolve_connector_and_endpoint
from psi_agent.session import side_effects
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.channel_adapter import ChannelAdapter
from psi_agent.session.protocol import AgentChunk, AgentError
from psi_agent.session.tool_registry import ToolRegistry
from tests._socket_dir import socket_in


class _MockResponse(web.StreamResponse):
    """Captures bytes written via ``write()``."""

    def __init__(self) -> None:
        super().__init__(status=200, reason="OK")
        self.written: list[bytes] = []

    async def write(self, data: bytes | bytearray | memoryview) -> None:
        self.written.append(bytes(data))


@pytest.mark.anyio
async def test_write_streams_agent_chunks():
    """write() consumes AgentChunk iterator and produces SSE."""

    async def chunks() -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(content="hello")
        yield AgentChunk(reasoning="think")
        yield AgentChunk(content="world")

    response = _MockResponse()
    await ChannelAdapter.write(response, chunks())

    all_bytes = b"".join(response.written)
    text = all_bytes.decode()
    assert "hello" in text
    assert "think" in text
    assert "world" in text
    assert text.endswith("data: [DONE]\n\n")


@pytest.mark.anyio
async def test_write_carries_tool_name_onto_the_wire():
    """``AgentChunk.tool_name`` must be written into the SSE delta.

    This is the only Session-to-Channel exit: a field dropped here leaves the channel without the
    structured tool name, forcing the brittle parse of reasoning text.
    """

    async def chunks() -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(reasoning="[Tool Call: chat_doc_read({})]", kind="tool_call", tool_name="chat_doc_read")

    response = _MockResponse()
    await ChannelAdapter.write(response, chunks())

    payloads = [
        json.loads(line[len("data: ") :])
        for line in b"".join(response.written).decode().splitlines()
        if line.startswith("data: ") and not line.endswith("[DONE]")
    ]
    assert [p["choices"][0]["delta"].get("tool_name") for p in payloads] == ["chat_doc_read"]


@pytest.mark.anyio
async def test_write_carries_tool_args_onto_the_wire():
    """``AgentChunk.tool_args`` must also be written into the SSE delta.

    Same exit and risk as ``tool_name`` with a worse outcome: without the arguments, downstream must parse
    ``reasoning`` text, and that regex truncates at a literal ``)]`` (``{"command": "echo )]"}`` becomes
    ``{"command": "echo``). So this uses those arguments and compares the full string.
    """
    args = '{"command": "echo )]"}'

    async def chunks() -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(
            reasoning=f"[Tool Call: bash({args})]",
            kind="tool_call",
            tool_name="bash",
            tool_args=args,
        )

    response = _MockResponse()
    await ChannelAdapter.write(response, chunks())

    payloads = [
        json.loads(line[len("data: ") :])
        for line in b"".join(response.written).decode().splitlines()
        if line.startswith("data: ") and not line.endswith("[DONE]")
    ]
    assert [p["choices"][0]["delta"].get("tool_args") for p in payloads] == [args]


@pytest.mark.anyio
async def test_write_catches_agent_error():
    """write() catches AgentError and writes error chunk."""

    async def chunks() -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(content="partial")
        raise AgentError("something failed")

    response = _MockResponse()
    await ChannelAdapter.write(response, chunks())

    all_bytes = b"".join(response.written)
    text = all_bytes.decode()
    assert "partial" in text
    assert '"finish_reason": "error"' in text
    assert "something failed" in text


@pytest.mark.anyio
async def test_write_catches_generic_exception():
    """write() catches unexpected exceptions and writes error chunk."""

    async def chunks() -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(content="partial")
        raise RuntimeError("boom")

    response = _MockResponse()
    await ChannelAdapter.write(response, chunks())

    all_bytes = b"".join(response.written)
    text = all_bytes.decode()
    assert "partial" in text
    assert '"finish_reason": "error"' in text
    assert "boom" in text


@pytest.mark.anyio
async def test_write_appends_side_effect_receipt_to_generic_error():
    """An ordinary exception must also put the turn receipt into the failure message.

    An ``AgentError`` message is built by the Session; an ordinary exception takes the ``[Session Error: ...]``
    branch and its receipt hangs on the exception object, so it is added here. Without it, a non-``AgentError``
    crash would only tell the user "something went wrong".
    """
    exc = RuntimeError("boom")
    receipt = f"{_turn_receipt.RECEIPT_HEADING}\n1) 创建文档《X》 https://docs.example.com/docx/1\n需要撤销请: 手动删除"
    setattr(exc, side_effects.RECEIPT_ATTR, receipt)

    async def chunks() -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(content="partial")
        raise exc

    response = _MockResponse()
    await ChannelAdapter.write(response, chunks())

    text = b"".join(response.written).decode()
    assert "[Session Error: boom]" in text
    assert _turn_receipt.RECEIPT_HEADING in text
    assert "https://docs.example.com/docx/1" in text
    assert text.index("boom") < text.index(_turn_receipt.RECEIPT_HEADING)


@pytest.mark.anyio
async def test_handle_request_integration_valid(sock_dir: str):
    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    async def fake_run(user_message, extra_params=None, *, response_kind=None, _result_sink=None):
        yield AgentChunk(content="hello")
        yield AgentChunk(content=" world")

    agent.run = cast(Any, fake_run)

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        all_chunks: list[dict] = []
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp,
        ):
            assert resp.status == 200
            async for raw in resp.content:
                line = raw.decode().strip()
                if line.startswith("data: ") and line[6:] != "[DONE]":
                    all_chunks.append(json.loads(line[6:]))
        contents = "".join(c["choices"][0]["delta"].get("content", "") for c in all_chunks)
        assert "hello" in contents
        assert "world" in contents
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_agent_error(sock_dir: str):
    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    async def fake_run(user_message, extra_params=None, *, response_kind=None, _result_sink=None):
        if False:
            yield
        raise AgentError("test error message")

    agent.run = cast(Any, fake_run)

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        all_chunks: list[str] = []
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp,
        ):
            async for raw in resp.content:
                line = raw.decode().strip()
                if line.startswith("data: "):
                    all_chunks.append(line[6:])
        all_text = "".join(all_chunks)
        assert "test error message" in all_text
        assert "error" in all_text.lower()
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_invalid_json(sock_dir: str):
    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post("http://localhost/chat/completions", data="not json") as resp,
        ):
            assert resp.status == 400
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_non_dict_body(sock_dir: str):
    """JSON array as body (not an object) -> 400 response."""

    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json=[1, 2, 3],
            ) as resp,
        ):
            assert resp.status == 400
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_empty_messages(sock_dir: str):
    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"messages": [], "stream": True},
            ) as resp,
        ):
            assert resp.status == 400
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_generic_exception(sock_dir: str):
    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    async def fake_run(user_message, extra_params=None, *, response_kind=None, _result_sink=None):
        if False:
            yield
        raise RuntimeError("boom")

    agent.run = cast(Any, fake_run)

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        all_chunks: list[str] = []
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp,
        ):
            async for raw in resp.content:
                line = raw.decode().strip()
                if line.startswith("data: "):
                    all_chunks.append(line[6:])
        all_text = "".join(all_chunks)
        assert "Session Error" in all_text
        assert "boom" in all_text
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_messages_not_list(sock_dir: str):
    """messages field is not a list → 400."""

    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"messages": "not_a_list", "stream": True},
            ) as resp,
        ):
            assert resp.status == 400
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_request_integration_message_not_dict(sock_dir: str):
    """Last message is not a dict → coerced to user message, should not crash."""

    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

    async def fake_run(user_message, extra_params=None, *, response_kind=None, _result_sink=None):
        # Verify coercion: 42 → {"role": "user", "content": "42"}
        assert user_message == {"role": "user", "content": "42"}
        yield AgentChunk(content="ok")

    agent.run = cast(Any, fake_run)

    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    socket_path = socket_in(sock_dir, "s.sock")
    site = create_site(runner, socket_path)
    await site.start()
    try:
        await anyio.sleep(0.1)
        connector, _ = resolve_connector_and_endpoint(socket_path)
        timeout = ClientTimeout(total=5)
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"messages": [42], "stream": True},
            ) as resp,
        ):
            assert resp.status == 200
    finally:
        await runner.cleanup()
