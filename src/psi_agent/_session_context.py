"""ContextVar holding the current session id — the single definition, shared by the
logging and tool layers.

**Why this lives at the top level rather than inside ``session/``**: ``_logging.py``
needs to splice the session id into the log format, so it must be able to import this
ContextVar. ``session/runtime_context.py`` has no in-project dependencies of its own,
but importing it first executes ``psi_agent/session/__init__.py``, whose very first
statement is ``from psi_agent._logging import setup_logging`` — so ``_logging`` gets
imported back into itself before it has finished initializing, which is an immediate
ImportError. This is not a "just add a try" problem; the dependency direction is
backwards.

So the ContextVar is pushed down into a leaf module alongside ``_appdata`` /
``_sockets`` (no in-project dependencies), letting ``_logging`` import it directly;
``session/runtime_context`` re-exports it unchanged, so the public API is word for
word the same. **There is still exactly one definition** — having
``runtime_context`` register a getter with ``_logging`` at import time would also
break the cycle, but that kind of wiring degrades silently to "no session id" the
moment it is not executed.

For the conventions on who writes it and how far it can be read, see
``session/AGENTS.md``: conversation turns and event dispatch are bound by
``SessionAgent`` via ``runtime_scope``; ``ai/server.py`` binds once more **purely for
log attribution** (it is a standalone aiohttp handler and cannot see the caller's
ContextVar across the socket, so it rebinds from ``routing.session_id``).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_session_id: ContextVar[str] = ContextVar("psi_session_id", default="")

# Placeholder for a missing session id in the log format. Deliberately not the empty
# string: probe scripts split columns on ``|``, and an empty column would make "no
# session bound" and "this line has no session column" look identical.
LOG_SESSION_PLACEHOLDER = "-"


def get_session_id() -> str:
    """Return the session id bound to the current async context, or ``""`` if unbound."""
    return _session_id.get()


def set_session_id(session_id: str) -> Token[str]:
    """Bind *session_id* to the current context and return the reset token."""
    return _session_id.set(session_id.strip())


def reset_session_id(token: Token[str]) -> None:
    """Restore the previous ContextVar value."""
    _session_id.reset(token)


@contextmanager
def session_id_scope(session_id: str) -> Iterator[None]:
    """Bind *session_id* for the duration of the ``with`` block (holds across yields)."""
    token = set_session_id(session_id)
    try:
        yield
    finally:
        reset_session_id(token)


def log_session_field() -> str:
    """Session id as a log column — yields the placeholder, not an empty string, when unbound."""
    return _session_id.get() or LOG_SESSION_PLACEHOLDER


__all__ = [
    "LOG_SESSION_PLACEHOLDER",
    "get_session_id",
    "log_session_field",
    "reset_session_id",
    "session_id_scope",
    "set_session_id",
]
