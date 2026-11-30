from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import anyio
import anyio.lowlevel
import pytest
from aiohttp import web
from loguru import logger

from psi_agent._sockets import create_site
from psi_agent.channel._core import ChannelCore, _stream_interrupted_notice
from psi_agent.channel._errors import ChannelError
from psi_agent.channel._types import FileChunk, ReasoningChunk, TextChunk
from tests._socket_dir import socket_in


def test_buffer_key_round_trips_tool_name():
    """``tool_name`` must survive the ``(kind, text)`` tuple of ``StreamBuffer``.

    The buffer keys on a single string, so the tool name is encoded into the key and restored by
    ``_to_chunk``. The two functions are a pair: changing one side silently drops the name or
    mistakes it for the kind.

    Pure-function checks, kept apart from the unix-socket cases, which always fail on Windows.
    """
    key = ChannelCore._buffer_key("tool_call", "chat_doc_read")
    chunk = ChannelCore._to_chunk(key, "[Tool Call: chat_doc_read({})]")
    assert isinstance(chunk, ReasoningChunk)
    assert chunk.kind == "tool_call"
    assert chunk.tool_name == "chat_doc_read"


def test_buffer_key_separates_two_tools():
    """Two different tools must not share a bucket, or concurrent calls merge into one status line."""
    assert ChannelCore._buffer_key("tool_call", "read") != ChannelCore._buffer_key("tool_call", "bash")


def test_to_chunk_tolerates_stream_without_tool_name():
    """An old stream without ``tool_name`` keeps working and yields ``tool_name`` None."""
    chunk = ChannelCore._to_chunk("reasoning:thinking", "hmm")
    assert isinstance(chunk, ReasoningChunk)
    assert chunk.kind == "thinking"
    assert chunk.tool_name is None
    assert ChannelCore._to_chunk("text", "hi") == TextChunk("hi")


def test_buffer_key_round_trips_tool_args_containing_the_closing_bracket_pair():
    """``tool_args`` travels through the key with the name and survives a ``)]`` inside the arguments.

    ``)]`` is deliberate: a consumer that extracts arguments from the text with
    ``\\[Tool Call: name\\((.*?)\\)\\]`` stops at the first ``)]`` inside the arguments, leaving
    ``{"command": "echo``. Carrying the field avoids that truncation.
    """
    args = '{"command": "echo )]"}'
    key = ChannelCore._buffer_key("tool_call", "bash", args)
    chunk = ChannelCore._to_chunk(key, f"[Tool Call: bash({args})]")
    assert isinstance(chunk, ReasoningChunk)
    assert chunk.kind == "tool_call"
    assert chunk.tool_name == "bash"
    assert chunk.tool_args == args


def test_buffer_key_separates_same_tool_with_different_args():
    """The same tool with different arguments also gets its own bucket, or an argument set is lost."""
    a = ChannelCore._buffer_key("tool_call", "bash", '{"command": "ls"}')
    b = ChannelCore._buffer_key("tool_call", "bash", '{"command": "pwd"}')
    assert a != b


def test_to_chunk_tolerates_stream_with_name_but_no_args():
    """A stream with a name but no arguments (such as ``tool_result``) restores with ``tool_args`` None."""
    chunk = ChannelCore._to_chunk(ChannelCore._buffer_key("tool_result", "bash"), "[Tool Result: ok]")
    assert isinstance(chunk, ReasoningChunk)
    assert chunk.kind == "tool_result"
    assert chunk.tool_name == "bash"
    assert chunk.tool_args is None


@pytest.mark.anyio
async def test_channel_core_connect_unix(sock_dir: str):
    """Core can connect to a Unix socket server."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.Response:
        return web.Response(status=400)

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path) as core:
        assert core._session is not None
        assert core._endpoint == "http://localhost/chat/completions"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_converts_file_chunk_to_recv_marker(sock_dir: str):
    """FileChunk becomes [RECV:path] in the POST body."""
    sock_path = socket_in(sock_dir, "session.sock")
    received_body = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal received_body
        received_body = await request.json()
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path) as core:
        chunks = []
        async for chunk in core.post([FileChunk("/home/user/file.txt"), TextChunk("hello")]):
            chunks.append(chunk)

    expected_content = "[RECV:/home/user/file.txt]\nhello"
    assert received_body["messages"][0]["content"] == expected_content
    assert isinstance(chunks[0], TextChunk)
    assert chunks[0].text == "ok"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_sse_buffering_merges_within_interval(sock_dir: str):
    """SSE chunks within interval are merged into one TextChunk."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"hello "}}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"world"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=10.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert isinstance(chunks[0], TextChunk)
    assert chunks[0].text == "hello world"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_sse_interval_split(sock_dir: str):
    """SSE chunks arriving after interval expiry yield separate TextChunks."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n')
        # A normal Session always ends with [DONE]; without it the stream counts as cut off.
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=0.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert isinstance(chunks[0], TextChunk)
    assert chunks[0].text == "first"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_detects_send_marker(sock_dir: str):
    """[SEND:/path] in SSE content yields FileChunk."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        sse_line = (
            b'data: {"choices":[{"index":0,"delta":{"content":'
            b'"Here is [SEND:/tmp/output.py] the file. more text"}}]}\n\n'
        )
        await resp.write(sse_line)
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=0.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 2
    assert isinstance(chunks[0], FileChunk)
    assert chunks[0].path == "/tmp/output.py"
    assert isinstance(chunks[1], TextChunk)
    assert "Here is [SEND:/tmp/output.py] the file. more text" in chunks[1].text

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_send_dedup(sock_dir: str):
    """Same [SEND] path only yields FileChunk once."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        sse_line = b'data: {"choices":[{"index":0,"delta":{"content":"[SEND:/a.py] chunk1 [SEND:/a.py] chunk2"}}]}\n\n'
        await resp.write(sse_line)
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=0.0) as core:
        file_chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            if isinstance(chunk, FileChunk):
                file_chunks.append(chunk)

    assert len(file_chunks) == 1
    assert file_chunks[0].path == "/a.py"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_handles_error_chunk(sock_dir: str):
    """SSE chunk with finish_reason='error' raises."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        sse_line = (
            b'data: {"id":"error","choices":[{"index":0,'
            b'"delta":{"content":"[Upstream Error 401]: bad key"},'
            b'"finish_reason":"error"}]}\n\n'
        )
        await resp.write(sse_line)
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path) as core:
        with pytest.raises(ChannelError, match="Upstream Error 401"):
            async for _ in core.post([TextChunk("hi")]):
                pass

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_non_200_http_error(sock_dir: str):
    """Non-200 HTTP response raises with error message."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.Response:
        return web.json_response({"error": {"message": "server error"}}, status=500)

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path) as core:
        with pytest.raises(ChannelError, match="server error"):
            async for _ in core.post([TextChunk("hi")]):
                pass

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_flush_on_stream_end(sock_dir: str):
    """Residual chunk_buf is flushed when stream ends."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"leftover"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=10.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert isinstance(chunks[0], TextChunk)
    assert chunks[0].text == "leftover"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_rejects_multiple_choices(sock_dir: str):
    """SSE chunk with >1 choices raises."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(
            b'data: {"choices":[{"index":0,"delta":{"content":"a"}},{"index":1,"delta":{"content":"b"}}]}\n\n'
        )
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path) as core:
        with pytest.raises(ChannelError, match="Expected exactly 1 choice"):
            async for _ in core.post([TextChunk("hi")]):
                pass

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_send_cross_chunk(sock_dir: str):
    """[SEND:...] split across SSE chunks is detected."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"here is [SEND:/tm"}}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"p/out.py] end"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=10.0) as core:
        file_chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            if isinstance(chunk, FileChunk):
                file_chunks.append(chunk)

    assert len(file_chunks) == 1
    assert file_chunks[0].path == "/tmp/out.py"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_trailing_incomplete_marker_is_flushed_as_text(sock_dir: str):
    """A stream that ends inside ``[SEND:/w/a`` delivers that text and creates no FileChunk."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"saved it. [SEND:/w"}}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"/a"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)

    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = create_site(runner, sock_path)
        await site.start()
        await anyio.sleep(0.1)

        # interval=10 keeps the text in the buffer until the stream ends, so this is the
        # end-of-stream flush and not an eager per-delta emit.
        async with ChannelCore(sock_path, interval=10.0) as core:
            chunks = []
            async with aclosing(core.post([TextChunk("hi")])) as stream:
                async for chunk in stream:
                    chunks.append(chunk)

        assert not [c for c in chunks if isinstance(c, FileChunk)]
        assert "".join(c.text for c in chunks if isinstance(c, TextChunk)) == "saved it. [SEND:/w/a"
    finally:
        with anyio.CancelScope(shield=True):
            await runner.cleanup()


class _FakeSession:
    def __init__(self) -> None:
        self.close_called = False
        self.closed = False

    async def close(self) -> None:
        self.close_called = True
        await anyio.lowlevel.checkpoint()
        self.closed = True


@pytest.mark.anyio
async def test_aexit_closes_session_even_when_cancelled(monkeypatch):
    """__aexit__ must finish closing the session even while a cancel propagates."""
    core = ChannelCore(session_socket="/tmp/x.sock")
    fake = _FakeSession()
    monkeypatch.setattr(core, "_session", fake, raising=False)

    with anyio.CancelScope(shield=True):
        with anyio.CancelScope() as scope:
            scope.cancel()
            try:
                await core.__aexit__(None, None, None)
            except anyio.get_cancelled_exc_class():
                pass

    assert fake.close_called
    assert fake.closed


@pytest.mark.anyio
async def test_post_reasoning_only(sock_dir: str):
    """A reasoning-only delta yields a ReasoningChunk."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"thinking"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=0.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert isinstance(chunks[0], ReasoningChunk)
    assert chunks[0].text == "thinking"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_reasoning_then_content_ordered(sock_dir: str):
    """Type switch flushes reasoning before content, preserving order."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"think"}}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"answer"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=10.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 2
    assert isinstance(chunks[0], ReasoningChunk)
    assert chunks[0].text == "think"
    assert isinstance(chunks[1], TextChunk)
    assert chunks[1].text == "answer"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_reasoning_merges_within_interval(sock_dir: str):
    """Consecutive reasoning deltas within interval merge into one ReasoningChunk."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"a"}}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"b"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=10.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert isinstance(chunks[0], ReasoningChunk)
    assert chunks[0].text == "ab"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_reasoning_kind_switch_emits_separate_chunks(sock_dir: str):
    """Different delta.kind must not merge even inside a long interval window."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"think","kind":"thinking"}}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"call","kind":"tool_call"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=10.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 2
    assert isinstance(chunks[0], ReasoningChunk)
    assert isinstance(chunks[1], ReasoningChunk)
    assert chunks[0].text == "think"
    assert chunks[0].kind == "thinking"
    assert chunks[1].text == "call"
    assert chunks[1].kind == "tool_call"

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_send_marker_ignored_in_reasoning(sock_dir: str):
    """[SEND:...] inside reasoning text does NOT yield a FileChunk."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"reasoning":"[SEND:/a.py] noted"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=0.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert not any(isinstance(c, FileChunk) for c in chunks)
    assert any(isinstance(c, ReasoningChunk) for c in chunks)

    await runner.cleanup()


@pytest.mark.anyio
async def test_post_null_delta_does_not_crash(sock_dir: str):
    """A chunk with delta=null must not crash post() (regression for delta.get on None)."""
    sock_path = socket_in(sock_dir, "session.sock")

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "text/event-stream"
        await resp.prepare(request)
        await resp.write(b'data: {"choices":[{"index":0,"delta":null}]}\n\n')
        await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = create_site(runner, sock_path)
    await site.start()
    await anyio.sleep(0.1)

    async with ChannelCore(sock_path, interval=0.0) as core:
        chunks = []
        async for chunk in core.post([TextChunk("hi")]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert isinstance(chunks[0], TextChunk)
    assert chunks[0].text == "ok"

    await runner.cleanup()


class _RecordingResp:
    """Fake aiohttp response/context-manager that records when it is released."""

    def __init__(self, lines: list[bytes]) -> None:
        self.status = 200
        self.released = False
        self.content: AsyncIterator[bytes] = self._make_content(lines)

    @staticmethod
    async def _make_content(lines: list[bytes]) -> AsyncIterator[bytes]:
        for line in lines:
            yield line

    async def __aenter__(self) -> _RecordingResp:
        return self

    async def __aexit__(self, *args: object) -> None:
        self.released = True

    async def text(self) -> str:
        return ""


class _RecordingPostSession:
    """Fake ClientSession whose post() returns a _RecordingResp."""

    def __init__(self, resp: _RecordingResp) -> None:
        self._resp = resp

    def post(self, endpoint: str, json: dict[str, object]) -> _RecordingResp:
        return self._resp

    async def close(self) -> None:
        pass


@pytest.mark.anyio
async def test_post_releases_response_on_early_break(monkeypatch):
    """Breaking out of post() (via aclosing) must release the upstream response.

    Clients consume ``core.post()`` under ``aclosing`` so an early break / cancel
    runs the generator's ``aclose()``, which unwinds the inner
    ``async with session.post(...) as resp`` and releases the streaming response.
    """
    resp = _RecordingResp(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"one"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"two"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    core = ChannelCore(session_socket="/tmp/x.sock", interval=0.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    async with aclosing(core.post([TextChunk("hi")])) as gen:
        async for chunk in gen:
            assert isinstance(chunk, TextChunk)
            break

    assert resp.released is True


# -- Source address of outbound files ----------------------------------------
#
# Across containers, the path in [SEND:] is unreadable on the channel side, so FileChunk
# carries where to fetch the bytes. A local Session leaves it empty to avoid a pointless HTTP hop.


def test_byte_source_filled_for_tcp_session():
    """A TCP address means the Session is in another container: fill it in (trailing slash normalized to avoid
    //files).
    """
    assert ChannelCore("http://psi-agent-peer:8081")._byte_source == "http://psi-agent-peer:8081"
    assert ChannelCore("https://host:8443/")._byte_source == "https://host:8443"


def test_byte_source_empty_for_local_session():
    """A Unix socket or named pipe means the same filesystem: the path is readable, leave it empty."""
    assert ChannelCore("/tmp/psi/channels/x.sock")._byte_source == ""
    assert ChannelCore(r"\.\pipe\psi\channels\x")._byte_source == ""


@pytest.mark.anyio
async def test_post_stamps_source_on_send_marker_for_tcp(monkeypatch):
    """Scanned FileChunks must carry the source address, or downstream falls back to reading a local path."""
    resp = _RecordingResp(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"see [SEND:/workspace/x.md] done"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    core = ChannelCore(session_socket="http://psi-agent-remote:8081", interval=0.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://psi-agent-remote:8081/chat/completions", raising=False)

    files = [c async for c in core.post([TextChunk("hi")]) if isinstance(c, FileChunk)]

    assert len(files) == 1
    assert files[0].path == "/workspace/x.md"
    assert files[0].source == "http://psi-agent-remote:8081"


@pytest.mark.anyio
async def test_post_leaves_source_empty_for_local(monkeypatch):
    """A local Session's FileChunk carries no address, so behavior is unchanged."""
    resp = _RecordingResp(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"see [SEND:/tmp/x.md] done"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    core = ChannelCore(session_socket="/tmp/x.sock", interval=0.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    files = [c async for c in core.post([TextChunk("hi")]) if isinstance(c, FileChunk)]

    assert len(files) == 1
    assert files[0].source == ""


class _StallingLines:
    """A *resumable* line source that pauses before its tail, like aiohttp's reader.

    Deliberately class-based: ``iter_sse_events`` arms its idle timeout on the raw
    read and cancels it, and cancelling an async **generator's** ``__anext__``
    finalizes it — the tail would be lost and the stream would look truncated even
    though the fake "server" was merely slow (the same hazard documented on
    ``iter_sse_events``). Production passes ``resp.content``, a ``StreamReader``,
    which survives the cancellation and resumes, so the fake has to behave the same
    way for these cases to test what production sees.
    """

    def __init__(self, head: list[bytes], stall: float, tail: list[bytes]) -> None:
        self._items = [*head, *tail]
        self._stall = stall
        self._tail_at = len(head)
        self._index = 0
        self._stalled = False

    def __aiter__(self) -> _StallingLines:
        return self

    async def __anext__(self) -> bytes:
        if self._index == self._tail_at and not self._stalled:
            # Set before sleeping: a cancelled read must not stall again on resume.
            self._stalled = True
            await anyio.sleep(self._stall)
        if self._index >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._index]
        self._index += 1
        return item


class _StallingResp(_RecordingResp):
    """Fake response that pauses ``stall`` seconds before its final lines.

    Models an upstream that stalls before finishing: content arrives, the model then goes
    quiet well past the buffer interval, and only afterwards does ``[DONE]`` come.
    """

    def __init__(self, head: list[bytes], stall: float, tail: list[bytes]) -> None:
        super().__init__([])
        self.content: AsyncIterator[bytes] = _StallingLines(head, stall, tail)


@pytest.mark.anyio
async def test_post_drains_tail_while_upstream_is_silent(monkeypatch):
    """A tail buffered before a long upstream pause reaches the user during the pause.

    Regression: the interval window is lazy (checked only on the next delta), so a
    quiet upstream left the last chars invisible until ``[DONE]`` — the reply looked
    cut off mid-sentence. Asserting on *arrival time*, not just final content: the
    old code produced the same text, only too late.
    """
    resp = _StallingResp(
        [b'data: {"choices":[{"index":0,"delta":{"content":"tail text"}}]}\n\n'],
        stall=1.0,
        tail=[b"data: [DONE]\n\n"],
    )
    # interval high enough that only the idle drain can emit this tail.
    core = ChannelCore(session_socket="/tmp/x.sock", interval=10.0, idle_drain=0.2)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    start = anyio.current_time()
    seen: list[tuple[float, str]] = []
    async for chunk in core.post([TextChunk("hi")]):
        if isinstance(chunk, TextChunk):
            seen.append((anyio.current_time() - start, chunk.text))

    assert [text for _, text in seen] == ["tail text"]
    # Arrived during the 1s silence, not at [DONE].
    assert seen[0][0] < 0.9


@pytest.mark.anyio
async def test_post_idle_drain_does_not_split_active_stream(monkeypatch):
    """Deltas arriving steadily still coalesce — the drain only fires on real silence."""
    resp = _RecordingResp(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"a"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"b"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    core = ChannelCore(session_socket="/tmp/x.sock", interval=10.0, idle_drain=5.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    texts = [c.text async for c in core.post([TextChunk("hi")]) if isinstance(c, TextChunk)]

    assert texts == ["ab"]


@pytest.mark.anyio
async def test_post_idle_drain_disabled_keeps_legacy_path(monkeypatch):
    """``idle_drain<=0`` skips the pump task entirely — unchanged behaviour."""
    resp = _RecordingResp(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"x"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    core = ChannelCore(session_socket="/tmp/x.sock", interval=10.0, idle_drain=0.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    texts = [c.text async for c in core.post([TextChunk("hi")]) if isinstance(c, TextChunk)]

    assert texts == ["x"]


@pytest.mark.anyio
async def test_post_surfaces_bare_channel_error_with_idle_drain_on(monkeypatch):
    """Parser errors must stay a bare ChannelError when idle drain is enabled.

    Callers and the rest of this file catch ``ChannelError`` directly, so anything
    that wrapped it (an ``ExceptionGroup`` from a task group, say) would slip past
    every ``except ChannelError`` in the codebase.
    """
    resp = _RecordingResp(
        [
            b'data: {"choices":[{"delta":{"content":"[Upstream Error]: boom"},"finish_reason":"error"}]}\n\n',
        ]
    )
    # interval>0 is required for the idle timeout to be armed at all.
    core = ChannelCore(session_socket="/tmp/x.sock", interval=10.0, idle_drain=5.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    with pytest.raises(ChannelError, match="Upstream Error"):
        async for _ in core.post([TextChunk("hi")]):
            pass


@pytest.mark.anyio
async def test_post_early_break_releases_response_with_idle_drain(monkeypatch):
    """Early break must unwind cleanly while the idle timeout is armed.

    Regression for a real defect in the first cut of this feature: the idle timeout
    was implemented with a pump task, and yielding out of a generator that owns a
    task group blows up on early close — the cancel scope gets exited from a
    different task and anyio raises ``RuntimeError: Attempted to exit cancel scope
    in a different task``, leaving the upstream generator unfinalized. The timeout
    must therefore sit on the raw byte read with no ``yield`` inside its scope.
    """
    resp = _StallingResp(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"second"}}]}\n\n',
        ],
        stall=30.0,
        tail=[b"data: [DONE]\n\n"],
    )
    # A tiny interval still emits per delta (so there is something to break on) while
    # keeping interval>0, which is what arms the idle timeout.
    core = ChannelCore(session_socket="/tmp/x.sock", interval=0.01, idle_drain=0.2)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    async with aclosing(core.post([TextChunk("hi")])) as gen:
        async for chunk in gen:
            if isinstance(chunk, TextChunk):
                break

    assert resp.released


@pytest.mark.anyio
async def test_post_early_break_after_idle_tick_unwinds_cleanly(monkeypatch):
    """Breaking *after* an idle tick has fired must not raise from the cancel scope.

    Tightest form of the regression above: the break has to happen once at least one
    ``move_on_after`` scope has already been entered and left, which is exactly the
    state that made the task-group version raise during ``aclose()``.
    """
    resp = _StallingResp(
        [b'data: {"choices":[{"index":0,"delta":{"content":"head"}}]}\n\n'],
        stall=30.0,
        tail=[b"data: [DONE]\n\n"],
    )
    core = ChannelCore(session_socket="/tmp/x.sock", interval=10.0, idle_drain=0.2)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)

    # The only TextChunk that can arrive here is the idle drain of "head".
    async with aclosing(core.post([TextChunk("hi")])) as gen:
        async for chunk in gen:
            if isinstance(chunk, TextChunk):
                assert chunk.text == "head"
                break

    assert resp.released


# -- Dropped-stream detection ----------------------------------------------
#
# A dropped upstream connection and a normal finish look identical to the channel: no more deltas.
# The difference is whether a terminator (``[DONE]`` / ``finish_reason``) arrived. With one, the old
# path runs; without one, the failure must be visible: append a notice if there was content,
# raise ``ChannelError`` if nothing was produced.
#
# ``_RecordingResp`` is used instead of a real unix socket, which always fails on Windows
# (``create_unix_server`` is unimplemented).


def _core_with(monkeypatch, resp: _RecordingResp) -> ChannelCore:
    core = ChannelCore(session_socket="/tmp/x.sock", interval=0.0)
    monkeypatch.setattr(core, "_session", _RecordingPostSession(resp), raising=False)
    monkeypatch.setattr(core, "_endpoint", "http://localhost/chat/completions", raising=False)
    return core


def _sse_content(content: str, **extra: object) -> bytes:
    """One SSE delta line. ``json.dumps`` escapes non-ASCII by default, so the bytes stay pure ASCII."""
    payload = {"choices": [{"index": 0, "delta": {"content": content}, **extra}]}
    return f"data: {json.dumps(payload)}\n\n".encode()


def _capture_warnings() -> tuple[list[str], int]:
    """Attach a loguru sink: falling back from an invalid environment variable must log a visible WARNING."""
    records: list[str] = []
    sink_id = logger.add(lambda m: records.append(m.record["message"]), level="WARNING")
    return records, sink_id


@pytest.mark.anyio
async def test_post_appends_a_visible_notice_when_the_stream_dies_mid_reply(monkeypatch):
    """Content but no terminator: produced content is kept and a "may be incomplete" line is appended.

    Raising would drop the partial reply already received; staying silent would let the user take it as complete.
    """
    resp = _RecordingResp([_sse_content("前半段")])
    core = _core_with(monkeypatch, resp)

    texts = [c.text async for c in core.post([TextChunk("hi")]) if isinstance(c, TextChunk)]

    assert texts == ["前半段", _stream_interrupted_notice()], "断流时已产出的内容被丢, 或用户可见提示没补上"


@pytest.mark.anyio
async def test_post_fails_the_turn_when_the_stream_dies_with_nothing_produced(monkeypatch):
    """Nothing produced and no terminator raises ``ChannelError`` instead of an empty success."""
    # Only a 0-choice heartbeat: legitimately nothing produced, then the connection stops.
    resp = _RecordingResp([b'data: {"choices": []}\n\n'])
    core = _core_with(monkeypatch, resp)

    with pytest.raises(ChannelError, match="结束标记"):
        async for _ in core.post([TextChunk("hi")]):
            pass


@pytest.mark.anyio
async def test_post_trusts_a_finish_reason_marker_without_done(monkeypatch):
    """``finish_reason=stop`` is a terminator: no dropped-stream notice even without ``[DONE]``."""
    resp = _RecordingResp([_sse_content("完整", finish_reason="stop")])
    core = _core_with(monkeypatch, resp)

    texts = [c.text async for c in core.post([TextChunk("hi")]) if isinstance(c, TextChunk)]

    assert texts == ["完整"]


@pytest.mark.anyio
async def test_strict_stream_end_zero_restores_the_old_behaviour(monkeypatch):
    """``PSI_CHANNEL_STRICT_STREAM_END=0`` means no error and no notice (self-hosted upstreams send no [DONE])."""
    monkeypatch.setenv("PSI_CHANNEL_STRICT_STREAM_END", "0")
    resp = _RecordingResp([_sse_content("部分")])
    core = _core_with(monkeypatch, resp)

    texts = [c.text async for c in core.post([TextChunk("hi")]) if isinstance(c, TextChunk)]

    assert texts == ["部分"], "关掉严格模式后仍然补了提示"


def test_sibling_endpoint_derives_events_and_clear_from_the_chat_endpoint():
    """All non-chat endpoints are derived from ``session_socket``, with no new address or config.

    ``/clear`` and ``/events`` are the same kind of sibling endpoint, so there must be one derivation:
    two copies would 404 on one side if the Session's mount prefix changed.
    """
    chat = "http://localhost/chat/completions"
    assert ChannelCore.sibling_endpoint(chat, "/clear") == "http://localhost/clear"
    assert ChannelCore.sibling_endpoint(chat, "/events") == "http://localhost/events"
    assert ChannelCore.events_endpoint_from_chat(chat) == "http://localhost/events"
    # Without a /chat/completions suffix, join by prefix, identical to the old events derivation.
    assert ChannelCore.sibling_endpoint("http://localhost", "/clear") == "http://localhost/clear"
    assert ChannelCore.sibling_endpoint("http://localhost/", "/clear") == "http://localhost/clear"


@pytest.mark.anyio
async def test_an_unparsable_strict_stream_end_value_falls_back_to_strict(monkeypatch):
    """An invalid value falls back to the strict default after a WARNING and never raises; it is only a debugging
    knob.
    """
    monkeypatch.setenv("PSI_CHANNEL_STRICT_STREAM_END", "yes")
    resp = _RecordingResp([_sse_content("部分")])
    core = _core_with(monkeypatch, resp)
    records, sink_id = _capture_warnings()
    try:
        texts = [c.text async for c in core.post([TextChunk("hi")]) if isinstance(c, TextChunk)]
    finally:
        logger.remove(sink_id)

    assert texts == ["部分", _stream_interrupted_notice()], "非法值没有回落到默认 (严格)"
    assert any("PSI_CHANNEL_STRICT_STREAM_END" in m for m in records), f"非法值没有 WARNING: {records!r}"
