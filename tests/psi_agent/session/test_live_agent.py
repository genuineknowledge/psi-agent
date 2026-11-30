from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import anyio
import pytest

from psi_agent.protocol import REASONING_KIND_TOOL_CALL
from psi_agent.session import live_agent
from psi_agent.session.agent import SessionAgent
from psi_agent.session.history_display import (
    KIND_TRIGGER_DISPLAY,
    KIND_TRIGGER_SILENT,
    is_displayable_chat_message,
    message_kind,
    with_kind,
)
from psi_agent.session.protocol import AgentChunk


class _FakeAgent:
    """Just enough SessionAgent for a resume: a turn lock and a chunk-yielding ``run``."""

    def __init__(self, *, block: anyio.Event | None = None, chunks: list[AgentChunk] | None = None) -> None:
        self._lock = anyio.Lock()
        self.turns: list[dict[str, Any]] = []
        self.response_kinds: list[str | None] = []
        self.closed = 0
        self._block = block
        self._chunks = chunks
        self.drains = 0

    @asynccontextmanager
    async def turn_lock(self) -> AsyncIterator[None]:
        """Mirror the real guard: hold the lock, then drain compaction off it.

        The fake has to grow this because a resume is an ordinary turn, and the
        real ``turn_lock`` is what makes "compaction is not charged to the next
        message" true for resumes too. ``drains`` records that the release-side
        step actually ran.
        """
        try:
            async with self._lock:
                yield
        finally:
            self.drains += 1

    def run(
        self,
        user_message: dict[str, Any],
        extra_params: dict[str, Any] | None = None,
        *,
        response_kind: str | None = None,
    ) -> AsyncGenerator[AgentChunk]:
        async def _gen() -> AsyncGenerator[AgentChunk]:
            try:
                if self._block is not None:
                    await self._block.wait()
                self.turns.append(user_message)
                self.response_kinds.append(response_kind)
                for chunk in self._chunks if self._chunks is not None else [AgentChunk(content="done")]:
                    yield chunk
            finally:
                # The real ``run`` does rollback/commit here; the count pins that the generator is closed explicitly.
                self.closed += 1

        return _gen()


def _as_agent(agent: _FakeAgent) -> SessionAgent:
    """The stand-in, typed as what ``register`` takes.

    ``live_agent`` deliberately annotates the real ``SessionAgent`` rather than a
    structural protocol — the seam is meant to stay narrow — so the fake is cast at that
    one boundary instead of widening the production signature for a test. Assertions keep
    using the concrete ``_FakeAgent``, which is where ``turns`` lives.
    """
    return cast("SessionAgent", agent)


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    live_agent.reset_all()
    yield
    live_agent.reset_all()


def test_register_is_scoped_to_the_block() -> None:
    """Registration shares the lifetime of serving: a stale handle would resume a conversation nobody hears."""
    agent = _FakeAgent()
    assert live_agent.get("s1") is None
    with live_agent.register("s1", _as_agent(agent)):
        assert live_agent.get("s1") is agent
    assert live_agent.get("s1") is None


def test_blank_session_ids_are_not_registered() -> None:
    """An empty id cannot share one slot: resume must land on the conversation it came from."""
    agent = _FakeAgent()
    with live_agent.register("   ", _as_agent(agent)):
        assert live_agent.get("") is None


def test_registrations_are_keyed_per_session() -> None:
    """One Gateway process hosts many Sessions: a global current agent would resume the last one registered."""
    first, second = _FakeAgent(), _FakeAgent()
    with live_agent.register("s1", _as_agent(first)), live_agent.register("s2", _as_agent(second)):
        assert live_agent.get("s1") is first
        assert live_agent.get("s2") is second


@pytest.mark.anyio
async def test_resume_runs_one_turn_carrying_the_content() -> None:
    """``run`` is a generator: not iterating it runs nothing, so the turn must be driven to the end."""
    agent = _FakeAgent()
    with live_agent.register("s1", _as_agent(agent)):
        ran = await live_agent.resume_session_turn("s1", "carry me")
    assert ran is True
    assert len(agent.turns) == 1
    assert agent.turns[0]["content"] == "carry me"
    assert agent.turns[0]["role"] == "user"


@pytest.mark.anyio
async def test_resume_is_out_of_band_and_never_a_chat_bubble() -> None:
    """Out-of-band turn: the injected block and the answer must not show as chat bubbles in /history.

    Passing ``chat`` would record the model-facing instruction as if the user typed it, and the answer would
    be a second bubble after the tools already said it (a double reply).
    """
    agent = _FakeAgent()
    with live_agent.register("s1", _as_agent(agent)):
        await live_agent.resume_session_turn("s1", "<auth_granted>\nuser_id: user-0001\n</auth_granted>")

    user_row = agent.turns[0]
    assert message_kind(user_row) == KIND_TRIGGER_SILENT
    assert agent.response_kinds == [KIND_TRIGGER_SILENT]
    assert is_displayable_chat_message(user_row) is False
    assistant_row = with_kind({"role": "assistant", "content": "文档建好了"}, KIND_TRIGGER_SILENT)
    assert is_displayable_chat_message(assistant_row) is False


@pytest.mark.anyio
async def test_resume_can_be_asked_to_surface_in_the_console() -> None:
    """To show the answer in the Web Console, display must be passed explicitly; not shown by default is deliberate."""
    agent = _FakeAgent()
    with live_agent.register("s1", _as_agent(agent)):
        await live_agent.resume_session_turn("s1", "x", kind=KIND_TRIGGER_DISPLAY)
    assert agent.response_kinds == [KIND_TRIGGER_DISPLAY]
    assert is_displayable_chat_message(with_kind({"role": "assistant", "content": "done"}, KIND_TRIGGER_DISPLAY))


@pytest.mark.anyio
async def test_resume_closes_the_agent_generator() -> None:
    """The agent loop's own cleanup (rollback/commit) must finish before this frame exits."""
    agent = _FakeAgent()
    with live_agent.register("s1", _as_agent(agent)):
        await live_agent.resume_session_turn("s1", "x")
    assert agent.closed == 1


@pytest.mark.anyio
async def test_resume_reports_false_when_nothing_is_serving() -> None:
    """Callers must be able to tell that resume was not possible; otherwise the work is dropped silently instead of
    falling back to a notification."""
    assert await live_agent.resume_session_turn("missing", "x") is False


@pytest.mark.anyio
async def test_resume_waits_for_an_in_flight_turn() -> None:
    """Resume is not privileged: skipping the turn lock would interleave two turns writing one conversation."""
    release = anyio.Event()
    agent = _FakeAgent(block=release)
    finished: list[str] = []

    async def _hold_the_lock() -> None:
        async with agent._lock:
            await release.wait()
            finished.append("holder")

    async def _resume() -> None:
        with live_agent.register("s1", _as_agent(agent)):
            await live_agent.resume_session_turn("s1", "second")
        finished.append("resume")

    with anyio.fail_after(3):
        async with anyio.create_task_group() as tg:
            tg.start_soon(_hold_the_lock)
            await anyio.sleep(0.05)  # let the lock holder acquire the lock first
            tg.start_soon(_resume)
            await anyio.sleep(0.05)
            assert finished == []  # resume is still waiting on the lock; no queue jumping
            release.set()

    assert finished == ["holder", "resume"]


@pytest.mark.anyio
async def test_resume_hands_every_chunk_to_on_chunk() -> None:
    """With ``on_chunk``, every chunk must be delivered; a dropped one is a missing piece of progress feedback.

    Failure shape: chunks already in ``resume_session_turn`` are drained and discarded, so the user sees no
    progress during the whole resume. The test checks order and count, not just that the callback ran:
    delivering only the first chunk would still satisfy the latter.
    """
    stream = [
        AgentChunk(reasoning="想一下", kind="thinking"),
        AgentChunk(reasoning="[Tool Call: lookup_api({})]", kind="tool_call", tool_name="lookup_api", tool_args="{}"),
        AgentChunk(reasoning="[Tool Result: ok]", kind="tool_result", tool_name="lookup_api"),
        AgentChunk(content="done"),
    ]
    agent = _FakeAgent(chunks=list(stream))
    seen: list[AgentChunk] = []

    async def _on_chunk(chunk: AgentChunk) -> None:
        seen.append(chunk)

    with live_agent.register("s1", _as_agent(agent)):
        ran = await live_agent.resume_session_turn("s1", "x", on_chunk=_on_chunk)

    assert ran is True
    assert seen == stream


@pytest.mark.anyio
async def test_a_failing_on_chunk_does_not_fail_the_resumed_turn() -> None:
    """A render failure must not take down the resumed turn's real work, which may already be creating tables.

    The callback exception is swallowed and logged at WARNING, later chunks are still delivered, and the
    turn completes and returns True.
    """
    agent = _FakeAgent(chunks=[AgentChunk(content="a"), AgentChunk(content="b")])
    seen: list[str | None] = []

    async def _boom(chunk: AgentChunk) -> None:
        seen.append(chunk.content)
        raise RuntimeError("render exploded")

    with live_agent.register("s1", _as_agent(agent)):
        ran = await live_agent.resume_session_turn("s1", "x", on_chunk=_boom)

    assert ran is True
    assert seen == ["a", "b"]
    assert len(agent.turns) == 1


@pytest.mark.anyio
async def test_resume_without_on_chunk_still_drains_the_stream() -> None:
    """Without a callback behavior is unchanged: ``run`` is a generator, and not iterating it runs nothing."""
    agent = _FakeAgent(chunks=[AgentChunk(content="a"), AgentChunk(content="b")])
    with live_agent.register("s1", _as_agent(agent)):
        assert await live_agent.resume_session_turn("s1", "x") is True
    assert len(agent.turns) == 1
    assert agent.closed == 1


def test_resume_payload_is_tagged_and_skips_blanks() -> None:
    """The label lets the model tell "the thing you waited for happened" from "someone is talking"."""
    rendered = live_agent.resume_payload("auth_granted", {"user_id": "user-0001", "detail": "", "status": "granted"})
    assert rendered.startswith("<auth_granted>")
    assert rendered.endswith("</auth_granted>")
    assert "user_id: user-0001" in rendered
    assert "status: granted" in rendered
    assert "detail" not in rendered


async def test_resume_reports_the_text_and_tools_so_a_silent_turn_is_not_a_black_hole() -> None:
    """Out-of-band turn text has no delivery channel: the kernel reports what was produced and which tools were called.

    It reports facts, not decisions: the kernel knows no pack's tool names, and the caller (the
    channel's authorization callback) decides whether to redeliver. Pinned here: text is joined in order
    with tool names reported, and nothing is reported when the turn said nothing.
    """
    agent = _FakeAgent(
        chunks=[
            AgentChunk(reasoning="先读文档", kind=REASONING_KIND_TOOL_CALL, tool_name="chat_doc_read"),
            AgentChunk(content="已经"),
            AgentChunk(content="建好了。"),
        ]
    )
    seen: list[tuple[str, frozenset[str]]] = []

    async def collect(text: str, tool_names: frozenset[str]) -> None:
        seen.append((text, tool_names))

    with live_agent.register("s1", _as_agent(agent)):
        assert await live_agent.resume_session_turn("s1", "carry on", on_turn_output=collect)

    assert seen == [("已经建好了。", frozenset({"chat_doc_read"}))]


async def test_resume_reports_nothing_when_the_turn_produced_no_text() -> None:
    agent = _FakeAgent(
        chunks=[
            AgentChunk(reasoning="发完了", kind=REASONING_KIND_TOOL_CALL, tool_name="chat_message_send"),
        ]
    )
    seen: list[str] = []

    async def collect(text: str, tool_names: frozenset[str]) -> None:
        seen.append(text)

    with live_agent.register("s1", _as_agent(agent)):
        assert await live_agent.resume_session_turn("s1", "carry on", on_turn_output=collect)

    assert seen == []
