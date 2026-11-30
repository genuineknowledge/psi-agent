"""The user stops a turn on purpose.

Stop must be an **action that reaches the backend**. The web app used to call only ``AbortController.abort()``,
which closes the browser's SSE stream but leaves the backend running: the agent keeps calling the model and
tools, so the user sees it start again after clicking stop. Checks:

* While running, stop really halts the turn.
* After stopping, **the turn is still there**: the question and the partial body are persisted with a
  ``turn_stopped`` marker, so the user can say "continue" instead of starting over.
* With no running turn, stop is **idempotent** (``False``): no error, and the next turn is not hit.
* The marker is display-only: it is persisted and projected into ``/history`` but **absent from the request sent
  to the model** (an extra key the provider does not know is dropped at best and a 400 at worst).
"""

from __future__ import annotations

import json
import socket as _s
from pathlib import Path
from typing import Any
from unittest.mock import patch

import anyio
import pytest
from aiohttp import ClientSession, web

from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.history_display import (
    RETRY_DRAFT_KEY,
    STOPPED_BY_USER,
    TURN_EFFECTS_KEY,
    TURN_STOPPED_KEY,
    project_history_for_wire,
)
from psi_agent.session.protocol import AgentChunk, AgentError, AgentRunStatus, AgentStopCause
from psi_agent.session.tool_registry import ToolRegistry

_QUESTION = "帮我把上周的报销做成一张表"
_PARTIAL = "先把报销单读出来, 再"


def _sse_chunk(content: str = "", finish: str | None = None) -> str:
    chunk = {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": finish}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


class _MockAI:
    """An AI backend that can be held mid-stream, to pin the turn in the middle of streaming."""

    def __init__(self, behaviour: Any) -> None:
        self._behaviour = behaviour
        self._runner: web.AppRunner | None = None

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/chat/completions", self._behaviour)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        site = web.SockSite(self._runner, sock)
        await site.start()
        return f"http://127.0.0.1:{sock.getsockname()[1]}"

    async def cleanup(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


async def _start_session_server(agent: SessionAgent) -> tuple[web.AppRunner, str]:
    """Mount ``handle_request`` on a real port; the stop path is only complete through it."""
    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()
    return runner, f"http://127.0.0.1:{sock.getsockname()[1]}/chat/completions"


async def _post_turn(url: str, out: dict[str, Any], partial_seen: anyio.Event) -> None:
    """Send a message and read the SSE to the end; the turn is over when the stream really closes.

    ``partial_seen`` is set when the **client receives the partial body**, which is later than the AI server
    writing it. Using it as the fence for "the agent has accumulated this sentence into the turn body" keeps
    stop from firing before accumulation, which would hide whether partial text is kept.
    """
    buffer = ""
    async with (
        ClientSession() as http,
        http.post(url, json={"messages": [{"role": "user", "content": _QUESTION}]}) as resp,
    ):
        out["status"] = resp.status
        async for chunk in resp.content.iter_any():
            buffer += chunk.decode("utf-8", "replace")
            if _PARTIAL in buffer:
                partial_seen.set()
    out["finished"] = True


def _history_rows(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _hanging_ai(started: anyio.Event, hang: anyio.Event):
    """Hangs after the first streamed piece; only a stop can end it."""

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_sse_chunk(content=_PARTIAL).encode())
        started.set()
        await hang.wait()
        return resp

    return handler


@pytest.fixture(autouse=True)
def appdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The turn writes metrics; keep them out of the developer machine's real AppData."""
    root = tmp_path / "appdata"
    monkeypatch.setenv("PSI_APPDATA", str(root))
    return root


@pytest.mark.anyio
async def test_stop_interrupts_the_running_turn_and_keeps_the_turn(tmp_path: Path) -> None:
    started, hang, partial_seen = anyio.Event(), anyio.Event(), anyio.Event()
    ai = _MockAI(_hanging_ai(started, hang))
    ai_socket = await ai.start()
    history = tmp_path / "s1.jsonl"
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=history),
        tool_registry=ToolRegistry(),
    )
    runner, url = await _start_session_server(agent)
    try:
        out: dict[str, Any] = {}
        async with anyio.create_task_group() as tg:
            tg.start_soon(_post_turn, url, out, partial_seen)
            await partial_seen.wait()
            # The turn is stuck in the AI stream: the window in which it used to restart after being stopped.
            assert agent.request_stop() is True
        assert out.get("finished") is True
        assert out.get("status") == 200
        assert agent.request_stop() is False, "回合已经停了, 再点一次必须是幂等的"

        # Pick only conversation rows (the system prompt row carries no turn marker).
        rows = [row for row in _history_rows(history) if row.get("role") in ("user", "assistant")]
        # Not truncated away: the question is still there and marked as stopped by the user.
        assert rows[0]["role"] == "user"
        assert rows[0]["content"] == _QUESTION
        assert rows[0][TURN_STOPPED_KEY] == STOPPED_BY_USER
        assert all(row[TURN_STOPPED_KEY] == STOPPED_BY_USER for row in rows)
        # The partial body stays wherever it was when stop hit: if there is a row it is kept, with the marker too.
        if len(rows) > 1:
            assert rows[1]["role"] == "assistant"
            assert rows[1]["content"] == _PARTIAL
    finally:
        hang.set()
        await runner.cleanup()
        await ai.cleanup()


@pytest.mark.anyio
async def test_stop_reports_user_stopped_and_keeps_the_partial_reply(tmp_path: Path) -> None:
    started, hang = anyio.Event(), anyio.Event()
    ai = _MockAI(_hanging_ai(started, hang))
    ai_socket = await ai.start()
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=tmp_path / "s1.jsonl"),
        tool_registry=ToolRegistry(),
    )
    run = agent.run_streamed({"role": "user", "content": _QUESTION})
    seen: list[AgentChunk] = []
    first = anyio.Event()

    async def drive() -> None:
        # ``_begin_stoppable_turn`` records the **task driving the turn**, as in production; it must be called
        # inside the
        # driven task, or someone else's task gets stopped.
        agent._begin_stoppable_turn()
        async for chunk in run:
            seen.append(chunk)
            # Consuming the first piece means the generator has resumed and accumulated this sentence into
            # ``accumulated_content``.
            first.set()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(drive)
            await first.wait()
            assert agent.request_stop() is True
    finally:
        hang.set()
        await ai.cleanup()

    assert "".join(chunk.content or "" for chunk in seen) == _PARTIAL
    assert run.result is not None
    assert run.result.status is AgentRunStatus.INCOMPLETE
    assert run.result.stop_cause is AgentStopCause.USER_STOPPED
    rows = [row for row in _history_rows(tmp_path / "s1.jsonl") if row.get("role") in ("user", "assistant")]
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[1]["content"] == _PARTIAL
    assert rows[1][TURN_STOPPED_KEY] == STOPPED_BY_USER


@pytest.mark.anyio
async def test_stop_without_a_running_turn_is_idempotent() -> None:
    agent = SessionAgent(ai_client=AiClient("http://127.0.0.1:1"), tool_registry=ToolRegistry())
    assert agent.request_stop() is False


async def _carry_turn(agent: SessionAgent, out: list[AgentChunk]) -> None:
    async for chunk in agent.run_streamed({"role": "user", "content": "继续"}):
        out.append(chunk)


@pytest.mark.anyio
async def test_continue_after_stop_carries_the_stopped_turn(tmp_path: Path) -> None:
    """After stopping, saying "continue": that turn's question and partial reply are still in the request."""
    started, hang, partial_seen = anyio.Event(), anyio.Event(), anyio.Event()
    bodies: list[dict[str, Any]] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        if len(bodies) == 1:
            await resp.write(_sse_chunk(content=_PARTIAL).encode())
            started.set()
            await hang.wait()
            return resp
        await resp.write(_sse_chunk(content="好的, 接着做。", finish="stop").encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    ai = _MockAI(handler)
    ai_socket = await ai.start()
    history = tmp_path / "s1.jsonl"
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=history),
        tool_registry=ToolRegistry(),
    )
    runner, url = await _start_session_server(agent)
    try:
        out: dict[str, Any] = {}
        async with anyio.create_task_group() as tg:
            tg.start_soon(_post_turn, url, out, partial_seen)
            await partial_seen.wait()
            assert agent.request_stop() is True
        assert out.get("finished") is True

        resumed: list[AgentChunk] = []
        async with anyio.create_task_group() as tg:
            tg.start_soon(_carry_turn, agent, resumed)
    finally:
        hang.set()
        await runner.cleanup()
        await ai.cleanup()

    assert [chunk.content for chunk in resumed] == ["好的, 接着做。"]
    # In the second request: the original question + the partial reply + this "continue", in that order as context.
    sent = [str(message.get("content", "")) for message in bodies[-1]["messages"]]
    assert _QUESTION in sent
    assert _PARTIAL in sent
    assert sent[-1] == "继续"
    # The marker is display-only: visible on disk, invisible on the wire.
    assert any(TURN_STOPPED_KEY in row for row in _history_rows(history))
    assert all(TURN_STOPPED_KEY not in message for message in bodies[-1]["messages"])


def test_stopped_marker_never_reaches_the_wire() -> None:
    """``turn_stopped`` is display-only, like ``kind`` / ``thinking_ms``."""
    rows = [
        {"role": "user", "content": _QUESTION, TURN_STOPPED_KEY: STOPPED_BY_USER},
        {"role": "assistant", "content": _PARTIAL, TURN_STOPPED_KEY: STOPPED_BY_USER},
    ]
    assert all(TURN_STOPPED_KEY not in row for row in project_history_for_wire(rows))


_TOOL_CALL_CHUNK = {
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
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "hang_tool", "arguments": "{}"},
                    }
                ]
            },
            "finish_reason": "tool_calls",
        }
    ],
}


@pytest.mark.anyio
async def test_stop_cancels_a_tool_that_is_still_running(tmp_path: Path) -> None:
    """Stopping mid-tool: the tool itself must be cancelled too and not left working in the background."""
    tool_started, tool_cancelled = anyio.Event(), anyio.Event()

    async def hang_tool() -> str:
        tool_started.set()
        try:
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            tool_cancelled.set()
            raise
        return "never"

    def fake_get(name: str) -> Any:
        return hang_tool if name == "hang_tool" else None

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(f"data: {json.dumps(_TOOL_CALL_CHUNK)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    ai = _MockAI(handler)
    ai_socket = await ai.start()
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=tmp_path / "s1.jsonl"),
        tool_registry=ToolRegistry(),
    )
    run = agent.run_streamed({"role": "user", "content": _QUESTION})

    async def drive() -> None:
        agent._begin_stoppable_turn()
        async for _chunk in run:
            pass

    try:
        # Only ``get`` is swapped for a fake tool; the rest of the registry stays empty (the tool is not in
        # the tools array, but dispatch still hits it).
        with patch.object(agent._tool_registry, "get", fake_get):
            async with anyio.create_task_group() as tg:
                tg.start_soon(drive)
                await tool_started.wait()
                assert agent.request_stop() is True
        with anyio.fail_after(2):
            await tool_cancelled.wait()
    finally:
        await ai.cleanup()

    assert run.result is not None
    assert run.result.stop_cause is AgentStopCause.USER_STOPPED


# -- four-case matrix ----------------------------------------------------------
#
# The four ways a turn can end, and what must survive in history. The stop path
# deliberately keeps more than a disconnect; an error keeps only the question so
# the next send can retry it.


async def _complete_ai(content: str) -> _MockAI:
    async def handler(_request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(_request)
        await resp.write(_sse_chunk(content=content, finish="stop").encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    return _MockAI(handler)


def _chat_rows(path: Path) -> list[dict[str, Any]]:
    return [row for row in _history_rows(path) if row.get("role") in ("user", "assistant", "tool")]


@pytest.mark.anyio
async def test_normal_turn_keeps_user_and_assistant_without_stop_marker(tmp_path: Path) -> None:
    ai = await _complete_ai("完整回复")
    ai_socket = await ai.start()
    history = tmp_path / "s1.jsonl"
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=history),
        tool_registry=ToolRegistry(),
    )
    try:
        run = agent.run_streamed({"role": "user", "content": _QUESTION})
        chunks = [chunk async for chunk in run]
    finally:
        await ai.cleanup()

    assert "".join(chunk.content or "" for chunk in chunks) == "完整回复"
    assert run.result is not None
    assert run.result.status is AgentRunStatus.COMPLETED
    rows = _chat_rows(history)
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[1]["content"] == "完整回复"
    assert all(TURN_STOPPED_KEY not in row for row in rows)


@pytest.mark.anyio
async def test_client_disconnect_drops_the_whole_turn(tmp_path: Path) -> None:
    """A disconnect is not a user stop: nobody is coming back, so the turn goes."""
    started, hang = anyio.Event(), anyio.Event()
    ai = _MockAI(_hanging_ai(started, hang))
    ai_socket = await ai.start()
    history = tmp_path / "s1.jsonl"
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=history),
        tool_registry=ToolRegistry(),
    )
    try:
        run = agent.run_streamed({"role": "user", "content": _QUESTION})
        first = await run.__anext__()
        assert first.content == _PARTIAL
        await run.aclose()
    finally:
        hang.set()
        await ai.cleanup()

    assert run.result is None, "an abandoned run must not invent a terminal state"
    assert _chat_rows(history) == []


@pytest.mark.anyio
async def test_agent_error_keeps_only_the_user_row(tmp_path: Path) -> None:
    """AI failure keeps the question (crash-retry baseline), never a fake answer."""

    async def handler(_request: web.Request) -> web.StreamResponse:
        return web.json_response({"error": "bad request"}, status=400)

    ai = _MockAI(handler)
    ai_socket = await ai.start()
    history = tmp_path / "s1.jsonl"
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=history),
        tool_registry=ToolRegistry(),
    )
    try:
        with pytest.raises(AgentError):
            async for _chunk in agent.run({"role": "user", "content": _QUESTION}):
                pass
    finally:
        await ai.cleanup()

    rows = _chat_rows(history)
    assert [row["role"] for row in rows] == ["user"]
    assert rows[0]["content"] == _QUESTION
    assert TURN_STOPPED_KEY not in rows[0]


_QUICK_TOOL_CALL_CHUNK = {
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
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "quick_tool", "arguments": "{}"},
                    }
                ]
            },
            "finish_reason": "tool_calls",
        }
    ],
}


@pytest.mark.anyio
async def test_stop_after_a_completed_tool_round_keeps_the_round_and_the_partial(tmp_path: Path) -> None:
    """Stop in round 2: the committed tool round survives, no dangling tool_calls."""
    started, hang, partial_seen = anyio.Event(), anyio.Event(), anyio.Event()
    requests = {"n": 0}

    async def handler(_request: web.Request) -> web.StreamResponse:
        requests["n"] += 1
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(_request)
        if requests["n"] == 1:
            await resp.write(f"data: {json.dumps(_QUICK_TOOL_CALL_CHUNK)}\n\n".encode())
            await resp.write(b"data: [DONE]\n\n")
            return resp
        await resp.write(_sse_chunk(content=_PARTIAL).encode())
        started.set()
        await hang.wait()
        return resp

    async def quick_tool() -> str:
        return "ok"

    def fake_get(name: str) -> Any:
        return quick_tool if name == "quick_tool" else None

    ai = _MockAI(handler)
    ai_socket = await ai.start()
    history = tmp_path / "s1.jsonl"
    agent = SessionAgent(
        ai_client=AiClient(ai_socket),
        conversation=Conversation(path=history),
        tool_registry=ToolRegistry(),
    )
    run = agent.run_streamed({"role": "user", "content": _QUESTION})

    async def drive() -> None:
        agent._begin_stoppable_turn()
        async for chunk in run:
            # Client-side fence: the agent has accumulated the partial by now.
            if chunk.content and _PARTIAL in chunk.content:
                partial_seen.set()

    try:
        with patch.object(agent._tool_registry, "get", fake_get):
            async with anyio.create_task_group() as tg:
                tg.start_soon(drive)
                await partial_seen.wait()
                assert agent.request_stop() is True
    finally:
        hang.set()
        await ai.cleanup()

    rows = _chat_rows(history)
    assert [row["role"] for row in rows] == ["user", "assistant", "tool", "assistant"], rows
    assert rows[1].get("tool_calls"), "the completed tool round must survive"
    assert rows[2]["role"] == "tool" and rows[2]["content"] == "ok"
    assert rows[2]["tool_call_id"] == "call_1"
    assert rows[3]["content"] == _PARTIAL
    assert rows[0][TURN_STOPPED_KEY] == STOPPED_BY_USER
    assert rows[3][TURN_STOPPED_KEY] == STOPPED_BY_USER
    # The stop path persists what the turn already did, on the user row.
    assert rows[0][TURN_EFFECTS_KEY][0]["tool"] == "quick_tool"
    assert rows[0][TURN_EFFECTS_KEY][0]["certainty"] == "uncertain"
    assert rows[0][RETRY_DRAFT_KEY]["text"] == _QUESTION
    assert run.result is not None
    assert run.result.stop_cause is AgentStopCause.USER_STOPPED
