"""The invoking Session's AI socket, readable by workspace tools while they run.

**Why this is its own module rather than living in ``session/agent.py``.**
The ContextVar needs three consumers: ``agent.py`` (sets it around the tool
batch), ``schedule_registry.py`` (sets it around a scheduled tool call), and
workspace tools (read it).  ``agent.py`` imports ``ScheduleRegistry`` at module
level, so ``schedule_registry.py`` cannot import ``agent.py`` back -- it used
``import_module("psi_agent.session.agent")._CURRENT_TOOL_AI_SOCKET`` at call
time to dodge the cycle, which traded an import error for a runtime
``AttributeError`` if the name ever moved.

This module imports nothing from the session package, so both sides can import
it at module level and the cycle does not arise.  The variable is private to
the module; the supported surface is ``current_tool_ai_socket`` (read) and
``tool_ai_socket_scope`` (write).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

__all__ = ["current_tool_ai_socket", "tool_ai_socket_scope"]

_CURRENT_TOOL_AI_SOCKET: ContextVar[str | None] = ContextVar(
    "psi_agent_current_tool_ai_socket",
    default=None,
)


def current_tool_ai_socket() -> str | None:
    """Return the invoking Session's AI socket while a workspace tool runs."""

    return _CURRENT_TOOL_AI_SOCKET.get()


@contextmanager
def tool_ai_socket_scope(socket: str | None) -> Iterator[None]:
    """Expose ``socket`` to ``current_tool_ai_socket`` for the duration of the block.

    A context manager rather than bare ``set`` / ``reset`` so the token cannot
    outlive its scope: every caller resets on the way out, including on an
    exception, which is what the hosts and the tests both want.  Nesting is
    fine -- each entry keeps its own token.
    """

    token = _CURRENT_TOOL_AI_SOCKET.set(socket)
    try:
        yield
    finally:
        _CURRENT_TOOL_AI_SOCKET.reset(token)
