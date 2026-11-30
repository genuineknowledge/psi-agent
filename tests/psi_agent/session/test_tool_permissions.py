from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp.test_utils import TestClient, TestServer

from psi_agent.gateway.server import create_core_app
from psi_agent.protocol import REASONING_KIND_APPROVAL
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._manager import _wait_socket
from psi_agent.runtime._router_manager import RouterManager
from psi_agent.runtime._session_manager import SessionInfo, SessionManager, _SessionEntry
from psi_agent.runtime._title_manager import TitleManager
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.protocol import AgentChunk
from psi_agent.session.server import serve_session
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_permissions import ToolPermissions
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry
from psi_agent.session.turn import TurnMetrics, TurnState
from tests._socket_dir import socket_in


async def write_file(path: str) -> str:
    """Write a file.

    Args:
        path: Where.
    """
    RAN.append(path)
    return f"wrote {path}"


RAN: list[str] = []


@pytest.fixture(autouse=True)
def _reset() -> None:
    RAN.clear()


def _agent(tmp_path: Path, permissions: ToolPermissions | None = None, **kwargs: Any) -> SessionAgent:
    tools = {"write_file": ToolFunction.from_callable(write_file)}
    registry = ToolRegistry(files={"t": FileEntry(file_hash="", tools=tools, funcs={"write_file": write_file})})
    return SessionAgent(
        ai_client=AiClient("http://127.0.0.1:9"),
        tool_registry=registry,
        conversation=Conversation(path=tmp_path / "h.jsonl"),
        permissions=permissions,
        **kwargs,
    )


def _state(kind: str = "chat", *, approvals: bool = True) -> TurnState:
    state = TurnState(
        kind=kind,
        start=0,
        reminder=None,
        request_params={"approvals": True} if approvals else {},
        after_turn_message={},
        metrics=TurnMetrics(turn_index=1),
    )
    state.round.tool_call_parts = {
        0: {"id": "c0", "type": "function", "function": {"name": "write_file", "arguments": '{"path": "a.txt"}'}}
    }
    return state


def _tool_rows(agent: SessionAgent) -> list[str]:
    return [m["content"] for m in agent._conversation.messages if m["role"] == "tool"]


async def _dispatch(agent: SessionAgent, on_chunk: Any = None, state: TurnState | None = None) -> list[AgentChunk]:
    chunks: list[AgentChunk] = []
    async for chunk in agent._dispatch_tools(state or _state()):
        chunks.append(chunk)
        if on_chunk is not None:
            await on_chunk(chunk)
    return chunks


# -- rules -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "name", "expected"),
    [
        ("", "anything", "allow"),
        ("bash=ask", "bash", "ask"),
        ("bash=ask", "write_file", "allow"),
        ("delete_*=deny,*=ask", "delete_file", "deny"),
        ("delete_*=deny,*=ask", "read_file", "ask"),
        ("read=allow,*=deny", "read", "allow"),
        ({"write_*": "deny"}, "write_file", "deny"),
    ],
)
def test_first_matching_rule_wins_and_star_sets_the_default(spec: Any, name: str, expected: str) -> None:
    assert ToolPermissions.parse(spec).rule_for(name) == expected


@pytest.mark.parametrize("spec", ["bash", "bash=maybe", "=deny"])
def test_a_malformed_rule_is_rejected(spec: str) -> None:
    with pytest.raises(ValueError, match="permission rule"):
        ToolPermissions.parse(spec)


def test_a_sync_permission_hook_is_rejected() -> None:
    def hook(name: str, args: dict[str, Any]) -> str:
        return "deny"

    untyped: Any = hook
    with pytest.raises(TypeError, match="async"):
        ToolPermissions().with_hook(untyped)


# -- dispatch ----------------------------------------------------------------------


async def test_no_rules_runs_the_tool_as_before(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    chunks = await _dispatch(agent)

    assert RAN == ["a.txt"]
    assert _tool_rows(agent) == ["wrote a.txt"]
    assert REASONING_KIND_APPROVAL not in [c.kind for c in chunks]


async def test_deny_never_runs_the_tool_and_tells_the_model(tmp_path: Path) -> None:
    agent = _agent(tmp_path, ToolPermissions.parse("write_*=deny"))
    await _dispatch(agent)

    assert RAN == []
    (row,) = _tool_rows(agent)
    assert "not permitted" in row


@pytest.mark.parametrize(("approve", "ran"), [(True, ["a.txt"]), (False, [])])
async def test_ask_through_an_in_process_approver(tmp_path: Path, approve: bool, ran: list[str]) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []

    async def approver(name: str, args: dict[str, Any]) -> bool:
        asked.append((name, args))
        return approve

    agent = _agent(tmp_path, ToolPermissions.parse("write_file=ask", approver=approver))
    await _dispatch(agent)

    assert asked == [("write_file", {"path": "a.txt"})]
    assert ran == RAN
    if not approve:
        assert "declined" in _tool_rows(agent)[0]


@pytest.mark.parametrize(("approve", "ran"), [(True, ["a.txt"]), (False, [])])
async def test_ask_over_the_channel_waits_for_the_answer(tmp_path: Path, approve: bool, ran: list[str]) -> None:
    agent = _agent(tmp_path, ToolPermissions.parse("write_file=ask"))

    async def answer(chunk: AgentChunk) -> None:
        if chunk.kind == REASONING_KIND_APPROVAL:
            request = json.loads(chunk.tool_args or "{}")
            assert request["tool"] == "write_file"
            assert request["args"] == {"path": "a.txt"}
            assert RAN == [], "the tool must not start before the answer"
            assert agent.answer_approval(request["id"], approve)
            assert not agent.answer_approval(request["id"], approve), "an answer counts once"

    with anyio.fail_after(5):
        chunks = await _dispatch(agent, answer)

    assert [c.kind for c in chunks].count(REASONING_KIND_APPROVAL) == 1
    assert ran == RAN
    assert agent._approvals == {}


@pytest.mark.parametrize(
    "state",
    [_state(approvals=False), _state("schedule.silent"), _state("trigger.silent")],
    ids=["channel-cannot-answer", "schedule", "trigger"],
)
async def test_ask_is_refused_at_once_when_nobody_can_answer(tmp_path: Path, state: TurnState) -> None:
    agent = _agent(tmp_path, ToolPermissions.parse("write_file=ask"))
    with anyio.fail_after(5):
        chunks = await _dispatch(agent, state=state)

    assert REASONING_KIND_APPROVAL not in [c.kind for c in chunks]
    assert RAN == []
    assert "no way to ask" in _tool_rows(agent)[0]


async def test_the_approvals_flag_stays_out_of_the_model_request(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    state = _state()
    state.request_params["temperature"] = 0.2
    assembled = await agent._assemble_request(state, 0)

    assert "approvals" not in assembled.body
    assert assembled.body["temperature"] == 0.2


async def test_an_unanswered_request_is_withdrawn_when_the_turn_ends(tmp_path: Path) -> None:
    agent = _agent(tmp_path, ToolPermissions.parse("write_file=ask"))
    gen = agent._dispatch_tools(_state())
    async for chunk in gen:
        if chunk.kind == REASONING_KIND_APPROVAL:
            break
    await gen.aclose()

    assert agent._approvals == {}
    assert RAN == []


async def test_a_pack_hook_overrides_the_rules(tmp_path: Path) -> None:
    async def tool_permission(name: str, args: dict[str, Any]) -> str | None:
        return "deny" if args.get("path", "").endswith(".txt") else None

    agent = _agent(tmp_path, system_prompt=SystemPrompt(tool_permission=tool_permission))
    await _dispatch(agent)

    assert RAN == []
    assert "not permitted" in _tool_rows(agent)[0]


# -- over HTTP: the Session route and the Gateway route that forwards to it ---------


async def test_the_gateway_forwards_an_answer_to_the_waiting_session(tmp_path: Path, sock_dir: str) -> None:
    agent = _agent(tmp_path, ToolPermissions.parse("write_file=ask"))
    socket = socket_in(sock_dir, "chan.sock")
    aim = AIManager(_prefix="perm-test", _tg=None)
    rm = RouterManager(_aim=aim, _prefix="perm-test", _tg=None)
    sm = SessionManager(_aim=aim, _prefix="perm-test", _tg=None, _rm=rm)
    info = SessionInfo(id="s1", backend_type="ai", backend_id="a", workspace=str(tmp_path), channel_socket=socket)
    sm._entries["s1"] = _SessionEntry(scope=anyio.CancelScope(), info=info)
    gateway = TestClient(TestServer(await create_core_app(aim, sm, TitleManager(), rm, appdata=str(tmp_path))))

    async def answer(chunk: AgentChunk) -> None:
        if chunk.kind != REASONING_KIND_APPROVAL:
            return
        request_id = json.loads(chunk.tool_args or "{}")["id"]
        bad = await gateway.post(f"/sessions/s1/approvals/{request_id}", json={"approve": "yes"})
        assert bad.status == 400
        unknown = await gateway.post("/sessions/s1/approvals/nope", json={"approve": True})
        assert unknown.status == 404
        resp = await gateway.post(f"/sessions/s1/approvals/{request_id}", json={"approve": True})
        assert resp.status == 200, await resp.text()

    async with anyio.create_task_group() as tg, gateway:
        tg.start_soon(partial(serve_session, channel_socket=socket, agent=agent))
        await _wait_socket(socket)
        with anyio.fail_after(10):
            await _dispatch(agent, answer)
        tg.cancel_scope.cancel()

    assert RAN == ["a.txt"]
