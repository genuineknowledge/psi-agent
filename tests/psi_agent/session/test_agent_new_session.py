"""``POST /new``: the Session-side busy check before a new session starts.

``/new`` opens a new session and archives the old one, which stays readable. The Gateway does the
spawn and the route switch; the Session only answers what the Gateway cannot see: is a turn running.

1. The check changes nothing. Archiving means the route stops pointing here, not clearing context.
2. A running turn is refused (``busy_turn``), not waited for, as ``/clear`` does. The route switch is
   one-way, so learning afterwards that a turn was running is too late.
3. HTTP shape: 200 with ``status=ready`` or 409 with ``busy_*``, a plain JSON receipt like ``/clear``.

The tests use a real ``SessionAgent``: the change sits on the lock and status enum, which a mock hides.
"""

from __future__ import annotations

import json
from typing import cast

import anyio
import pytest
from aiohttp import web

from psi_agent.session.agent import NewSessionStatus, SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.tool_registry import ToolRegistry


def _plain_agent() -> SessionAgent:
    """No AI needed: the address is an unreachable port, never used unless a turn runs."""
    return SessionAgent(
        ai_client=AiClient("http://127.0.0.1:1"),
        conversation=Conversation(),
        tool_registry=ToolRegistry(),
    )


@pytest.mark.anyio
async def test_prepare_new_session_ready_reports_the_current_conversation() -> None:
    """On success, report the old session's id and message count as evidence it still exists."""
    agent = _plain_agent()
    agent._conversation.add({"role": "user", "content": "旧的上下文"})

    result = await agent.prepare_new_session()

    assert result.status is NewSessionStatus.READY
    assert result.session_id == agent.session_id
    assert result.messages == 1
    # The check must not change a thing: archiving is routing, not clearing.
    assert [m.get("content") for m in agent._conversation.messages] == ["旧的上下文"]


@pytest.mark.anyio
async def test_prepare_new_session_refused_while_turn_running_leaves_context_untouched() -> None:
    """A running turn is refused and the context left as it is, like ``/clear``."""
    agent = _plain_agent()
    agent._conversation.add({"role": "user", "content": "跑着的那一轮"})
    held = anyio.Event()
    release = anyio.Event()

    async def _hold_lock() -> None:
        # Hold the lock from another task: a real /new is a separate HTTP request, so a separate task.
        await agent._lock.acquire()
        held.set()
        await release.wait()
        agent._lock.release()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_lock)
        await held.wait()
        result = await agent.prepare_new_session()
        release.set()

    assert result.status is NewSessionStatus.BUSY_TURN
    assert result.messages == 1
    assert any("跑着的那一轮" in str(m.get("content")) for m in agent._conversation.messages)


@pytest.mark.anyio
async def test_prepare_new_session_refused_while_compaction_in_flight() -> None:
    """Also refused while compaction writes a summary: it would land on a session about to be archived."""
    agent = _plain_agent()
    agent._conversation.add({"role": "user", "content": "u"})
    agent._compaction_in_flight = True

    result = await agent.prepare_new_session()

    assert result.status is NewSessionStatus.BUSY_COMPACTION
    assert len(agent._conversation.messages) == 1


@pytest.mark.anyio
async def test_handle_new_http_contract() -> None:
    """HTTP shape of ``POST /new``: 200 with ready, 409 with the status when refused."""
    agent = _plain_agent()
    agent._conversation.add({"role": "user", "content": "u"})

    ok = await agent.handle_new(cast(web.Request, None))
    assert ok.status == 200
    assert json.loads(cast(bytes, ok.body)) == {
        "ok": True,
        "status": "ready",
        "session_id": agent.session_id,
        "messages": 1,
    }

    agent._conversation.add({"role": "user", "content": "u2"})
    held = anyio.Event()
    release = anyio.Event()

    async def _hold_lock() -> None:
        await agent._lock.acquire()
        held.set()
        await release.wait()
        agent._lock.release()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_lock)
        await held.wait()
        refused = await agent.handle_new(cast(web.Request, None))
        release.set()
    assert refused.status == 409
    assert json.loads(cast(bytes, refused.body)) == {
        "ok": False,
        "status": "busy_turn",
        "session_id": agent.session_id,
        "messages": 2,
    }
