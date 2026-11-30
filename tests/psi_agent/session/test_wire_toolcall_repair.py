"""Dangling ``tool_calls`` repair in the AI-wire projection.

A stored history can lose a ``role=tool`` row (for example a ``splitlines``-based
loader that splits on line separators inside a JSON string) while keeping the assistant
``tool_calls`` row that announced it.  That sequence is illegal on the wire and
the provider rejects every later request, so the projection answers the missing
calls with synthetic failure results.  These tests pin the properties that make
the repair safe:

- a fully paired history projects byte for byte (no repair, no log);
- each missing result is replaced 1:1, in ``tool_calls`` order, right after its
  assistant row;
- nothing is deleted or reordered, so later ``tool_call_id`` pairings still line
  up and a partly answered batch only gains the missing rows;
- the repair exists only in the projected copy -- the JSONL is untouched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from loguru import logger

from psi_agent.session.conversation import Conversation
from psi_agent.session.history_display import (
    COMPACTED_COVERS_KEY,
    KIND_COMPACTED,
    MISSING_TOOL_RESULT_CONTENT,
    project_history_for_wire,
    project_history_with_sources,
)

_CALL_ID = "call_00_ET_Xt9NrK29ilUXRRNU5fv97828"


def _assistant_calls(*calls: tuple[str, str]) -> dict[str, object]:
    return {
        "role": "assistant",
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}
            for call_id, name in calls
        ],
    }


def _tool(call_id: str, name: str, content: str) -> dict[str, object]:
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content}


def _dangling_history() -> list[dict[str, object]]:
    """The production shape: an answered image call, then an unanswered read_pdf."""
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "read this CV"},
        _assistant_calls(("call_img", "chat_image_get")),
        _tool("call_img", "chat_image_get", '{"ok": true}'),
        _assistant_calls((_CALL_ID, "read_pdf")),
        {"role": "assistant", "content": "read it"},
    ]


def _capture_warnings() -> tuple[list[str], int]:
    records: list[str] = []
    sink_id = logger.add(lambda message: records.append(message.record["message"]), level="WARNING")
    return records, sink_id


def test_fully_paired_history_is_projected_unchanged() -> None:
    """Case a: a valid history must come back byte for byte, with no warning."""
    history = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        _assistant_calls(("call_a", "read_pdf")),
        _tool("call_a", "read_pdf", "page text"),
        _assistant_calls(("call_b", "read_doc")),
        _tool("call_b", "read_doc", "doc text"),
        {"role": "assistant", "content": "done"},
    ]
    records, sink_id = _capture_warnings()
    try:
        projected = project_history_for_wire(history)
    finally:
        logger.remove(sink_id)

    assert json.dumps(projected, ensure_ascii=False) == json.dumps(history, ensure_ascii=False)
    assert records == []


def test_one_dangling_call_gets_one_synthetic_result_right_after_it() -> None:
    """Case b: missing result -> one synthetic row, in position, exact shape."""
    records, sink_id = _capture_warnings()
    try:
        projected = project_history_for_wire(_dangling_history(), session_id="client-user-test")
    finally:
        logger.remove(sink_id)

    assert [row["role"] for row in projected] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]
    assert projected[3] == _tool("call_img", "chat_image_get", '{"ok": true}')
    assert projected[5] == {
        "role": "tool",
        "tool_call_id": _CALL_ID,
        "name": "read_pdf",
        "content": MISSING_TOOL_RESULT_CONTENT,
    }
    # Exactly one WARNING, naming the session, the tool and the count.
    assert len(records) == 1
    assert "client-user-test" in records[0]
    assert "read_pdf" in records[0]
    assert "missing=1" in records[0]


@pytest.mark.parametrize("answered", ["call_a", "call_b"])
def test_only_the_unanswered_calls_of_a_batch_are_synthesized(answered: str) -> None:
    """Case c: a partly answered batch gains only the missing rows."""
    calls = [("call_a", "read_pdf"), ("call_b", "read_doc")]
    history: list[dict[str, object]] = [
        {"role": "user", "content": "go"},
        _assistant_calls(*calls),
        _tool(answered, dict(calls)[answered], "real result"),
    ]
    projected = project_history_for_wire(history)

    tool_rows = [row for row in projected if row.get("role") == "tool"]
    # Both calls end up answered exactly once; no duplicate for the real one.
    assert sorted(str(row["tool_call_id"]) for row in tool_rows) == ["call_a", "call_b"]
    synthetic = [row for row in tool_rows if row["content"] == MISSING_TOOL_RESULT_CONTENT]
    other = "call_b" if answered == "call_a" else "call_a"
    assert [row["tool_call_id"] for row in synthetic] == [other]
    assert [row["tool_call_id"] for row in tool_rows if row["content"] == "real result"] == [answered]


def test_two_consecutive_gaps_are_both_repaired() -> None:
    """Case d: two unanswered rounds in a row each get their own synthetic row."""
    history: list[dict[str, object]] = [
        {"role": "user", "content": "go"},
        _assistant_calls(("call_1", "first_tool")),
        _assistant_calls(("call_2", "second_tool")),
        {"role": "assistant", "content": "done"},
    ]
    projected = project_history_for_wire(history)

    assert [row["role"] for row in projected] == ["user", "assistant", "tool", "assistant", "tool", "assistant"]
    assert projected[1]["tool_calls"][0]["id"] == "call_1"
    assert projected[2]["tool_call_id"] == "call_1"
    assert projected[3]["tool_calls"][0]["id"] == "call_2"
    assert projected[4]["tool_call_id"] == "call_2"


def test_history_without_tool_calls_is_untouched() -> None:
    """Case e: no ``tool_calls`` -> no repair, no warning, identical output."""
    history = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    records, sink_id = _capture_warnings()
    try:
        projected = project_history_for_wire(history)
    finally:
        logger.remove(sink_id)

    assert json.dumps(projected, ensure_ascii=False) == json.dumps(history, ensure_ascii=False)
    assert records == []


def test_compacted_projection_still_repairs_its_kept_tail() -> None:
    """The compaction return path runs the same repair, not only the plain one."""
    history: list[dict[str, object]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "old answer"},
        {"role": "compacted", "content": "summary", "kind": KIND_COMPACTED, COMPACTED_COVERS_KEY: 3},
        {"role": "user", "content": "new"},
        _assistant_calls((_CALL_ID, "read_pdf")),
        {"role": "assistant", "content": "final"},
    ]
    projected = project_history_for_wire(history, session_id="client-user-test")

    assert "summary" in str(projected[0]["content"])
    assert [row["role"] for row in projected] == ["system", "user", "assistant", "tool", "assistant"]
    assert projected[3] == {
        "role": "tool",
        "tool_call_id": _CALL_ID,
        "name": "read_pdf",
        "content": MISSING_TOOL_RESULT_CONTENT,
    }


@pytest.mark.anyio
async def test_synthetic_tool_row_never_reaches_the_jsonl(tmp_path: Path) -> None:
    """Case f: the repair is projection-only; disk and memory stay byte-identical."""
    path = tmp_path / "gap.jsonl"
    conversation = Conversation(messages=_dangling_history(), path=path)
    assert await conversation.save()
    on_disk = path.read_bytes()
    in_memory = json.dumps(conversation.messages, ensure_ascii=False)

    paired = project_history_with_sources(conversation.messages, session_id="client-user-test")
    projected = [row for row, _ in paired]

    synthetic = [row for row in projected if row.get("content") == MISSING_TOOL_RESULT_CONTENT]
    assert len(synthetic) == 1
    # Synthetic rows have no stored source, which is also what makes them
    # un-elidable for the budget layer (it skips ``source is None`` rows).
    assert next(source for row, source in paired if row.get("content") == MISSING_TOOL_RESULT_CONTENT) is None
    assert path.read_bytes() == on_disk
    assert json.dumps(conversation.messages, ensure_ascii=False) == in_memory
