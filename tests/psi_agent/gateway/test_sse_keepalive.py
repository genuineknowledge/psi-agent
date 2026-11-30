"""Keepalive must not cancel the upstream chat chunk generator."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any, cast

import anyio
import pytest
from aiohttp import web

from psi_agent.channel._errors import ChannelError
from psi_agent.gateway.server import _write_chat_sse_with_keepalive


class _FakeResp:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    async def write(self, data: bytes) -> None:
        self.writes.append(data)


@pytest.mark.anyio
async def test_keepalive_does_not_cancel_slow_chunk_generator() -> None:
    """fail_after(__anext__) would tear down ChannelCore on idle; keepalive must not use it."""
    events: list[str] = []

    async def slow_chunks() -> AsyncGenerator[dict[str, Any]]:
        events.append("start")
        await anyio.sleep(0.35)
        events.append("yield")
        yield {"type": "text", "text": "hi"}
        events.append("done")

    resp = _FakeResp()
    await _write_chat_sse_with_keepalive(
        cast(web.StreamResponse, resp),
        slow_chunks(),
        session_id="test",
        keepalive_sec=0.1,
    )

    assert events == ["start", "yield", "done"]
    assert any(w.startswith(b": keepalive") for w in resp.writes)
    assert any(b"hi" in w and b"text" in w for w in resp.writes)


@pytest.mark.anyio
async def test_keepalive_raises_when_client_gone() -> None:
    """Keepalive write failure must cancel upstream (SPA Stop during idle)."""

    async def idle_then_chunk() -> AsyncGenerator[dict[str, Any]]:
        await anyio.sleep(0.35)
        yield {"type": "text", "text": "late"}

    class _DeadResp:
        def __init__(self) -> None:
            self.writes: list[bytes] = []

        async def write(self, data: bytes) -> None:
            if data.startswith(b": keepalive"):
                raise ConnectionResetError("client gone")
            self.writes.append(data)

    with pytest.raises(BaseExceptionGroup) as eg:
        await _write_chat_sse_with_keepalive(
            cast(web.StreamResponse, _DeadResp()),
            idle_then_chunk(),
            session_id="test",
            keepalive_sec=0.1,
        )
    assert any(isinstance(e, ConnectionResetError) for e in eg.value.exceptions)


@pytest.mark.anyio
async def test_channel_error_from_pump_is_not_wrapped_in_exception_group() -> None:
    """Regression: the 402 quota marker must reach the SPA verbatim.

    ``ChannelCore.post`` raises ``ChannelError`` when the Session SSE carries
    ``finish_reason="error"``.  That happens inside the keepalive pump task, so
    anyio wraps it in ``ExceptionGroup``; unwrapped, the Gateway would send
    "unhandled errors in a TaskGroup" and the quota dialog would never open.
    """

    async def quota_error_chunks() -> AsyncGenerator[dict[str, Any]]:
        yield {"type": "text", "text": "partial"}
        raise ChannelError("[Free Quota Exceeded] 免费模型额度已用完")

    with pytest.raises(ChannelError) as exc_info:
        await _write_chat_sse_with_keepalive(
            cast(web.StreamResponse, _FakeResp()),
            quota_error_chunks(),
            session_id="test",
            keepalive_sec=0.1,
        )
    assert str(exc_info.value) == "[Free Quota Exceeded] 免费模型额度已用完"
