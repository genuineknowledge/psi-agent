from __future__ import annotations

import json
import socket as _s
from collections.abc import AsyncGenerator
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent._sockets import create_site, resolve_connector_and_endpoint
from psi_agent.session.agent import AgentRun, SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.protocol import AgentChunk
from psi_agent.session.server import serve_session
from psi_agent.session.tool_registry import ToolRegistry
from tests._socket_dir import socket_in


class _FailingSessionAgent(SessionAgent):
    """SessionAgent that raises an exception mid-stream."""

    async def run(
        self,
        user_message: dict[str, Any],
        extra_params: dict[str, Any] | None = None,
        *,
        response_kind: str | None = None,
        _result_sink: AgentRun | None = None,
    ) -> AsyncGenerator[AgentChunk]:
        yield AgentChunk(content="partial")
        raise RuntimeError("boom")


@pytest.mark.anyio
async def test_handle_invalid_json_body(sock_dir: str) -> None:
    """When request body is not valid JSON, return 400."""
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
async def test_handle_empty_messages(sock_dir: str) -> None:
    """When messages list is empty, return 400."""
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
                json={"model": "test", "messages": [], "stream": True},
            ) as resp,
        ):
            assert resp.status == 400
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handle_non_user_role_coercion(sock_dir: str) -> None:
    """When last message is not user role, it should work without crashing."""

    async def ai_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        chunk = json.dumps({"id": "t", "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        await resp.write(f"data: {chunk}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    ai_app = web.Application()
    ai_app.router.add_post("/chat/completions", ai_handler)
    ai_runner = web.AppRunner(ai_app)
    await ai_runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    ai_site = web.SockSite(ai_runner, sock)
    await ai_site.start()

    try:
        agent = SessionAgent(ai_client=AiClient(f"http://127.0.0.1:{port}"), tool_registry=ToolRegistry())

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
                    json={"model": "test", "messages": [{"role": "assistant", "content": "ignored"}], "stream": True},
                ) as resp,
            ):
                assert resp.status == 200
        finally:
            await runner.cleanup()
    finally:
        await ai_runner.cleanup()


@pytest.mark.anyio
async def test_agent_run_success_flow(sock_dir: str) -> None:
    """When agent runs successfully, response is streamed correctly."""

    async def ai_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        chunk = json.dumps({"id": "t", "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        await resp.write(f"data: {chunk}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    ai_app = web.Application()
    ai_app.router.add_post("/chat/completions", ai_handler)
    ai_runner = web.AppRunner(ai_app)
    await ai_runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    ai_site = web.SockSite(ai_runner, sock)
    await ai_site.start()

    try:
        agent = SessionAgent(ai_client=AiClient(f"http://127.0.0.1:{port}"), tool_registry=ToolRegistry())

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
                    json={"model": "test", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                ) as resp,
            ):
                assert resp.status == 200
        finally:
            await runner.cleanup()
    finally:
        await ai_runner.cleanup()


@pytest.mark.anyio
async def test_agent_run_raises_produces_error_chunk(sock_dir: str) -> None:
    """When agent.run() raises mid-stream, the server catches it and sends error chunk."""
    agent = _FailingSessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())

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
        all_chunks: list[str] = []
        async with (
            ClientSession(connector=connector, timeout=timeout) as s,
            s.post(
                "http://localhost/chat/completions",
                json={"model": "test", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp,
        ):
            assert resp.status == 200
            async for raw in resp.content:
                line = raw.decode().strip()
                if line.startswith("data: "):
                    all_chunks.append(line[6:])
        all_text = "".join(all_chunks)
        assert "Session Error" in all_text, f"Expected error chunk, got: {all_text[:300]}"
        assert "boom" in all_text.lower(), f"Expected 'boom' in error, got: {all_text[:300]}"
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_serve_session_app_accepts_large_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session server app must lift aiohttp's 1 MiB default so big contexts aren't rejected."""
    captured: dict[str, web.Application] = {}

    class _Site:
        async def start(self) -> None:
            pass

    def _capture_site(runner: web.AppRunner, addr: str) -> _Site:
        captured["app"] = runner.app
        raise RuntimeError("stop after capture")  # abort before sleep_forever

    monkeypatch.setattr("psi_agent.session.server.create_site", _capture_site)

    agent = SessionAgent(ai_client=AiClient("http://nonexistent/v1"), tool_registry=ToolRegistry())
    with pytest.raises(RuntimeError, match="stop after capture"):
        await serve_session(channel_socket="/tmp/ignored.sock", agent=agent)
    # 100 MiB, matching the gateway and AI-forwarder apps — well above aiohttp's 1 MiB default.
    assert captured["app"]._client_max_size == 100 * 1024 * 1024
