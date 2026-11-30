"""Unit tests for the named steps of one ``SessionAgent.run`` turn.

Each step runs here without a socket: the AI stream is an in-memory async
iterator, and ``_dispatch_tools`` is driven with a prepared ``TurnState``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from psi_agent.session import side_effects
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.protocol import (
    AgentChunk,
    AgentError,
    AgentRunResult,
    AgentRunStatus,
    AgentStopCause,
    AiDelta,
)
from psi_agent.session.tool_convergence import REFUSAL_PREFIX
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry
from psi_agent.session.turn import RoundState, ToolCall, TurnMetrics, TurnState, assistant_message, parse_tool_call

pytestmark = pytest.mark.anyio


def _agent(tmp_path: Path, funcs: dict[str, Any] | None = None) -> SessionAgent:
    tools = {name: ToolFunction.from_callable(fn) for name, fn in (funcs or {}).items()}
    registry = ToolRegistry(files={"__test__": FileEntry(file_hash="", tools=tools, funcs=dict(funcs or {}))})
    return SessionAgent(
        ai_client=AiClient("http://127.0.0.1:9"),
        tool_registry=registry,
        conversation=Conversation(path=tmp_path / "histories" / "s.jsonl"),
    )


def _state(**overrides: Any) -> TurnState:
    fields: dict[str, Any] = {
        "kind": "chat",
        "start": 0,
        "reminder": None,
        "request_params": {},
        "after_turn_message": {},
        "metrics": TurnMetrics(turn_index=1),
    }
    return TurnState(**(fields | overrides))


async def _deltas(*items: AiDelta) -> AsyncIterator[AiDelta]:
    for item in items:
        yield item


async def _drain(gen: AsyncIterator[AgentChunk]) -> list[AgentChunk]:
    return [chunk async for chunk in gen]


def _call(name: str, arguments: str, call_id: str = "c1", index: int = 0) -> dict[str, Any]:
    return {"index": index, "id": call_id, "function": {"name": name, "arguments": arguments}}


# -- RoundState / parse_tool_call ---------------------------------------------


def test_tool_call_fragments_merge_by_index() -> None:
    rnd = RoundState()
    rnd.add_tool_call_deltas([{"index": 1, "id": "b", "function": {"name": "second", "arguments": "{"}}])
    rnd.add_tool_call_deltas([{"index": 0, "id": "a", "function": {"name": "first", "arguments": "{}"}}])
    rnd.add_tool_call_deltas([{"index": 1, "function": {"arguments": "}"}}])

    calls = rnd.tool_calls()

    assert [c["id"] for c in calls] == ["a", "b"]
    assert calls[1]["function"] == {"name": "second", "arguments": "{}"}


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ("{not json", "Error: Tool 'f' arguments must be valid JSON"),
        ("[1, 2]", "Error: Tool 'f' arguments must be a JSON object"),
    ],
)
def test_bad_arguments_become_an_error_instead_of_raising(arguments: str, error: str) -> None:
    call = parse_tool_call(_call("f", arguments))

    assert call == ToolCall("c1", "f", {}, error)


def test_assistant_message_omits_empty_fields() -> None:
    assert assistant_message("", "") == {"role": "assistant"}
    assert assistant_message("hi", "", [{"id": "x"}]) == {
        "role": "assistant",
        "content": "hi",
        "tool_calls": [{"id": "x"}],
    }


def test_finish_reports_the_result_and_tees_the_stop_cause() -> None:
    seen: list[AgentRunResult] = []
    state = _state(on_result=seen.append)
    state.model_turns = 3

    state.finish(AgentRunStatus.INCOMPLETE, AgentStopCause.MODEL_STOPPED, "length")

    assert seen == [AgentRunResult(AgentRunStatus.INCOMPLETE, AgentStopCause.MODEL_STOPPED, "length", 3)]
    assert state.metrics.stop_cause is AgentStopCause.MODEL_STOPPED


# -- _stream_reply --------------------------------------------------------------


async def test_stream_reply_accumulates_text_and_stops_at_tool_calls(tmp_path: Path) -> None:
    """The step returns at ``tool_calls`` without reading the rest of the stream."""
    agent = _agent(tmp_path)
    state = _state()
    read_after_tool_calls = False

    async def stream() -> AsyncIterator[AiDelta]:
        nonlocal read_after_tool_calls
        yield AiDelta(reasoning="think")
        yield AiDelta(content="Hel")
        yield AiDelta(content="lo", tool_calls=[{"index": 0, "id": "a", "function": {"name": "f", "arguments": "{}"}}])
        yield AiDelta(finish_reason="tool_calls")
        read_after_tool_calls = True
        yield AiDelta(content="ignored")

    chunks = await _drain(agent._stream_reply(state, stream(), sent_chars=10, round_no=1))

    assert [(c.content, c.reasoning) for c in chunks] == [(None, "think"), ("Hel", None), ("lo", None)]
    assert state.round.content == "Hello"
    assert state.round.reasoning == "think"
    assert state.round.finish_reason == "tool_calls"
    assert [c["function"]["name"] for c in state.round.tool_calls()] == ["f"]
    assert not read_after_tool_calls


async def test_stream_reply_raises_on_an_error_finish(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    state = _state()

    with pytest.raises(AgentError, match="upstream down"):
        await _drain(
            agent._stream_reply(
                state,
                _deltas(AiDelta(content="upstream down", finish_reason="error")),
                sent_chars=10,
                round_no=1,
            )
        )
    assert state.metrics.had_error_chunk


async def test_stream_reply_records_the_compaction_signal(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    state = _state()

    await _drain(
        agent._stream_reply(
            state,
            _deltas(
                AiDelta(content="done", finish_reason="stop"),
                AiDelta(
                    finish_reason="compaction_needed",
                    compaction_needed=True,
                    prompt_tokens=900,
                    compaction_threshold=800,
                ),
            ),
            sent_chars=10,
            round_no=1,
        )
    )

    assert state.round.finish_reason == "stop"
    assert (state.round.compaction_needed, state.round.compaction_prompt_tokens) == (True, 900)
    assert state.round.compaction_threshold == 800


# -- _admit_tool_call -------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (ToolCall("c", "", {}), "Error: empty tool call name"),
        (ToolCall("c", "f", {}, "Error: bad args"), "Error: bad args"),
        (ToolCall("c", "f", {"x": 1}), None),
    ],
)
def test_admit_tool_call_decides_before_execution(tmp_path: Path, call: ToolCall, expected: str | None) -> None:
    assert _agent(tmp_path)._admit_tool_call(_state(), call) == expected


def test_admit_tool_call_applies_the_convergence_refusal(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    state = _state()
    for _ in range(state.convergence.repeat_limit):
        state.convergence.record("f", {"q": 1}, "same")

    refusal = agent._admit_tool_call(state, ToolCall("c", "f", {"q": 1}))

    assert refusal is not None
    assert refusal.startswith(REFUSAL_PREFIX)


# -- _dispatch_tools ----------------------------------------------------------------


async def test_dispatch_runs_admitted_calls_and_writes_rows_in_call_order(tmp_path: Path) -> None:
    ran: list[str] = []

    async def echo(text: str) -> str:
        """Echo text.

        Args:
            text: The text.
        """
        ran.append(text)
        return f"echo:{text}"

    agent = _agent(tmp_path, {"echo": echo})
    state = _state()
    state.round.tool_call_parts = {
        0: _call("echo", '{"text": "a"}', "c0"),
        1: _call("missing", "{}", "c1", 1),
        2: _call("echo", "not json", "c2", 2),
    }

    chunks = await _drain(agent._dispatch_tools(state))

    assert ran == ["a"]
    tool_rows = [m for m in agent._conversation.messages if m["role"] == "tool"]
    assert [(r["tool_call_id"], r["content"]) for r in tool_rows] == [
        ("c0", "echo:a"),
        ("c1", "Error: Tool 'missing' not found"),
        ("c2", "Error: Tool 'echo' arguments must be valid JSON"),
    ]
    assert [c.kind for c in chunks] == ["tool_call"] * 3 + ["tool_result"] * 3
    assert agent._conversation.messages[0]["tool_calls"][0]["id"] == "c0"
    assert state.metrics.tool_calls == 3
    assert agent._conversation.committed_count == len(agent._conversation.messages)


async def test_a_refused_call_never_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``_admit_tool_call`` is the single gate: a refusal there means the tool is not called."""
    ran: list[str] = []

    async def send(to: str) -> str:
        """Send.

        Args:
            to: Recipient.
        """
        ran.append(to)
        return "sent"

    agent = _agent(tmp_path, {"send": send})
    monkeypatch.setattr(
        SessionAgent,
        "_admit_tool_call",
        lambda self, state, call: "Error: denied" if call.name == "send" else None,
    )
    state = _state()
    state.round.tool_call_parts = {0: _call("send", '{"to": "x"}')}

    await _drain(agent._dispatch_tools(state))

    assert ran == []
    assert agent._conversation.messages[-1]["content"] == "Error: denied"


async def test_execute_tool_turns_an_exception_into_text_and_an_uncertain_effect(tmp_path: Path) -> None:
    async def explode() -> str:
        """Explode."""
        raise RuntimeError("boom")

    agent = _agent(tmp_path, {"explode": explode})
    token = side_effects.begin_turn()
    try:
        result = await agent._execute_tool("explode", {})
        payload = side_effects.current_effect_payload()
    finally:
        side_effects.end_turn(token)

    assert result == "Error executing tool 'explode': boom"
    assert side_effects.payload_has_uncertain_effect(payload)
