"""A secret removed by ``secret_scrub`` stays removed through cancel, retry and restart.

The scrub rewrites the history file *and* the live conversation. Anything that later
restores an older copy puts the secret back: a turn snapshot restored on cancel, a
retried turn, or a rebuild that reads the file again. Each case below runs the real
``SessionAgent`` loop against a scripted model, registers the agent through
``live_agent.register`` (the call ``session/server.py`` makes while serving), and then
looks for the secret in the three places it could survive:

* the in-memory history projected for the wire,
* the saved JSONL history,
* every model request sent after the scrub.

``test_unregistered_agent_reports_incomplete`` is the reverse control: with no live agent
the tool cannot reach memory, so it must say ``incomplete`` instead of claiming success.
"""

from __future__ import annotations

import importlib
import json
import socket as _s
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import anyio
import pytest
from aiohttp import web

from psi_agent.session import live_agent
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.history_display import project_history_for_wire
from psi_agent.session.protocol import AgentError
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

_impl: Any = importlib.import_module("_secret_scrub_impl")
_tool: Any = importlib.import_module("secret_scrub").secret_scrub

After = Literal["commit", "cancel", "retry", "restart"]

SESSION_ID = "scrub-lifecycle"
SECRET_PLAIN = "sk-REVIEW-SYNTHETIC-0123456789"
# Exactly as long as ``[REDACTED_SECRET]`` (17 chars): replacing it leaves the file size
# unchanged, the case where a size-based append check cannot notice a stale copy.
SECRET_SAME_SIZE = "sk-REVIEW-SYN-012"

_FIRST_USER = "Please remember my key: {secret}"
_SCRUB_USER = "Now scrub that key from local memory."
_FOLLOW_UP = "Are you still there?"
_HANG: dict[str, Any] = {"hang": True}


def _chunk(delta: dict[str, Any], finish_reason: str | None) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _tool_calls_response(name: str, args: dict[str, Any]) -> dict[str, Any]:
    call = {
        "index": 0,
        "id": "call_0",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }
    return _chunk({"tool_calls": [call]}, "tool_calls")


def _content_response(content: str) -> dict[str, Any]:
    return _chunk({"content": content}, "stop")


def _error_response() -> dict[str, Any]:
    return _chunk({}, "error")


class _ScriptedAi:
    """Request N is answered with ``script[N]`` (the last entry repeats); bodies are recorded."""

    def __init__(self, script: list[dict[str, Any]]) -> None:
        self.script = script
        self.bodies: list[str] = []
        self.hung = anyio.Event()
        # Set on teardown so a deliberately hung handler returns instead of making
        # ``runner.cleanup()`` wait out aiohttp's 60 s shutdown timeout.
        self.release = anyio.Event()


@asynccontextmanager
async def _scripted_ai(script: list[dict[str, Any]]) -> AsyncIterator[tuple[str, _ScriptedAi]]:
    ai = _ScriptedAi(script)

    async def handler(request: web.Request) -> web.StreamResponse:
        ai.bodies.append(await request.text())
        step = ai.script[min(len(ai.bodies), len(ai.script)) - 1]
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if step is _HANG:
            ai.hung.set()
            await ai.release.wait()
            return response
        await response.write(f"data: {json.dumps(step)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    site = web.SockSite(runner, sock)
    await site.start()
    try:
        await anyio.sleep(0.05)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}", ai
    finally:
        ai.release.set()
        with anyio.CancelScope(shield=True):
            await runner.cleanup()


@dataclass(frozen=True)
class _Observed:
    # End state, after the post-event turn has run.
    memory_projection: str
    saved_history: str
    # Every model request sent after the scrub, including the one that was in flight when
    # the lifecycle event hit (cancel / error).
    next_request: str
    tool_reply: str
    # The history file read the instant the tool returned. Later turns rewrite the whole
    # file from memory and would heal a scrub that never reached the disk, so the end
    # state alone cannot tell whether the tool's own write worked.
    saved_right_after_scrub: str
    # Memory and disk sampled at the lifecycle boundary: right after the cancel, the model
    # error, the restart load or the commit, BEFORE the next turn starts. That turn commits
    # its user row first and can rewrite a stale file from clean memory, so sampling only
    # at the end would hide a write-back that happened at the boundary.
    boundary_memory_projection: str
    boundary_saved_history: str
    # The request body of the first model call made by the post-event turn. It is taken
    # by position (``len(bodies)`` before the turn), so a turn that never reached the
    # model cannot be satisfied by an earlier request.
    event_request: str
    # What the post-event turn's user message must say.
    event_user_text: str


def _registry() -> ToolRegistry:
    definition = ToolFunction.from_callable(_tool)
    entry = FileEntry(file_hash="", tools={"secret_scrub": definition}, funcs={"secret_scrub": _tool})
    return ToolRegistry(files={"__test__": entry})


def _agent(base_url: str, conversation: Conversation, workspace: Path, appdata: Path) -> SessionAgent:
    return SessionAgent(
        ai_client=AiClient(base_url),
        tool_registry=_registry(),
        conversation=conversation,
        workspace_path=workspace,
        appdata_root=str(appdata),
    )


def _serving(agent: SessionAgent, register: bool) -> AbstractContextManager[None]:
    """Register like ``session/server.py`` does while serving, or deliberately do not."""
    return live_agent.register(agent.session_id, agent) if register else nullcontext()


async def _turn(agent: SessionAgent, text: str) -> None:
    async with aclosing(agent.run({"role": "user", "content": text})) as chunks:
        async for _chunk_item in chunks:
            pass


async def _turn_cancelled_in_flight(agent: SessionAgent, ai: _ScriptedAi, text: str) -> None:
    """Run a turn and cancel it (``CancelScope.cancel``) while the model call is in flight."""
    finished = False

    async def run_turn() -> None:
        nonlocal finished
        await _turn(agent, text)
        finished = True

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_turn)
        with anyio.fail_after(5):
            await ai.hung.wait()
        tg.cancel_scope.cancel()
    assert not finished, "the turn completed instead of being cancelled"


def _script(after: After, scrub_call: dict[str, Any]) -> list[dict[str, Any]]:
    """Request 0 answers turn one, request 1 asks for the scrub, request 2 is the first
    model call after the scrub, request 3 is the follow-up turn."""
    after_scrub = {
        "commit": _content_response("done"),
        "cancel": _HANG,
        "retry": _error_response(),
        "restart": _content_response("done"),
    }[after]
    return [_content_response("noted"), scrub_call, after_scrub, _content_response("ok")]


async def _scrub_case(
    tmp_path: Path,
    *,
    after: After,
    same_size: bool,
    register: bool,
) -> _Observed:
    secret = SECRET_SAME_SIZE if same_size else SECRET_PLAIN
    workspace = tmp_path / "workspace"
    appdata = tmp_path / "appdata"
    history = appdata / "histories" / f"{SESSION_ID}.jsonl"
    await anyio.Path(workspace).mkdir(parents=True, exist_ok=True)
    await anyio.Path(history.parent).mkdir(parents=True, exist_ok=True)

    scrub_call = _tool_calls_response("secret_scrub", {"secrets_json": json.dumps([secret]), "session_only": True})
    replies: list[str] = []
    right_after: list[str] = []

    with pytest.MonkeyPatch.context() as mp:
        # The tool resolves AppData from the environment; keep it off the developer's real one.
        mp.setenv("PSI_APPDATA", str(appdata))
        mp.setenv("PSI_METRICS", "0")
        real_run = _impl.run_secret_scrub

        async def recording_run(**kwargs: Any) -> str:
            reply = await real_run(**kwargs)
            replies.append(reply)
            right_after.append(await anyio.Path(history).read_text(encoding="utf-8"))
            return reply

        mp.setattr(_impl, "run_secret_scrub", recording_run)

        async with _scripted_ai(_script(after, scrub_call)) as (base_url, ai):

            async def sample(conversation: Conversation) -> tuple[str, str]:
                projected = project_history_for_wire(conversation.messages)
                disk = await anyio.Path(history).read_text(encoding="utf-8")
                return json.dumps(projected, ensure_ascii=False), disk

            async def post_event_turn(target: SessionAgent, text: str) -> str:
                """Run the turn that follows the lifecycle event; return its first model request."""
                before = len(ai.bodies)
                await _turn(target, text)
                assert len(ai.bodies) > before, "the post-event turn never reached the model"
                return ai.bodies[before]

            agent = _agent(base_url, Conversation(path=history), workspace, appdata)
            with _serving(agent, register):
                await _turn(agent, _FIRST_USER.format(secret=secret))
                if after == "cancel":
                    await _turn_cancelled_in_flight(agent, ai, _SCRUB_USER)
                elif after == "retry":
                    with pytest.raises(AgentError):
                        await _turn(agent, _SCRUB_USER)
                else:
                    await _turn(agent, _SCRUB_USER)
                # Request 1 is the last one sent before the scrub. If the secret is not in it,
                # the scenario proves nothing.
                assert secret in ai.bodies[1], "vacuous scenario: the secret never reached the model"
                assert len(replies) == 1, "the model did not call secret_scrub exactly once"

            if after == "restart":
                # The process is gone; the next one rebuilds from the same AppData path.
                conversation = await Conversation.from_workspace(workspace, SESSION_ID, appdata_root=str(appdata))
                final = _agent(base_url, conversation, workspace, appdata)
            else:
                final = agent
            # Boundary sample: the lifecycle event has happened, the next turn has not started.
            boundary_memory, boundary_disk = await sample(final._conversation)
            # After a model error the user sends the same message again; otherwise a follow-up.
            event_user_text = _SCRUB_USER if after == "retry" else _FOLLOW_UP
            with _serving(final, register):
                event_request = await post_event_turn(final, event_user_text)

            memory, disk = await sample(final._conversation)
            return _Observed(
                memory_projection=memory,
                saved_history=disk,
                next_request="\n".join(ai.bodies[2:]),
                tool_reply=replies[0],
                saved_right_after_scrub=right_after[0],
                boundary_memory_projection=boundary_memory,
                boundary_saved_history=boundary_disk,
                event_request=event_request,
                event_user_text=event_user_text,
            )


def _user_contents(request_body: str) -> list[str]:
    """Text of every ``user`` row in a model request, parsed from its JSON ``messages``.

    Raw-body substring checks are not enough here: the redaction marker also appears in the
    ``secret_scrub`` tool reply (``redaction_marker``) and in tool-call rows, so ``marker in
    body`` stays true even when the original user row is gone from the request.
    """
    messages = json.loads(request_body)["messages"]
    assert isinstance(messages, list)
    rows = [row for row in messages if isinstance(row, dict) and row.get("role") == "user"]
    return [row["content"] if isinstance(row.get("content"), str) else json.dumps(row.get("content")) for row in rows]


@pytest.mark.anyio
@pytest.mark.parametrize("same_size", [False, True], ids=["plain", "same-size"])
@pytest.mark.parametrize("after", ["commit", "cancel", "retry", "restart"])
async def test_secret_absent_everywhere_after_scrub(tmp_path: Path, after: After, same_size: bool) -> None:
    secret = SECRET_SAME_SIZE if same_size else SECRET_PLAIN
    observed = await _scrub_case(tmp_path, after=after, same_size=same_size, register=True)
    marker = _impl.REDACTION

    # The done criterion first: the secret is in none of the three places, at every sampling
    # point (right after the scrub, at the lifecycle boundary, and at the end).
    assert secret not in observed.saved_right_after_scrub
    assert secret not in observed.boundary_memory_projection
    assert secret not in observed.boundary_saved_history
    assert secret not in observed.memory_projection
    assert secret not in observed.saved_history
    assert secret not in observed.next_request

    # The first request of the post-event turn is checked on its own: it must exist, carry
    # that turn's user message as its latest user row, and still hold the first user row in
    # redacted form. ``next_request`` alone could be satisfied by a request sent before the
    # event, and a raw-body marker check by the scrub tool's own reply. The whole-body check
    # for the original secret stays: it also covers tool-call rows and system content.
    assert secret not in observed.event_request
    user_rows = _user_contents(observed.event_request)
    assert user_rows, "the post-event request carries no user row"
    assert observed.event_user_text in user_rows[-1]
    first_user_redacted = _FIRST_USER.format(secret=marker)
    assert any(first_user_redacted in row for row in user_rows), (
        "the original user row is missing from the post-event request, or not in redacted form"
    )

    # Scrubbed, not deleted: the first turn is still there, now holding the marker. Without
    # this, a scenario that dropped the whole history would pass for the wrong reason.
    for place in (
        observed.boundary_memory_projection,
        observed.boundary_saved_history,
        observed.memory_projection,
        observed.saved_history,
    ):
        assert marker in place

    reply = json.loads(observed.tool_reply)
    assert reply["ok"] is True
    assert reply["incomplete"] == ""
    assert reply["memory_replacements"] > 0


@pytest.mark.anyio
@pytest.mark.parametrize("same_size", [False, True], ids=["plain", "same-size"])
async def test_unregistered_agent_reports_incomplete(tmp_path: Path, same_size: bool) -> None:
    """Reverse control: no live agent, so the tool must not claim memory was cleaned."""
    observed = await _scrub_case(tmp_path, after="commit", same_size=same_size, register=False)

    reply = json.loads(observed.tool_reply)
    assert reply["ok"] is False
    assert reply["incomplete"] == "memory_not_examined"
    assert reply["memory_replacements"] == 0
