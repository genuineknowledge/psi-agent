"""Per-turn volatile context, delivered at the tail of the request.

The system prompt is built once per Session and then reused verbatim, which
froze every "now" it contained: a Session opened on the 24th kept reporting the
24th for days, under whatever ``Time zone`` label happened to be correct at
build time. Re-rendering the prompt would fix the clock at the price of a full
workspace rescan per turn, and of a request prefix that never repeats — which
rules out prompt caching however it is configured. So the volatile block rides
on the turn's own user message instead. These tests pin that contract — where
the block lands, that it never rewrites a stored row, and the failure modes
that must degrade to "no block" rather than to a broken turn.
"""

from __future__ import annotations

import json
import socket as _s
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web

from psi_agent.runtime._history_manager import HistoryManager
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.history_display import TURN_CONTEXT_KEY, project_history_for_wire
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_registry import ToolRegistry


@pytest.mark.anyio
async def test_turn_context_rendered_from_builder() -> None:
    async def turn_context_builder() -> str:
        return "Date: 2026-07-29"

    sp = SystemPrompt(turn_context_fn=turn_context_builder)

    assert await sp.turn_context() == "Date: 2026-07-29"


@pytest.mark.anyio
async def test_no_builder_yields_no_block() -> None:
    assert await SystemPrompt().turn_context() == ""


@pytest.mark.anyio
async def test_turn_message_reaches_a_builder_that_asks_for_it() -> None:
    """Volatile text derived from the turn has to arrive here, not in the prompt.

    A learning profile keyed on this message, and advice attached to it, are
    per-turn by nature. Without the message on this path the only place they
    could be assembled is the prompt — the placement this whole mechanism
    exists to avoid.
    """
    seen: list[dict[str, Any] | None] = []

    async def turn_context_builder(user_message: dict[str, Any] | None = None) -> str:
        seen.append(user_message)
        return f"advice={(user_message or {}).get('supervisor_advice')}"

    sp = SystemPrompt(turn_context_fn=turn_context_builder)

    block = await sp.turn_context({"role": "user", "content": "hi", "supervisor_advice": {"focus": "depth"}})

    assert seen == [{"role": "user", "content": "hi", "supervisor_advice": {"focus": "depth"}}]
    assert block == "advice={'focus': 'depth'}"


@pytest.mark.anyio
async def test_builder_that_takes_no_message_is_called_unchanged() -> None:
    """Opt-in by signature: a pack that never asked for a message must not break."""

    async def turn_context_builder(*, agent_raw: str = "") -> str:
        return "Date: 2026-07-29"

    sp = SystemPrompt(turn_context_fn=turn_context_builder)

    assert await sp.turn_context({"role": "user", "content": "hi"}) == "Date: 2026-07-29"


@pytest.mark.anyio
async def test_builder_failure_degrades_to_no_block() -> None:
    """Losing a clock line beats losing the turn."""

    async def turn_context_builder() -> str:
        raise RuntimeError("workspace scan blew up")

    sp = SystemPrompt(turn_context_fn=turn_context_builder)

    assert await sp.turn_context() == ""


@pytest.mark.anyio
@pytest.mark.parametrize("bad", ["", "   ", None, 42])
async def test_unusable_builder_result_yields_no_block(bad: object) -> None:
    async def turn_context_builder() -> object:
        return bad

    sp = SystemPrompt(turn_context_fn=turn_context_builder)

    assert await sp.turn_context() == ""


@pytest.mark.anyio
async def test_ensure_does_not_touch_prompt_on_a_later_turn() -> None:
    """The prompt is the front of the request; nothing may rewrite it per turn."""

    async def builder() -> str:
        return "REBUILT"

    async def turn_context_builder() -> str:
        return "Date: 2026-07-29"

    sp = SystemPrompt(builder=builder, turn_context_fn=turn_context_builder)
    conv = Conversation(
        messages=[
            {"role": "system", "content": "STABLE PROMPT"},
            {"role": "user", "content": "hi"},
        ]
    )

    await sp.ensure(conv)

    assert conv.messages[0] == {"role": "system", "content": "STABLE PROMPT"}


@pytest.mark.anyio
async def test_checker_still_rebuilds_whole_prompt() -> None:
    async def builder() -> str:
        return "REBUILT"

    async def checker() -> bool:
        return True

    sp = SystemPrompt(builder=builder, checker=checker)
    conv = Conversation(
        messages=[
            {"role": "system", "content": "OLD"},
            {"role": "user", "content": "hi"},
        ]
    )

    await sp.ensure(conv)

    assert conv.messages[0]["content"] == "REBUILT"


@pytest.mark.anyio
async def test_builder_loaded_from_workspace(tmp_path: Path) -> None:
    systems_dir = tmp_path / "systems"
    await anyio.Path(str(systems_dir)).mkdir()
    await anyio.Path(str(systems_dir / "system.py")).write_text(
        "async def system_prompt_builder() -> str:\n"
        '    return "built"\n'
        "\n"
        "async def turn_context_builder() -> str:\n"
        '    return "Date: 2026-07-29"\n'
    )

    sp = await SystemPrompt.from_workspace(tmp_path, "test_session")

    assert await sp.turn_context() == "Date: 2026-07-29"


@pytest.mark.anyio
async def test_workspace_without_builder_yields_no_block(tmp_path: Path) -> None:
    systems_dir = tmp_path / "systems"
    await anyio.Path(str(systems_dir)).mkdir()
    await anyio.Path(str(systems_dir / "system.py")).write_text(
        'async def system_prompt_builder() -> str:\n    return "built"\n'
    )

    sp = await SystemPrompt.from_workspace(tmp_path, "test_session")

    assert await sp.turn_context() == ""


# -- wire projection -----------------------------------------------------------


def test_block_folds_in_after_the_message_body() -> None:
    """After, not before: a prefix would shift every byte of the turn."""
    projected = project_history_for_wire(
        [
            {"role": "system", "content": "PROMPT"},
            {"role": "user", "content": "what time is it", TURN_CONTEXT_KEY: "Date: 2026-07-29"},
        ]
    )

    assert projected[1] == {"role": "user", "content": "what time is it\n\nDate: 2026-07-29"}


def test_block_never_reaches_the_stored_row() -> None:
    """Storing it out-of-band is the whole point — the row must stay as written."""
    stored: list[dict[str, Any]] = [
        {"role": "system", "content": "PROMPT"},
        {"role": "user", "content": "hi", TURN_CONTEXT_KEY: "Date: 2026-07-29"},
    ]

    project_history_for_wire(stored)

    assert stored[1] == {"role": "user", "content": "hi", TURN_CONTEXT_KEY: "Date: 2026-07-29"}


def test_earlier_turns_project_byte_identically() -> None:
    """Only the newest turn carries a block, so the request prefix is stable."""
    first = project_history_for_wire(
        [
            {"role": "system", "content": "PROMPT"},
            {"role": "user", "content": "turn one", TURN_CONTEXT_KEY: "Date: 2026-07-28"},
        ]
    )
    second = project_history_for_wire(
        [
            {"role": "system", "content": "PROMPT"},
            {"role": "user", "content": "turn one", TURN_CONTEXT_KEY: "Date: 2026-07-28"},
            {"role": "assistant", "content": "reply one"},
            {"role": "user", "content": "turn two", TURN_CONTEXT_KEY: "Date: 2026-07-29"},
        ]
    )

    assert second[: len(first)] == first


def test_empty_body_projects_to_the_block_alone() -> None:
    projected = project_history_for_wire([{"role": "user", "content": "", TURN_CONTEXT_KEY: "Date: 2026-07-29"}])

    assert projected[0]["content"] == "Date: 2026-07-29"


def test_multimodal_content_is_left_intact() -> None:
    """No single place to append to; dropping the block beats corrupting blocks."""
    blocks = [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "u"}}]
    projected = project_history_for_wire([{"role": "user", "content": blocks, TURN_CONTEXT_KEY: "Date: 2026-07-29"}])

    assert projected[0]["content"] == blocks
    assert TURN_CONTEXT_KEY not in projected[0]


def test_blank_block_is_not_folded_in() -> None:
    projected = project_history_for_wire([{"role": "user", "content": "hi", TURN_CONTEXT_KEY: "   "}])

    assert projected[0] == {"role": "user", "content": "hi"}


def test_block_folds_in_after_compaction_too() -> None:
    """Compaction rebuilds the list from a different branch of the projection."""
    projected = project_history_for_wire(
        [
            {"role": "system", "content": "PROMPT"},
            {"role": "user", "content": "old"},
            {"role": "compacted", "content": "summary"},
            {"role": "user", "content": "new", TURN_CONTEXT_KEY: "Date: 2026-07-29"},
        ]
    )

    assert projected[-1] == {"role": "user", "content": "new\n\nDate: 2026-07-29"}


# -- persistence: stored on the row, hidden from /history ------------------------


@pytest.mark.anyio
async def test_turn_context_is_persisted_on_its_row_but_not_displayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block is written to the turn's user row; ``/history`` hides it.

    Replaying an old row therefore sends the clock it had *when it was written*,
    which is what keeps every earlier turn byte-identical on the wire.
    """
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "metrics-appdata"))
    clocks = iter(["clock: X", "clock: Y"])

    async def turn_context_builder() -> str:
        return next(clocks)

    bodies: list[dict[str, Any]] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        chunk = {
            "id": "mock",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        }
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()

    appdata = tmp_path / "appdata"
    history = appdata / "histories" / "s.jsonl"
    await anyio.Path(history.parent).mkdir(parents=True)
    agent = SessionAgent(
        ai_client=AiClient(f"http://127.0.0.1:{sock.getsockname()[1]}"),
        tool_registry=ToolRegistry(),
        conversation=Conversation(path=history),
        system_prompt=SystemPrompt(turn_context_fn=turn_context_builder),
        appdata_root=str(appdata),
    )
    try:
        for question in ("first question", "second question"):
            async for _chunk in agent.run({"role": "user", "content": question}):
                pass
    finally:
        await runner.cleanup()

    # Raw JSONL: each user row carries the clock it was written with.
    text = await anyio.Path(history).read_text(encoding="utf-8")
    stored = [json.loads(line) for line in text.splitlines() if line.strip()]
    user_rows = [row for row in stored if row.get("role") == "user"]
    assert [row["content"] for row in user_rows] == ["first question", "second question"]
    assert [row[TURN_CONTEXT_KEY] for row in user_rows] == ["clock: X", "clock: Y"]

    # /history: the key is not projected, and the text is the bare question.
    shown = await HistoryManager().get(workspace=str(tmp_path / "ws"), session_id="s", appdata=str(appdata))
    shown_users = [row for row in shown if row.get("role") == "user"]
    assert [row["text"] for row in shown_users] == ["first question", "second question"]
    assert all(TURN_CONTEXT_KEY not in row for row in shown_users)

    # Wire: turn two replays turn one's row with the OLD clock, and the new clock rides on turn two.
    sent = [str(message["content"]) for message in bodies[1]["messages"] if message["role"] == "user"]
    assert sent == ["first question\n\nclock: X", "second question\n\nclock: Y"]
    assert all(TURN_CONTEXT_KEY not in message for message in bodies[1]["messages"])
    # And turn one's request carried exactly the same bytes for that row.
    assert [m["content"] for m in bodies[0]["messages"] if m["role"] == "user"] == ["first question\n\nclock: X"]
