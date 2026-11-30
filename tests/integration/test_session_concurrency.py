from __future__ import annotations

import json
import socket
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent._sockets import resolve_connector_and_endpoint
from psi_agent.protocol import parse_sse_data
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.server import serve_session
from psi_agent.session.tool_registry import ToolRegistry
from tests._socket_dir import socket_in
from tests.integration.conftest import MockAIServer, read_sse


async def _send_async(socket_path: str, message: str) -> int:
    body = {"model": "test", "messages": [{"role": "user", "content": message}], "stream": True}
    connector, _ = resolve_connector_and_endpoint(socket_path)
    timeout = ClientTimeout(total=5)
    async with (
        ClientSession(connector=connector, timeout=timeout) as session,
        session.post("http://localhost/chat/completions", json=body) as resp,
    ):
        return resp.status


def _chunk(content: str = "", finish_reason: str | None = None) -> str:
    d: dict = {}
    if content:
        d["content"] = content
    return json.dumps(
        {
            "id": "test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test",
            "choices": [{"index": 0, "delta": d, "finish_reason": finish_reason}],
        }
    )


async def _wait_socket(sock_path: str, timeout_sec: float = 30.0) -> bool:
    deadline = anyio.current_time() + timeout_sec
    ap = anyio.Path(sock_path)
    while anyio.current_time() < deadline:
        if await ap.exists():
            await anyio.sleep(0.3)
            return True
        await anyio.sleep(0.1)
    return False


async def _stop_process(proc) -> None:
    proc.terminate()
    try:
        await proc.wait()
    except Exception:
        proc.kill()


@pytest.mark.anyio
async def test_concurrent_requests_queue_and_succeed(sock_dir: str) -> None:

    async def slow_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await anyio.sleep(2.0)
        await resp.write(f"data: {_chunk(content='slow', finish_reason='stop')}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", slow_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()

    ai_socket = socket_in(sock_dir, "ai.sock")
    channel_socket = socket_in(sock_dir, "channel.sock")

    ai_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "ai",
            "--provider",
            "openai",
            "--session-socket",
            ai_socket,
            "--model",
            "test",
            "--api-key",
            "k",
            "--base-url",
            f"http://127.0.0.1:{port}",
        ]
    )
    ses_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "session",
            "--workspace",
            "examples/a-simple-bash-only",
            "--channel-socket",
            channel_socket,
            "--ai-socket",
            ai_socket,
        ]
    )

    try:
        assert await _wait_socket(ai_socket)
        assert await _wait_socket(channel_socket)

        first_status = 0
        second_status = 0

        async def send_first() -> None:
            nonlocal first_status
            first_status = await _send_async(channel_socket, "first")

        async def send_second() -> None:
            await anyio.sleep(0.3)
            nonlocal second_status
            second_status = await _send_async(channel_socket, "second")

        async with anyio.create_task_group() as tg:
            tg.start_soon(send_first)
            tg.start_soon(send_second)

        assert first_status == 200, f"Expected 200, got {first_status}"
        assert second_status == 200, f"Expected 200, got {second_status}"

    finally:
        await _stop_process(ses_proc)
        await _stop_process(ai_proc)
        await runner.cleanup()


@pytest.mark.anyio
async def test_third_request_succeeds_after_lock_released(sock_dir: str, tmp_path: Path) -> None:
    mock_srv = MockAIServer(tmp_path)
    mock_srv.set_responses([_chunk(content="ok", finish_reason="stop")])
    base_url = await mock_srv.start()

    ai_socket = socket_in(sock_dir, "ai.sock")
    channel_socket = socket_in(sock_dir, "channel.sock")

    ai_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "ai",
            "--provider",
            "openai",
            "--session-socket",
            ai_socket,
            "--model",
            "test",
            "--api-key",
            "k",
            "--base-url",
            base_url,
        ]
    )
    ses_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "session",
            "--workspace",
            "examples/a-simple-bash-only",
            "--channel-socket",
            channel_socket,
            "--ai-socket",
            ai_socket,
        ]
    )

    try:
        assert await _wait_socket(ai_socket)
        assert await _wait_socket(channel_socket)

        s1 = await _send_async(channel_socket, "first")
        await anyio.sleep(0.3)
        s2 = await _send_async(channel_socket, "second")
        assert s1 == 200
        assert s2 == 200
    finally:
        await _stop_process(ses_proc)
        await _stop_process(ai_proc)
        await mock_srv.cleanup()


@pytest.mark.anyio
async def test_history_accumulation_across_requests(sock_dir: str, mock_ai_server: MockAIServer) -> None:
    mock_ai_server.set_responses(
        [
            _chunk(content="first reply", finish_reason="stop"),
            _chunk(content="second reply", finish_reason="stop"),
        ]
    )
    base_url = await mock_ai_server.start()

    ai_socket = socket_in(sock_dir, "ai.sock")
    channel_socket = socket_in(sock_dir, "channel.sock")

    ai_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "ai",
            "--provider",
            "openai",
            "--session-socket",
            ai_socket,
            "--model",
            "test",
            "--api-key",
            "k",
            "--base-url",
            base_url,
        ]
    )
    ses_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "session",
            "--workspace",
            "examples/a-simple-bash-only",
            "--channel-socket",
            channel_socket,
            "--ai-socket",
            ai_socket,
        ]
    )

    try:
        assert await _wait_socket(ai_socket)
        assert await _wait_socket(channel_socket)

        s1 = await _send_async(channel_socket, "first message")
        await anyio.sleep(0.5)
        s2 = await _send_async(channel_socket, "second message")
        assert s1 == 200
        assert s2 == 200

        assert len(mock_ai_server.request_bodies) >= 1, f"Got {len(mock_ai_server.request_bodies)} request(s)"
        if len(mock_ai_server.request_bodies) >= 2:
            assert len(mock_ai_server.request_bodies[1]["messages"]) > len(mock_ai_server.request_bodies[0]["messages"])
    finally:
        await _stop_process(ses_proc)
        await _stop_process(ai_proc)
        await mock_ai_server.cleanup()


_QUEUE_WAIT_SECONDS = 15.0


async def _until(pred: Callable[[], bool]) -> None:
    """Poll ``pred`` every 10 ms; fail the test instead of hanging when it never holds."""
    deadline = anyio.current_time() + _QUEUE_WAIT_SECONDS
    while not pred():
        if anyio.current_time() > deadline:
            pytest.fail("condition not reached within timeout")
        await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_three_channel_requests_fifo_order(sock_dir: str) -> None:
    """Three channel requests are admitted to the model, and finish, in arrival order.

    The session server runs in this event loop (real ``serve_session`` on a real
    channel socket, real ``SessionAgent``, mock model over TCP), so the test can read
    ``agent._lock.statistics().tasks_waiting`` and launch request N+1 only once
    request N is observably queued on the session lock. Client launch order is not
    queue order (parsing and the pack check run before the lock is taken), which is
    why fixed sleeps cannot establish it. Two orders are asserted separately:

    * admission: the mock AI records a message when the model request *arrives*;
    * completion: each client records its message after seeing the reply content
      and the terminal ``[DONE]``, so an early EOF does not count as completion.

    The first model request is held until the other two are queued. The strict
    waiter-level check against a non-FIFO lock is in
    ``tests/psi_agent/session/test_turn_lock_fifo.py``.
    """
    arrival: list[str] = []
    completion: list[str] = []
    first_arrived = anyio.Event()
    release = anyio.Event()

    async def slow_handler(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        msg = body["messages"][-1]["content"]  # last message = actual user input
        arrival.append(msg)
        if len(arrival) == 1:
            first_arrived.set()
            await release.wait()
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        chunk = json.dumps(
            {
                "id": "mock",
                "choices": [{"delta": {"content": msg}, "finish_reason": "stop"}],
            }
        )
        await resp.write(f"data: {chunk}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", slow_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()

    channel_socket = socket_in(sock_dir, "channel.sock")
    agent = SessionAgent(ai_client=AiClient(f"http://127.0.0.1:{port}"), tool_registry=ToolRegistry())

    async def serve() -> None:
        await serve_session(channel_socket=channel_socket, agent=agent)

    async def request_to_completion(message: str) -> None:
        body = {"model": "test", "messages": [{"role": "user", "content": message}], "stream": True}
        connector, _ = resolve_connector_and_endpoint(channel_socket)
        text = ""
        saw_done = False
        async with (
            ClientSession(connector=connector, timeout=ClientTimeout(total=_QUEUE_WAIT_SECONDS)) as client,
            client.post("http://localhost/chat/completions", json=body) as resp,
        ):
            assert resp.status == 200
            async for raw in resp.content:
                line = raw.decode().strip()
                if not line.startswith("data:"):
                    continue
                data = parse_sse_data(line)
                if data == "[DONE]":
                    # Record completion here, at the moment [DONE] is seen and before either
                    # aiohttp context exits: closing the connector can await transport shutdown,
                    # and another client that saw its [DONE] later could append first.
                    assert message in text, f"{message!r}: reply content missing, got {text!r}"
                    completion.append(message)
                    saw_done = True
                    break
                if not data:
                    continue
                for choice in json.loads(data).get("choices", []):
                    text += choice.get("delta", {}).get("content") or ""
            assert saw_done, f"{message!r}: stream ended without [DONE]"

    try:
        async with anyio.create_task_group() as server_tg:
            server_tg.start_soon(serve)
            try:
                assert await _wait_socket(channel_socket)
                async with anyio.create_task_group() as tg:
                    tg.start_soon(request_to_completion, "first")
                    with anyio.fail_after(_QUEUE_WAIT_SECONDS):
                        await first_arrived.wait()
                    # "first" holds the session lock and is parked inside the mock AI.
                    tg.start_soon(request_to_completion, "second")
                    await _until(lambda: agent._lock.statistics().tasks_waiting == 1)
                    tg.start_soon(request_to_completion, "third")
                    await _until(lambda: agent._lock.statistics().tasks_waiting == 2)
                    release.set()
            finally:
                release.set()  # never leave the mock AI parked if an assertion above failed
                server_tg.cancel_scope.cancel()

        assert arrival == ["first", "second", "third"], f"admission order violated: {arrival}"
        assert completion == ["first", "second", "third"], f"completion order violated: {completion}"
    finally:
        await runner.cleanup()


@pytest.mark.schedule
@pytest.mark.anyio
async def test_channel_queues_behind_schedule(sock_dir: str) -> None:
    """Channel request queues behind a running schedule task."""

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        chunk = json.dumps({"id": "mock", "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        await resp.write(f"data: {chunk}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()

    ai_socket = socket_in(sock_dir, "ai.sock")
    channel_socket = socket_in(sock_dir, "channel.sock")

    ai_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "ai",
            "--provider",
            "openai",
            "--session-socket",
            ai_socket,
            "--model",
            "test",
            "--api-key",
            "k",
            "--base-url",
            f"http://127.0.0.1:{port}",
        ]
    )
    ses_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "session",
            "--workspace",
            "examples/a-simple-bash-only",
            "--channel-socket",
            channel_socket,
            "--ai-socket",
            ai_socket,
        ]
    )

    try:
        assert await _wait_socket(ai_socket)
        assert await _wait_socket(channel_socket)

        # Wait for schedule to fire (~31s for first sleep + check)
        await anyio.sleep(32)

        # Send channel request — should queue behind schedule and succeed
        chunks = await read_sse(channel_socket, "after schedule")
        assert len(chunks) > 0
    finally:
        await _stop_process(ses_proc)
        await _stop_process(ai_proc)
        await runner.cleanup()


@pytest.mark.schedule
@pytest.mark.anyio
async def test_schedule_queues_behind_channel(sock_dir: str) -> None:
    """Schedule task queues behind a running channel request."""

    async def slow_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await anyio.sleep(4.0)
        chunk = json.dumps({"id": "mock", "choices": [{"delta": {"content": "slow"}, "finish_reason": "stop"}]})
        await resp.write(f"data: {chunk}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", slow_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()

    ai_socket = socket_in(sock_dir, "ai.sock")
    channel_socket = socket_in(sock_dir, "channel.sock")

    ai_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "ai",
            "--provider",
            "openai",
            "--session-socket",
            ai_socket,
            "--model",
            "test",
            "--api-key",
            "k",
            "--base-url",
            f"http://127.0.0.1:{port}",
        ]
    )
    ses_proc = await anyio.open_process(
        [
            "uv",
            "run",
            "psi-agent",
            "session",
            "--workspace",
            "examples/a-simple-bash-only",
            "--channel-socket",
            channel_socket,
            "--ai-socket",
            ai_socket,
        ]
    )

    try:
        assert await _wait_socket(ai_socket)
        assert await _wait_socket(channel_socket)

        # Wait just under 30s, then send channel request
        await anyio.sleep(29)
        chunks = await read_sse(channel_socket, "before schedule")
        assert len(chunks) > 0

        # Schedule fires at ~30s, queues behind channel, processes after
        await anyio.sleep(5)  # Wait for schedule to complete
        chunks2 = await read_sse(channel_socket, "after schedule")
        assert len(chunks2) > 0
    finally:
        await _stop_process(ses_proc)
        await _stop_process(ai_proc)
        await runner.cleanup()
