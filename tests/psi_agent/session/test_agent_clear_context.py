"""``POST /clear``: clear the current session's conversation context.

Only the conversation context is cleared; long-term memory, skills and the authorization ledger stay.

1. Clearing takes effect in memory and on disk. Checking memory alone would pass a bug where the context
   returns after a restart, since the Session rereads its JSONL.
2. Long-term memory is untouched: the memory file is byte-identical and is read into the system prompt
   again on the next turn, because an empty history rebuilds the prompt.
3. A running turn is refused (``busy_turn``) and the context left as it is. Waiting would deliver the
   receipt after the user gave up and pay for an answer on a context about to be dropped.

The tests use a real ``SessionAgent`` and a real aiohttp mock AI: the path crosses the lock, the
``Conversation`` and the history file, which a mock would hide.
"""

from __future__ import annotations

import json
import socket as _s
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from aiohttp import web

from psi_agent.session.agent import ClearStatus, SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_registry import ToolRegistry

#: Long-term memory lives in workspace files; clearing the context must not touch them.
MEMORY_NAME = "MEMORY.md"
MEMORY_TEXT = "用户偏好: 简体中文, 称呼为海豚。"


def _sse(content: str, finish: str | None = None) -> str:
    chunk = {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": finish}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


class _Recorder:
    """Mock AI that records each request body: what is left in the context shows only there."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def handler(self, request: web.Request) -> web.StreamResponse:
        self.bodies.append(await request.json())
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_sse("好的", finish="stop").encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp


async def _start_app(add_routes: Callable[[web.Application], object]) -> tuple[str, web.AppRunner]:
    """Serve an aiohttp app on a random TCP port (a Unix socket fails on Windows)."""
    app = web.Application()
    add_routes(app)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    site = web.SockSite(runner, sock)
    await site.start()
    return f"http://127.0.0.1:{sock.getsockname()[1]}", runner


def _memory_prompt(workspace: Path) -> str:
    """The builder reads long-term memory from the workspace: the part that must survive a clear."""
    return "长期记忆:\n" + (workspace / MEMORY_NAME).read_text(encoding="utf-8")


async def _build_memory_prompt(workspace: Path) -> str:
    return _memory_prompt(workspace)


def _agent(ai_url: str, workspace: Path, history: Path) -> SessionAgent:
    return SessionAgent(
        ai_client=AiClient(ai_url),
        conversation=Conversation(path=history),
        system_prompt=SystemPrompt(builder=lambda: _build_memory_prompt(workspace)),
        tool_registry=ToolRegistry(),
    )


def _plain_agent() -> SessionAgent:
    """No AI needed: the address is an unreachable port, never used unless a turn runs."""
    return SessionAgent(
        ai_client=AiClient("http://127.0.0.1:1"),
        conversation=Conversation(),
        tool_registry=ToolRegistry(),
    )


async def _run_turn(agent: SessionAgent, text: str) -> None:
    async for _ in agent.run({"role": "user", "content": text}):
        pass


@pytest.mark.anyio
async def test_clear_drops_turn_context_but_keeps_long_term_memory(tmp_path: Path) -> None:
    """After a clear the next turn sees only the rebuilt prompt and the new question; memory remains."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    memory = workspace / MEMORY_NAME
    memory.write_text(MEMORY_TEXT, encoding="utf-8")
    history = tmp_path / "appdata" / "histories" / "client-user-x.jsonl"

    recorder = _Recorder()
    ai_url, runner = await _start_app(lambda app: app.router.add_post("/chat/completions", recorder.handler))
    try:
        agent = _agent(ai_url, workspace, history)
        await _run_turn(agent, "第一问-唯一标记")
        # Copy it: ``Conversation.truncate_to`` deletes in place, so a held reference would compare the
        # cleared list with itself and always pass.
        before = list(agent._conversation.messages)
        assert any("第一问-唯一标记" in str(m.get("content")) for m in before)
        assert history.read_bytes() != b""
        assert MEMORY_TEXT in str(before[0].get("content"))

        result = await agent.clear_context()
        assert result.status is ClearStatus.CLEARED
        assert result.cleared == len(before)
        assert result.persisted is True

        # Gone from memory and disk; checking memory alone would let a JSONL reread bring it back.
        assert agent._conversation.messages == []
        assert history.read_bytes() == b""

        # Long-term memory is byte-identical.
        assert memory.read_text(encoding="utf-8") == MEMORY_TEXT

        await _run_turn(agent, "第二问")
        second = recorder.bodies[-1]["messages"]
        assert [m["role"] for m in second] == ["system", "user"], "清空后应当只剩重建的提示词与本回合这一问"
        # The previous question and answer are gone.
        assert "第一问-唯一标记" not in json.dumps(second, ensure_ascii=False)
        # Memory is still in the prompt: clearing drops the context, not long-term memory.
        assert MEMORY_TEXT in second[0]["content"]
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_clear_twice_is_idempotent(tmp_path: Path) -> None:
    """A repeated /clear is not an error: the second one clears an empty context."""
    recorder = _Recorder()
    ai_url, runner = await _start_app(lambda app: app.router.add_post("/chat/completions", recorder.handler))
    try:
        agent = _agent(ai_url, tmp_path, tmp_path / "histories" / "s.jsonl")
        await _run_turn(agent, "问一句")
        first = await agent.clear_context()
        second = await agent.clear_context()
        assert first.cleared > 0
        assert second.status is ClearStatus.CLEARED
        assert second.cleared == 0
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_clear_refused_while_turn_running_leaves_context_untouched(tmp_path: Path) -> None:
    """A running turn is refused with ``busy_turn`` and nothing is half-cleared.

    ``handle_request`` holds ``turn_lock`` while ``run()`` runs; this reproduces that shape, with the
    turn inside the lock and the clear called from outside. The check is that the context is untouched.
    """
    started = anyio.Event()
    release = anyio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        started.set()
        await release.wait()
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_sse("正在跑的回答", finish="stop").encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    ai_url, runner = await _start_app(lambda app: app.router.add_post("/chat/completions", handler))
    history = tmp_path / "histories" / "busy.jsonl"
    try:
        agent = _agent(ai_url, tmp_path, history)

        async def _turn() -> None:
            async with agent.turn_lock():
                await _run_turn(agent, "跑着的那一轮")

        async with anyio.create_task_group() as tg:
            tg.start_soon(_turn)
            await started.wait()
            result = await agent.clear_context()
            # Refused: nothing may be cleared.
            assert result.status is ClearStatus.BUSY_TURN
            assert result.cleared == 0
            assert any("跑着的那一轮" in str(m.get("content")) for m in agent._conversation.messages)
            release.set()

        # The turn finishes as usual; question and answer are both in the history.
        text = history.read_text(encoding="utf-8")
        assert "跑着的那一轮" in text
        assert "正在跑的回答" in text
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_clear_refused_while_compaction_in_flight() -> None:
    """Also refused while compaction writes a summary, which would land on the cleared session."""
    agent = _plain_agent()
    agent._conversation.add({"role": "system", "content": "s"})
    agent._conversation.add({"role": "user", "content": "u"})
    agent._compaction_in_flight = True

    result = await agent.clear_context()
    assert result.status is ClearStatus.BUSY_COMPACTION
    assert len(agent._conversation.messages) == 2


@pytest.mark.anyio
async def test_clear_drops_pending_compaction_signal() -> None:
    """A compaction signal recorded for the old context is dropped too, or it would summarize nothing."""
    agent = _plain_agent()
    agent._conversation.add({"role": "user", "content": "u"})
    agent._request_compaction(90_000, 80_000)

    assert (await agent.clear_context()).status is ClearStatus.CLEARED
    assert agent._pending_compaction is None


@pytest.mark.anyio
async def test_handle_clear_http_contract() -> None:
    """HTTP shape of ``POST /clear``: 200 with cleared, 409 with the status when refused."""
    agent = _plain_agent()
    agent._conversation.add({"role": "user", "content": "u"})

    ok = await agent.handle_clear(cast(web.Request, None))
    assert ok.status == 200
    assert json.loads(cast(bytes, ok.body)) == {"ok": True, "status": "cleared", "cleared": 1, "persisted": True}

    agent._conversation.add({"role": "user", "content": "u2"})
    held = anyio.Event()
    release = anyio.Event()

    async def _hold_lock() -> None:
        # Hold the lock from another task: a real /clear is a separate HTTP request, so a separate task.
        await agent._lock.acquire()
        held.set()
        await release.wait()
        agent._lock.release()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_lock)
        await held.wait()
        refused = await agent.handle_clear(cast(web.Request, None))
        release.set()
    assert refused.status == 409
    assert json.loads(cast(bytes, refused.body)) == {
        "ok": False,
        "status": "busy_turn",
        "cleared": 0,
        "persisted": False,
    }
