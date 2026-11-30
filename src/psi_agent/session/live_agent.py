"""Reach the live ``SessionAgent`` from work that outlived the turn that started it.

Some work cannot finish inside the turn that began it. An OAuth-style authorization
is the standard case: the code comes back only when the user gets around to tapping
"approve", so the wait is handed to a background task and the turn ends (waiting
inside a turn instead reads to the user as "the bot is dead"). When that task finally
succeeds, the thing the user actually asked for — creating the document under their
own account — is still undone, and there is no turn left to do it in: the background
task has no tool loop, no model, no conversation.

Sending a plain "authorization succeeded" message from the background does not close
that gap. It
tells the user something happened while leaving the original request unexecuted, and
the bot's own message never re-enters the session, so nothing picks the work back up.
What is needed is a **turn** — the model, its tools and the prior conversation — begun
from outside any turn.

This module is the narrow seam for that. ``SessionAgent`` registers itself per session
id while it serves, and out-of-band work looks it up and calls
:func:`resume_session_turn`, which takes the agent's turn lock and runs one ordinary
turn carrying a structured message. It is deliberately **not** a general "run agent
from anywhere" facility:

- **Keyed by session id, not global.** Gateway runs many Sessions in one process; a
  process-wide "current agent" would resume whichever session registered last. The
  caller passes the id it already has from ``runtime_context.get_session_id()``.
- **Registration is tied to serving.** ``register`` returns a context manager, so an
  agent stops being reachable when its server stops. A stale handle would resume a
  conversation nobody is listening to.
- **The turn takes the lock like any other.** Resuming is not privileged: if a real
  user turn is in flight, the resume waits for it. Skipping the lock would interleave
  two turns writing the same conversation.

Delivery of the **answer** is the caller's job, done from inside the resumed turn by
calling the normal tools: no Channel is streaming this turn, so a resumed turn that
wants to speak must send a message as a tool call, exactly as a scheduled task does.

The **process** is a separate question, and chunks are not nothing: they exist here,
in this frame. Dropping them makes every resumed turn structurally silent — a user
watching an unchanged screen for the whole turn while it creates a table and writes
rows. So ``resume_session_turn`` takes an optional ``on_chunk`` and hands them over;
whoever resumed decides whether it can render them (an authorization path can render
into a progress card it sends itself). This stays a callback rather
than a returned stream because the resume must still be driven to completion *here* —
a caller that forgot to iterate would silently execute nothing.

Because nobody is streaming it, a resumed turn is also **not a chat bubble**: its rows
carry ``trigger.silent`` provenance, like every other out-of-band turn (see ``kind``
defaults below).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import aclosing, contextmanager
from typing import TYPE_CHECKING, Any

from loguru import logger

from psi_agent.protocol import REASONING_KIND_TOOL_CALL
from psi_agent.session.history_display import KIND_TRIGGER_SILENT, with_kind

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psi_agent.session.agent import SessionAgent

_live_agents: dict[str, SessionAgent] = {}


@contextmanager
def register(session_id: str, agent: SessionAgent) -> Iterator[None]:
    """Make *agent* reachable as *session_id* for as long as the block runs.

    Empty ids are ignored rather than sharing one slot: a resume must land on the
    conversation it came from, and "" would collide across sessions.
    """
    key = session_id.strip()
    if not key:
        yield
        return
    _live_agents[key] = agent
    logger.debug(f"Live agent registered for session {key!r}")
    try:
        yield
    finally:
        if _live_agents.get(key) is agent:
            del _live_agents[key]
        logger.debug(f"Live agent unregistered for session {key!r}")


def get(session_id: str) -> SessionAgent | None:
    """The live agent serving *session_id*, or ``None`` if nothing is serving it."""
    return _live_agents.get(session_id.strip())


def reset_all() -> None:
    """Testing hook: forget every registration."""
    _live_agents.clear()


async def resume_session_turn(
    session_id: str,
    content: str,
    *,
    kind: str = KIND_TRIGGER_SILENT,
    on_chunk: Callable[[Any], Awaitable[None]] | None = None,
    on_turn_output: Callable[[str, frozenset[str]], Awaitable[None]] | None = None,
) -> bool:
    """Run one ordinary turn on *session_id* carrying *content*; ``True`` if it ran.

    ``False`` means no live agent is serving that id — the caller must then fall back
    to whatever it can do without a turn (typically a plain notification), because the
    work will otherwise be silently dropped.

    The turn is driven to completion here: ``run`` is a generator, so an un-iterated
    stream would execute nothing at all. Without ``on_chunk`` the chunks are drained and
    dropped — nothing is streaming them anywhere, so the turn must deliver its own
    output via tools (see the module docstring).

    ``on_chunk`` is the one seam out of that drain, for a caller that *can* render
    progress from outside the turn (an authorization resume can, into a card
    it owns). It is handed every chunk in order, awaited inline so the render stays in
    step with the stream. **Its exceptions are swallowed with a WARNING**: this turn is
    doing the user's actual work — by the time a render fails it may already be creating
    the table it was authorized for — and a failed progress card must not roll that
    back. Delivery also continues after a failure: one bad render is not a reason for
    the card to stop moving for the rest of a long turn. ``CancelledError`` is not
    an ``Exception`` and still propagates, so a cancelled resume stays cancelled.

    ``on_turn_output`` is the other seam, and it exists because of a hole this module had:
    a silent turn's assistant text has **no delivery channel at all** — nobody is streaming
    it — so a model that answers in prose instead of calling a send tool produces a reply
    that reaches no one, while its progress card happily reports "done, sent separately".
    The kernel reports the facts (the text it produced, the tools it called) and the caller
    decides whether to deliver; tool names are a product-surface concept and do not belong here.

    ``kind`` defaults to ``trigger.silent`` (deliberately): a resume is an out-of-band turn,
    exactly like a trigger or a silent schedule, so neither its injected ``<event>``
    block nor its reply may surface as a chat bubble in Gateway ``/history``. ``chat``
    would leak the raw instruction block into the transcript as if the user had typed
    it, and would double the reply the turn already delivered through a tool. Callers
    wanting the reply in the Web Console pass ``trigger.display`` deliberately.
    """
    agent = get(session_id)
    if agent is None:
        logger.warning(f"No live agent for session {session_id!r}; cannot resume a turn")
        return False

    message = with_kind({"role": "user", "content": content}, kind)
    logger.info(f"Resuming a turn on session {session_id!r} ({len(content)} chars, kind={kind!r})")
    # Take the same guard a Channel turn takes (``turn_lock``: the session lock plus
    # the deferred compaction it owes on release): a resume is an ordinary turn and must
    # not interleave with one that is already writing this conversation. ``aclosing``
    # rather than a bare ``finally: aclose()``: the agent loop's own cleanup (rollback /
    # commit) must run before this frame unwinds — the ordering every other
    # ``agent.run`` call site uses.
    text_parts: list[str] = []
    tool_names: set[str] = set()
    async with agent.turn_lock(), aclosing(agent.run(message, response_kind=kind)) as chunks:
        async for chunk in chunks:
            if getattr(chunk, "kind", None) == REASONING_KIND_TOOL_CALL:
                called = str(getattr(chunk, "tool_name", "") or "").strip()
                if called:
                    tool_names.add(called)
            text = getattr(chunk, "content", None)
            if isinstance(text, str) and text:
                text_parts.append(text)
            if on_chunk is None:
                continue
            try:
                await on_chunk(chunk)
            except Exception as exc:
                logger.warning(f"Resume chunk callback failed on session {session_id!r}: {exc!r}")
    logger.info(f"Resumed turn on session {session_id!r} finished")
    if on_turn_output is not None:
        produced = "".join(text_parts)
        if produced.strip():
            try:
                await on_turn_output(produced, frozenset(tool_names))
            except Exception as exc:  # a delivery failure must not turn "this turn finished" into a failure
                logger.warning(f"Resume output callback failed on session {session_id!r}: {exc!r}")
    return True


def resume_payload(event: str, fields: dict[str, Any]) -> str:
    """Render a resume message the model reads as an event, not as user speech.

    Tagged and structured on purpose: the model has to be able to tell "the thing you
    were waiting for happened, carry on" apart from a person typing, and a bare
    sentence in the user role is indistinguishable from the latter.
    """
    lines = [f"<{event}>"]
    lines += [f"{key}: {value}" for key, value in fields.items() if str(value).strip()]
    lines.append(f"</{event}>")
    return "\n".join(lines)
