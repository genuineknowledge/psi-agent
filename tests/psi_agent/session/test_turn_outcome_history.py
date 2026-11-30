"""Raw JSONL vs ``/history`` for each way a turn can end.

The two views are different contracts and must be asserted separately:

* the raw JSONL is what the next model request is built from (every row the
  turn wrote, including assistant ``tool_calls`` rows and ``tool`` rows);
* ``/history`` (``HistoryManager``) is what the UI shows after a refresh (only
  displayable chat rows, with tool rounds folded into the next assistant bubble).

The outcome table in ``src/psi_agent/session/AGENTS.md`` ("Session 层结果表与
状态归属") points at these cases. Each case also restarts: a ``Conversation``
rebuilt from the same file must hold the same rows and ``/history`` must be
unchanged, so a restart cannot change what the table promises.

Each case is also replayed from the legacy history location
(``{workspace}/histories/{session_id}.jsonl``, no AppData file): the sample file
the code just wrote is copied there, so the row shapes are the ones the code
really produces, and raw roles plus the ``/history`` projection must match the
AppData sample.

``_raw_roles`` and ``_displayed_roles`` are shared helpers; other test files
import them. They are synchronous (``_raw_roles`` reads with ``pathlib``): call
them from sync code. The async tests in this file read through ``_read_rows``
(``anyio.Path``) instead.
"""

from __future__ import annotations

import json
import socket as _s
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, web

from psi_agent.protocol import FINISH_REASON_ERROR, SSE_DONE, parse_sse_data
from psi_agent.runtime._history_manager import HistoryManager
from psi_agent.session.agent import AgentRun, SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.effect_reminder import pending_reminder
from psi_agent.session.history_display import (
    RECEIPT_DELIVERED_KEY,
    RETRY_DRAFT_KEY,
    STOPPED_BY_USER,
    TURN_EFFECTS_KEY,
    TURN_STOPPED_KEY,
)
from psi_agent.session.protocol import AgentError, AgentRunStatus, AgentStopCause
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

_QUESTION = "建个周报"
_PARTIAL = "先把周报的框架"
_SESSION = "s"


def _tool_calls_response(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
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
                            "id": "call_0",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def _error_response() -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
    }


def _content_response(content: str, finish_reason: str | None) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": finish_reason}],
    }


@asynccontextmanager
async def _mock_ai(responses: list[dict[str, Any]], *, hang_last: anyio.Event | None = None) -> AsyncIterator[str]:
    """Serve ``responses`` one per request (the last one repeats).

    With ``hang_last`` the final response is written and the stream is then held
    open until the event is set, which pins a turn mid-stream.
    """
    count = 0

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal count
        index = min(count, len(responses) - 1)
        count += 1
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(f"data: {json.dumps(responses[index])}\n\n".encode())
        if hang_last is not None and index == len(responses) - 1:
            await hang_last.wait()
            return response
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
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        if hang_last is not None:
            hang_last.set()
        await runner.cleanup()


def _registry() -> ToolRegistry:
    async def sessions_create(title: str) -> str:
        return json.dumps({"ok": True, "document_id": "doc-0004", "url": "https://acme.example.com/docx/doc-0004"})

    funcs = {"sessions_create": sessions_create}
    tools = {name: ToolFunction.from_callable(fn) for name, fn in funcs.items()}
    return ToolRegistry(files={"__test__": FileEntry(file_hash="", tools=tools, funcs=funcs)})


def _parse_rows(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _roles_of(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row.get("role")) for row in rows]


async def _read_rows(history_path: Path) -> list[dict[str, Any]]:
    """Rows of the raw JSONL via ``anyio.Path`` (``[]`` if there is no file)."""
    path = anyio.Path(history_path)
    if not await path.exists():
        return []
    return _parse_rows(await path.read_text(encoding="utf-8"))


def _raw_roles(history_path: Path) -> list[str]:
    """Roles of every row in the raw JSONL, in file order (``[]`` if no file).

    Synchronous on purpose (shared helper); not for use inside an event loop.
    """
    text = history_path.read_text(encoding="utf-8") if history_path.exists() else ""
    return _roles_of(_parse_rows(text))


def _displayed_roles(rows: list[dict[str, object]]) -> list[str]:
    """Roles of the rows ``HistoryManager.get`` returned, in order."""
    return [str(row.get("role")) for row in rows]


def _without_system(roles: list[str]) -> list[str]:
    """A system row, when present, always leads; the outcome is what follows it."""
    return roles[1:] if roles[:1] == ["system"] else roles


async def _displayed(tmp_path: Path, appdata: Path) -> list[dict[str, object]]:
    return await HistoryManager().get(workspace=str(tmp_path / "ws"), session_id=_SESSION, appdata=str(appdata))


async def _new_agent(appdata: Path, base_url: str) -> SessionAgent:
    history = appdata / "histories" / f"{_SESSION}.jsonl"
    await anyio.Path(history.parent).mkdir(parents=True, exist_ok=True)
    return SessionAgent(
        ai_client=AiClient(base_url),
        tool_registry=_registry(),
        conversation=Conversation(path=history),
        appdata_root=str(appdata),
    )


@pytest.fixture(autouse=True)
def _isolated_appdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn writes metrics; keep them out of the developer's real AppData."""
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "metrics-appdata"))


# -- scenarios -----------------------------------------------------------------
#
# Each scenario drives one turn to its ending against an agent whose AI backend
# is the mock below, then returns. They share the signature so the parametrized
# test can treat all four alike.


async def _drive_error_before_tools(agent: SessionAgent) -> None:
    with pytest.raises(AgentError):
        async for _chunk in agent.run({"role": "user", "content": _QUESTION}):
            pass


async def _drive_error_after_committed_tools(agent: SessionAgent) -> None:
    with pytest.raises(AgentError):
        async for _chunk in agent.run({"role": "user", "content": _QUESTION}):
            pass


async def _drive_user_stop(agent: SessionAgent) -> None:
    run = agent.run_streamed({"role": "user", "content": _QUESTION})
    first = anyio.Event()

    async def drive() -> None:
        # The stoppable turn is the task that drives the generator, as in production.
        agent._begin_stoppable_turn()
        async for _chunk in run:
            first.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(drive)
        await first.wait()
        assert agent.request_stop() is True
    assert run.result is not None
    assert run.result.stop_cause is AgentStopCause.USER_STOPPED


async def _drive_client_disconnect(agent: SessionAgent) -> None:
    run = agent.run_streamed({"role": "user", "content": _QUESTION})
    first = await run.__anext__()
    assert first.content == _PARTIAL
    await run.aclose()
    assert run.result is None, "an abandoned run must not invent a terminal state"


_Driver = Callable[[SessionAgent], Awaitable[None]]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scenario", "raw_expected", "displayed_expected"),
    [
        pytest.param("error_before_tools", ["user"], ["user"], id="error_before_tools"),
        pytest.param(
            "error_after_committed_tools",
            ["user", "assistant", "tool"],
            ["user"],
            id="error_after_committed_tools",
        ),
        pytest.param("user_stop", ["user", "assistant"], ["user", "assistant"], id="user_stop"),
        pytest.param("client_disconnect", [], [], id="client_disconnect"),
    ],
)
async def test_raw_and_displayed_history_per_outcome(
    tmp_path: Path,
    scenario: str,
    raw_expected: list[str],
    displayed_expected: list[str],
) -> None:
    appdata = tmp_path / "appdata"
    history = appdata / "histories" / f"{_SESSION}.jsonl"
    hang = anyio.Event()
    drivers: dict[str, tuple[list[dict[str, Any]], bool, _Driver]] = {
        "error_before_tools": ([_error_response()], False, _drive_error_before_tools),
        "error_after_committed_tools": (
            [_tool_calls_response("sessions_create", {"title": "周报"}), _error_response()],
            False,
            _drive_error_after_committed_tools,
        ),
        "user_stop": ([_content_response(_PARTIAL, None)], True, _drive_user_stop),
        "client_disconnect": ([_content_response(_PARTIAL, None)], True, _drive_client_disconnect),
    }
    responses, hangs, driver = drivers[scenario]

    async with _mock_ai(responses, hang_last=hang if hangs else None) as base_url:
        agent = await _new_agent(appdata, base_url)
        await driver(agent)

    # Raw JSONL: what the next model request is built from.
    raw = await _read_rows(history)
    assert _without_system(_roles_of(raw)) == raw_expected
    # /history: what the UI shows after a refresh.
    rows = await _displayed(tmp_path, appdata)
    assert _displayed_roles(rows) == displayed_expected

    user_raw = next((row for row in raw if row.get("role") == "user"), None)
    user_shown = next((row for row in rows if row.get("role") == "user"), None)

    if scenario == "error_before_tools":
        assert user_raw is not None and user_shown is not None
        # No tool ran, so there is nothing to reconcile. Current behaviour: the raw row
        # carries an empty ``turn_effects`` list, and /history drops the empty key.
        assert user_raw[TURN_EFFECTS_KEY] == []
        assert "turn_effects" not in user_shown
        assert user_raw[RETRY_DRAFT_KEY]["text"] == _QUESTION
        assert TURN_STOPPED_KEY not in user_raw
        assert "stopped" not in user_shown
    elif scenario == "error_after_committed_tools":
        assert user_raw is not None and user_shown is not None
        # The committed round stays on disk (assistant tool_calls row + tool row) but
        # /history folds it away: no final answer exists to attach it to.
        assistant_raw = next(row for row in raw if row.get("role") == "assistant")
        assert assistant_raw.get("tool_calls")
        assert next(row for row in raw if row.get("role") == "tool")["tool_call_id"] == "call_0"
        assert user_raw[TURN_EFFECTS_KEY][0]["tool"] == "sessions_create"
        assert user_shown["turn_effects"] == user_raw[TURN_EFFECTS_KEY]
        assert user_shown["retry_draft"] == user_raw[RETRY_DRAFT_KEY]
    elif scenario == "user_stop":
        assert user_raw is not None and user_shown is not None
        assistant_raw = next(row for row in raw if row.get("role") == "assistant")
        assert user_raw[TURN_STOPPED_KEY] == STOPPED_BY_USER
        assert assistant_raw[TURN_STOPPED_KEY] == STOPPED_BY_USER
        assert assistant_raw["content"] == _PARTIAL
        assistant_shown = next(row for row in rows if row.get("role") == "assistant")
        assert assistant_shown["stopped"] is True
        assert assistant_shown["text"] == _PARTIAL
    else:
        # The abandoned turn is truncated away; only the system row (if any) survives.
        assert [row for row in raw if row.get("role") != "system"] == []
        assert rows == []

    # Restart: rebuild the Conversation from the same file. It must hold exactly the
    # rows on disk, loading must not rewrite the file, and /history must not move.
    sample = await anyio.Path(history).read_bytes()
    reloaded = await Conversation.from_workspace(tmp_path / "ws", _SESSION, appdata_root=str(appdata))
    assert reloaded.messages == raw
    assert await anyio.Path(history).read_bytes() == sample
    assert await _displayed(tmp_path, appdata) == rows

    # Legacy location: the same sample file, placed at ``{workspace}/histories/`` with
    # no AppData file at all, must read back as the same raw rows and the same /history.
    assert sample, "the scenario must have written a sample to copy"
    legacy_ws = tmp_path / "legacy-ws"
    legacy_appdata = tmp_path / "legacy-appdata"
    legacy = legacy_ws / "histories" / f"{_SESSION}.jsonl"
    await anyio.Path(legacy.parent).mkdir(parents=True)
    await anyio.Path(legacy).write_bytes(sample)

    legacy_rows = await HistoryManager().get(workspace=str(legacy_ws), session_id=_SESSION, appdata=str(legacy_appdata))
    assert legacy_rows == rows
    assert _displayed_roles(legacy_rows) == displayed_expected

    legacy_conv = await Conversation.from_workspace(legacy_ws, _SESSION, appdata_root=str(legacy_appdata))
    assert legacy_conv.messages == raw
    assert _without_system(_roles_of(legacy_conv.messages)) == raw_expected
    # Reading must not migrate or rewrite anything.
    assert await anyio.Path(legacy).read_bytes() == sample
    assert not await (anyio.Path(legacy_appdata) / "histories" / f"{_SESSION}.jsonl").exists()


# -- four-outcome regression matrix (V2) ----------------------------------------
#
# One parametrized test drives a real ``handle_request`` over HTTP, so the client
# side of each ending is observable: the chunk order, whether ``[DONE]`` arrived,
# and the error frame. Per scenario it then checks the terminal state, the history
# after a reopen, the tool's effect on disk, and that the same session accepts the
# next message.
#
# Relation to ``test_stop_turn.py`` (not repeated here): the stop marker on the
# user and assistant rows, the partial-reply text, tool-round survival after a stop,
# ``request_stop`` idempotence and "continue after stop" carrying the partial. This
# test only adds what is missing there: the wire sequence, ``/history`` for a normal
# turn, the tool's disk effect for all four endings, and the next-message check.
# Raw and displayed roles per ending already live in the parametrized test above;
# here they are checked once more after the reopen, so the matrix reads on its own.

_NOTE_TEXT = "weekly report draft"
_NEXT_MESSAGE = "ok, next question"
_NEXT_REPLY = "answered the next one"
_FINAL_REPLY = "report created"


@dataclass
class _Wire:
    """What an SSE client saw for one POST, in arrival order (``[DONE]`` is the ``done`` event)."""

    status: int = 0
    events: list[tuple[str, str]] = field(default_factory=list)
    # Raw payload of every SSE ``data:`` line that arrived after ``[DONE]``, whatever
    # it held (a finish-only or empty frame included): ``[DONE]`` must be the end.
    after_done: list[str] = field(default_factory=list)

    @property
    def content(self) -> str:
        return "".join(text for kind, text in self.events if kind == "content")

    def kinds(self) -> list[str]:
        return [kind for kind, _text in self.events]


async def _emit(resp: web.StreamResponse, payload: dict[str, Any]) -> None:
    await resp.write(f"data: {json.dumps(payload)}\n\n".encode())


async def _emit_done(resp: web.StreamResponse) -> None:
    await resp.write(b"data: [DONE]\n\n")


_Step = Callable[[web.StreamResponse], Awaitable[None]]


async def _step_tool_call(resp: web.StreamResponse) -> None:
    await _emit(resp, _tool_calls_response("write_note", {"text": _NOTE_TEXT}))
    await _emit_done(resp)


async def _step_reply(resp: web.StreamResponse, text: str = _FINAL_REPLY) -> None:
    await _emit(resp, _content_response(text, "stop"))
    await _emit_done(resp)


async def _step_next_reply(resp: web.StreamResponse) -> None:
    await _step_reply(resp, _NEXT_REPLY)


async def _step_error(resp: web.StreamResponse) -> None:
    await _emit(resp, _error_response())
    await _emit_done(resp)


@asynccontextmanager
async def _scripted_ai(steps: list[_Step], bodies: list[dict[str, Any]]) -> AsyncIterator[str]:
    """One step per request; every request body is appended to ``bodies``."""
    count = 0

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal count
        bodies.append(await request.json())
        step = steps[min(count, len(steps) - 1)]
        count += 1
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await step(resp)
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    try:
        await runner.setup()
        sock.bind(("127.0.0.1", 0))
        await web.SockSite(runner, sock).start()
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
        sock.close()


async def _read_wire(url: str, text: str, *, on_partial: Callable[[], Awaitable[bool]] | None = None) -> _Wire:
    """POST one message and read the SSE stream.

    ``on_partial`` runs once the partial reply has reached the client; returning
    ``True`` means "drop the connection now" (a client disconnect).
    """
    wire = _Wire()
    fired = False
    async with ClientSession() as http, http.post(url, json={"messages": [{"role": "user", "content": text}]}) as resp:
        wire.status = resp.status
        async for raw in resp.content:
            line = raw.decode("utf-8").strip()
            if not line:
                continue
            data = parse_sse_data(line)
            if data is None:
                continue
            if "done" in wire.kinds():
                # Recorded before any parsing, so no payload shape can slip past.
                wire.after_done.append(data)
                continue
            if data == SSE_DONE:
                wire.events.append(("done", ""))
                continue
            choice = json.loads(data)["choices"][0]
            delta = choice.get("delta") or {}
            if choice.get("finish_reason") == FINISH_REASON_ERROR:
                wire.events.append(("error", str(delta.get("content", ""))))
            elif delta.get("content"):
                wire.events.append(("content", str(delta["content"])))
            elif delta.get("reasoning"):
                wire.events.append((f"progress:{delta.get('kind')}", str(delta["reasoning"])))
            if on_partial is not None and not fired and _PARTIAL in wire.content:
                fired = True
                if await on_partial():
                    resp.close()
                    break
    return wire


def _note_registry(note: Path, calls: list[str]) -> ToolRegistry:
    async def write_note(text: str) -> str:
        """Write the note file."""
        calls.append(text)
        await anyio.Path(note.parent).mkdir(parents=True, exist_ok=True)
        await anyio.Path(note).write_text(text, encoding="utf-8")
        return json.dumps({"ok": True})

    funcs = {"write_note": write_note}
    tools = {name: ToolFunction.from_callable(fn) for name, fn in funcs.items()}
    return ToolRegistry(files={"__test__": FileEntry(file_hash="", tools=tools, funcs=funcs)})


_Terminal = tuple[AgentRunStatus, AgentStopCause] | None


def _check_wire_is_legal(messages: list[dict[str, Any]]) -> None:
    """Every ``tool_calls`` id has its ``tool`` reply, and no display-only key leaks."""
    answered = {str(m.get("tool_call_id")) for m in messages if m.get("role") == "tool"}
    for message in messages:
        for call in message.get("tool_calls") or []:
            assert call["id"] in answered, f"dangling tool call {call['id']!r} in the next request"
        assert TURN_STOPPED_KEY not in message
        assert RETRY_DRAFT_KEY not in message
        assert TURN_EFFECTS_KEY not in message


@pytest.mark.anyio
@pytest.mark.parametrize(
    (
        "scenario",
        "wire_kinds",
        "wire_done",
        "terminal",
        "raw_after",
        "displayed_after",
        "next_request_roles",
        "final_reply",
    ),
    [
        pytest.param(
            "normal",
            ["progress:tool_call", "progress:tool_result", "content", "done"],
            True,
            (AgentRunStatus.COMPLETED, AgentStopCause.MODEL_COMPLETED),
            ["user", "assistant", "tool", "assistant"],
            ["user", "assistant"],
            ["user", "assistant", "tool", "assistant", "user"],
            _FINAL_REPLY,
            id="normal",
        ),
        pytest.param(
            "error_after_tool",
            ["progress:tool_call", "progress:tool_result", "error"],
            False,
            None,
            ["user", "assistant", "tool"],
            ["user"],
            ["user", "assistant", "tool", "user"],
            None,
            id="error_after_tool",
        ),
        pytest.param(
            "user_stop",
            ["progress:tool_call", "progress:tool_result", "content", "done"],
            True,
            (AgentRunStatus.INCOMPLETE, AgentStopCause.USER_STOPPED),
            ["user", "assistant", "tool", "assistant"],
            ["user", "assistant"],
            ["user", "assistant", "tool", "assistant", "user"],
            _PARTIAL,
            id="user_stop",
        ),
        pytest.param(
            "client_disconnect",
            ["progress:tool_call", "progress:tool_result", "content"],
            False,
            None,
            [],
            [],
            ["user"],
            None,
            id="client_disconnect",
        ),
    ],
)
async def test_turn_outcome_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    wire_kinds: list[str],
    wire_done: bool,
    terminal: _Terminal,
    raw_after: list[str],
    displayed_after: list[str],
    next_request_roles: list[str],
    final_reply: str | None,
) -> None:
    """Four endings of a turn that ran a tool, through a real ``handle_request``.

    Per ending: (1) the chunk order the client read with ``[DONE]`` as one of the
    ordered events (exactly once and last when the stream completes, and no
    ``data:`` line of any shape after it; absent after
    an error frame, which is what the code does today, and after a disconnect, where
    the client is gone), and ``AgentRunResult``; (2) raw rows and ``/history`` after reopening the session
    from disk; (3) the tool's file effect and that it ran once; (4) the same
    session answers the next message, and that request is a legal wire history.
    Where an answer was saved (normal, stop), the reopened raw row and the displayed
    assistant row carry that exact text, and ``/history`` shows the completed
    ``write_note`` call on that row.

    Not repeated from ``test_stop_turn.py``: the ``turn_stopped`` marker on the
    user and assistant rows, the partial-reply text kept on disk, and the
    ``request_stop`` idempotence. Added here: the wire sequence, ``/history`` for
    all four, the tool's disk effect for all four, and the next-message check.
    """
    appdata = tmp_path / "appdata"
    history = appdata / "histories" / f"{_SESSION}.jsonl"
    note = tmp_path / "ws" / "out" / "note.txt"
    hang = anyio.Event()
    client_gone = anyio.Event()
    bodies: list[dict[str, Any]] = []
    tool_calls: list[str] = []

    async def step_partial_then_hang(resp: web.StreamResponse) -> None:
        await _emit(resp, _content_response(_PARTIAL, None))
        await hang.wait()

    async def step_partial_then_keep_writing(resp: web.StreamResponse) -> None:
        await _emit(resp, _content_response(_PARTIAL, None))
        await client_gone.wait()
        # The session notices a dead client when it writes to it, so keep
        # sending frames until that write fails and the session abandons the turn.
        for _ in range(100):
            await anyio.sleep(0.05)
            await _emit(resp, _content_response(".", None))

    scripts: dict[str, list[_Step]] = {
        "normal": [_step_tool_call, _step_reply, _step_next_reply],
        "error_after_tool": [_step_tool_call, _step_error, _step_next_reply],
        "user_stop": [_step_tool_call, step_partial_then_hang, _step_next_reply],
        "client_disconnect": [_step_tool_call, step_partial_then_keep_writing, _step_next_reply],
    }

    runs: list[AgentRun] = []
    async with _scripted_ai(scripts[scenario], bodies) as base_url:
        await anyio.Path(history.parent).mkdir(parents=True, exist_ok=True)
        agent = SessionAgent(
            ai_client=AiClient(base_url),
            tool_registry=_note_registry(note, tool_calls),
            conversation=Conversation(path=history),
            appdata_root=str(appdata),
        )
        original = agent.run_streamed

        def spy(*args: Any, **kwargs: Any) -> AgentRun:
            run = original(*args, **kwargs)
            runs.append(run)
            return run

        monkeypatch.setattr(agent, "run_streamed", spy)
        app = web.Application()
        app.router.add_post("/chat/completions", agent.handle_request)
        runner = web.AppRunner(app)
        sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)

        async def stop_now() -> bool:
            assert agent.request_stop() is True
            return False

        async def drop_now() -> bool:
            client_gone.set()
            return True

        on_partial = {"user_stop": stop_now, "client_disconnect": drop_now}.get(scenario)
        try:
            await runner.setup()
            sock.bind(("127.0.0.1", 0))
            await web.SockSite(runner, sock).start()
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/chat/completions"
            with anyio.fail_after(15):
                wire = await _read_wire(url, _QUESTION, on_partial=on_partial)
                if scenario == "client_disconnect":
                    # The client is gone; the turn ends on the server side. Taking the
                    # turn lock waits for that end.
                    async with agent.turn_lock():
                        pass

                # (1) What the client read and how the run ended.
                assert wire.status == 200
                assert wire.kinds() == wire_kinds
                assert wire.kinds().count("done") == (1 if wire_done else 0)
                assert wire.after_done == [], "nothing may follow [DONE]"
                if wire_done:
                    assert wire.kinds()[-1] == "done"
                if scenario == "error_after_tool":
                    # The error frame names the tool that already ran: the receipt.
                    assert "write_note" in dict(wire.events)["error"]
                assert len(runs) == 1
                if terminal is None:
                    assert runs[0].result is None
                else:
                    assert runs[0].result is not None
                    assert (runs[0].result.status, runs[0].result.stop_cause) == terminal

                # (2) After reopening: raw rows from a fresh Conversation, and /history.
                raw = await _read_rows(history)
                assert _without_system(_roles_of(raw)) == raw_after
                reopened = await Conversation.from_workspace(tmp_path / "ws", _SESSION, appdata_root=str(appdata))
                assert reopened.messages == raw
                shown = await _displayed(tmp_path, appdata)
                assert _displayed_roles(shown) == displayed_after
                tool_call_args = json.dumps({"text": _NOTE_TEXT})
                if scenario != "client_disconnect":
                    # The completed tool round is on disk: call row, then its result.
                    round_call = next(m for m in reopened.messages if m.get("tool_calls"))
                    assert round_call["tool_calls"][0]["function"] == {
                        "name": "write_note",
                        "arguments": tool_call_args,
                    }
                    round_result = next(m for m in reopened.messages if m.get("role") == "tool")
                    assert round_result["tool_call_id"] == round_call["tool_calls"][0]["id"]
                    assert round_result["content"] == json.dumps({"ok": True})
                if final_reply is None:
                    # Nothing was saved as an answer: no assistant text on disk or on screen.
                    assert not [m for m in reopened.messages if m.get("role") == "assistant" and m.get("content")]
                    assert [row for row in shown if row.get("role") == "assistant"] == []
                else:
                    saved = [m for m in reopened.messages if m.get("role") == "assistant" and m.get("content")]
                    assert [m["content"] for m in saved] == [final_reply]
                    assert reopened.messages[-1] is saved[-1]
                    answer = next(row for row in shown if row.get("role") == "assistant")
                    assert answer["text"] == final_reply
                    # /history folds the tool round into this answer's bubble.
                    assert answer["tools"] == [{"name": "write_note", "arguments": tool_call_args}]

                # (3) The tool's effect is on disk in every ending, even when the turn
                # was dropped from history (disconnect). It ran exactly once.
                assert await anyio.Path(note).read_text(encoding="utf-8") == _NOTE_TEXT
                assert tool_calls == [_NOTE_TEXT]

                # (4) The same session takes the next message.
                hang.set()
                follow_up = await _read_wire(url, _NEXT_MESSAGE)
                assert follow_up.status == 200
                assert follow_up.kinds() == ["content", "done"]
                assert follow_up.after_done == []
                assert follow_up.content == _NEXT_REPLY
        finally:
            hang.set()
            client_gone.set()
            with anyio.CancelScope(shield=True):
                await runner.cleanup()
            sock.close()

    # The next request carries exactly the history the ending left behind.
    sent = [m for m in bodies[2]["messages"] if m.get("role") != "system"]
    assert [m["role"] for m in sent] == next_request_roles
    # ``write_note`` is an unregistered tool, so its effect is recorded as uncertain.
    # A turn that kept that record (normal, error, stop) makes the next interactive
    # request append the reminder to the current user message ("未确认操作的提醒"
    # in session/AGENTS.md). The disconnect dropped the turn and its record, so
    # the next request is the bare message.
    if scenario == "client_disconnect":
        assert pending_reminder(raw) is None
        assert sent[-1]["content"] == _NEXT_MESSAGE
    else:
        reminder = pending_reminder(raw)
        assert reminder is not None
        assert [effect.tool for effect in reminder.listed] == ["write_note"]
        assert sent[-1]["content"] == f"{_NEXT_MESSAGE}\n\n{reminder.render()}"
        assert sent[-1]["content"].startswith(f"{_NEXT_MESSAGE}\n\n[Unconfirmed actions from earlier turns]")
    # The reminder is request-only: the stored follow-up row keeps the bare message,
    # and closes the window by recording which effects it listed.
    follow_row = next(row for row in reversed(await _read_rows(history)) if row.get("role") == "user")
    assert follow_row["content"] == _NEXT_MESSAGE
    if scenario == "client_disconnect":
        assert RECEIPT_DELIVERED_KEY not in follow_row
    else:
        first_row = next(row for row in raw if row.get("role") == "user")
        assert follow_row[RECEIPT_DELIVERED_KEY] == [item["id"] for item in first_row[TURN_EFFECTS_KEY]]
    assert (_QUESTION in [m.get("content") for m in sent]) is (scenario != "client_disconnect")
    assert (_PARTIAL in [m.get("content") for m in sent]) is (scenario == "user_stop")
    assert (_FINAL_REPLY in [m.get("content") for m in sent]) is (scenario == "normal")
    if final_reply is not None:
        assert [m["content"] for m in sent if m["role"] == "assistant" and m.get("content")] == [final_reply]
    _check_wire_is_legal(sent)
    # The tool did not run again for the follow-up.
    assert tool_calls == [_NOTE_TEXT]
    # Next turn appended its own two rows on top of what the ending left.
    final_raw = _without_system(_roles_of(await _read_rows(history)))
    assert final_raw == [*raw_after, "user", "assistant"]
    assert _displayed_roles(await _displayed(tmp_path, appdata)) == [*displayed_after, "user", "assistant"]
