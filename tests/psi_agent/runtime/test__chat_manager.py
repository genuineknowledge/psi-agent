"""What ``ChatManager.handle`` forwards to the ``/chat/completions`` consumer (desktop).

Tested at ``handle`` itself, not the lower ``ChannelCore``: the hop that dropped fields is in ``handle``,
which received ``tool_name`` / ``tool_args`` but copied only ``kind``.

``ChannelCore`` is replaced with a fake: the real one connects over a unix socket / named pipe,
which always fails on Windows (asyncio subprocess ``NotImplementedError``).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

import pytest

from psi_agent.channel._types import OutputChunk, ReasoningChunk, TextChunk
from psi_agent.runtime import _chat_manager
from psi_agent.runtime._chat_manager import ChatManager


class _FakeCore:
    """Replace ``ChannelCore``: emit the preset chunks unchanged, no network."""

    def __init__(self, *chunks: OutputChunk) -> None:
        self._chunks = chunks

    def __call__(self, **_kwargs: Any) -> _FakeCore:
        return self

    async def __aenter__(self) -> _FakeCore:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def post(self, _chunks: list[Any], *, approvals: bool = False) -> AsyncGenerator[OutputChunk]:
        for c in self._chunks:
            yield c


async def _collect(monkeypatch: pytest.MonkeyPatch, *chunks: OutputChunk) -> list[dict[str, Any]]:
    monkeypatch.setattr(_chat_manager, "ChannelCore", _FakeCore(*chunks))
    body = {"chunks": [{"type": "text", "text": "hi"}]}
    return [event async for event in ChatManager().handle("/tmp/session.sock", body)]


@pytest.mark.anyio
async def test_reasoning_forward_carries_tool_name_and_args(monkeypatch: pytest.MonkeyPatch):
    """Forwarding reasoning must carry both ``tool_name`` and ``tool_args``.

    With only ``kind`` the consumer knows a tool was called but not which, and shows generic text.
    """
    args = '{"command": "echo )]"}'
    events = await _collect(
        monkeypatch,
        ReasoningChunk(text=f"[Tool Call: bash({args})]", kind="tool_call", tool_name="bash", tool_args=args),
    )

    assert len(events) == 1, f"转发的事件数不对: {events!r}"
    assert events[0]["type"] == "reasoning"
    assert events[0]["kind"] == "tool_call"
    assert events[0]["tool_name"] == "bash", "工具名断在最后一跳"
    # The arguments literally contain ")]"; the field passes through byte for byte with no truncation.
    assert events[0]["tool_args"] == args, "参数断在最后一跳或被截断"


@pytest.mark.anyio
async def test_reasoning_without_tool_fields_omits_the_keys(monkeypatch: pytest.MonkeyPatch):
    """Pure reasoning without tool fields adds no key, so the consumer never sees null."""
    events = await _collect(monkeypatch, ReasoningChunk(text="想一下", kind="thinking"))

    assert events == [{"type": "reasoning", "text": "想一下", "kind": "thinking"}]


@pytest.mark.anyio
async def test_text_chunks_forward_unchanged(monkeypatch: pytest.MonkeyPatch):
    """The body path is untouched; the two cases above only change the reasoning branch."""
    events = await _collect(monkeypatch, TextChunk("结论"))

    assert events == [{"type": "text", "text": "结论"}]
