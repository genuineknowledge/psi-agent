"""Per-task session / path identity for in-process **workspace tool** calls.

Gateway runs many Sessions in one process, so ``sys.argv`` is the gateway CLI
and cannot identify which Session is executing a tool.

**Scope (keep narrow — see ``session/AGENTS.md``):**

- **Writers**: only ``SessionAgent.run`` and ``SessionAgent.handle_event`` via
  ``runtime_scope``.
- **Readers**: workspace tools only (``get_session_id`` / ``get_workspace`` /
  ``get_agent`` / ``get_surface`` / ``get_sender_id``). Framework code must use
  explicit ``workspace_path`` / ``agent_path`` / ``Conversation.session_id``, not
  these getters.
- **Do not** stuff AppData roots, credentials, or Gateway config into
  ContextVars; prefer DI / dataclass fields.

``SessionAgent.run`` enters ``runtime_scope`` for the duration of a turn;
``SessionAgent.handle_event`` enters it while matching and dispatching triggers.
Anyio tasks started from either context inherit the values.

**Where the session-id ContextVar actually lives:** ``psi_agent._session_context``
— a zero-in-project-dependency leaf module, because ``_logging.py`` interpolates
the id into every log line and importing *this* module would drag in
``session/__init__.py``, which imports ``_logging`` right back. The three
session-id names below are re-exports, so every existing
``from psi_agent.session.runtime_context import get_session_id`` keeps working
and there is still exactly one ContextVar. ``workspace`` / ``agent`` stay here:
nothing outside this layer reads them.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache

from psi_agent._session_context import (
    get_session_id,
    reset_session_id,
    session_id_scope,
    set_session_id,
)

_workspace: ContextVar[str] = ContextVar("psi_workspace", default="")
_agent: ContextVar[str] = ContextVar("psi_agent", default="")
# **Which surface** this turn came in from (currently ``"web"`` is the only
# non-empty value).
_surface: ContextVar[str] = ContextVar("psi_surface", default="")
# Filled only from the trusted leading context block, never from model text.
_sender: ContextVar[str] = ContextVar("psi_sender_id", default="")

_SURFACE_WEB = "web"

#: Deployment protocol of the client-context block. All three are injected by
#: the deployment; the kernel defaults are product-neutral.
#:
#: **The tag name is a cross-process wire protocol**: the writing side (the
#: channel process) and the parsing side (the gateway / session process) must
#: agree on one value, otherwise identity is lost **silently** -- the reader
#: gets no sender and write operations fall back to the bot identity without an
#: error. So a product surface's injection must cover every entry point of both
#: kinds of process, not just hang off one of the startup paths.
CONTEXT_TAG_ENV = "PSI_CLIENT_CONTEXT_TAG"
CONTEXT_SURFACE_KEY_ENV = "PSI_CLIENT_CONTEXT_SURFACE_KEY"
CONTEXT_SENDER_KEY_ENV = "PSI_CLIENT_CONTEXT_SENDER_KEY"
CONTEXT_CHAT_TYPE_KEY_ENV = "PSI_CLIENT_CONTEXT_CHAT_TYPE_KEY"
#: The product-neutral default tag. **Deliberately not the empty string**: an
#: empty tag would turn the block into ``<>…</>``, which is not "off" but a
#: malformed protocol -- the writer still prepends an unrecognizable block and
#: the parser still fails to match, and that failure shape is harder to
#: diagnose than a default that does not match. With no product surface
#: injecting a value, this generic name is used and the writing and reading
#: sides remain consistent with each other.
DEFAULT_CONTEXT_TAG = "client_context"
DEFAULT_SURFACE_KEY = "surface"
DEFAULT_SENDER_KEY = "sender_id"
DEFAULT_CHAT_TYPE_KEY = "chat_type"


@dataclass(frozen=True)
class ClientContextSpec:
    """One deployment's client-context block shape (tag + field names)."""

    open_tag: str
    close_tag: str
    surface_key: str
    sender_key: str
    chat_type_key: str = DEFAULT_CHAT_TYPE_KEY


def client_context_spec() -> ClientContextSpec:
    """Resolve the block shape from env on each call (tests can monkeypatch it)."""
    tag = (os.environ.get(CONTEXT_TAG_ENV) or DEFAULT_CONTEXT_TAG).strip().strip("<>") or DEFAULT_CONTEXT_TAG
    surface_key = (os.environ.get(CONTEXT_SURFACE_KEY_ENV) or DEFAULT_SURFACE_KEY).strip() or DEFAULT_SURFACE_KEY
    sender_key = (os.environ.get(CONTEXT_SENDER_KEY_ENV) or DEFAULT_SENDER_KEY).strip() or DEFAULT_SENDER_KEY
    chat_type_key = (
        os.environ.get(CONTEXT_CHAT_TYPE_KEY_ENV) or DEFAULT_CHAT_TYPE_KEY
    ).strip() or DEFAULT_CHAT_TYPE_KEY
    return ClientContextSpec(f"<{tag}>", f"</{tag}>", surface_key, sender_key, chat_type_key)


@lru_cache(maxsize=32)
def _field_line(key: str) -> re.Pattern[str]:
    """``key: value`` line matcher for one field name (cached per key)."""
    return re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*:[ \t]*([A-Za-z0-9_.-]+)[ \t]*$", re.MULTILINE)


def _leading_context_block(content: object, *, spec: ClientContextSpec | None = None) -> str:
    """Body of the client-context block at the **start** of the message; returns ``""`` if it cannot be read.

    Accepting only the start, and only the first block, is the trust boundary
    shared by both the surface and sender parsers: both entry points (Channel
    and the web application's route) prepend their own block, and the web
    application's route first **strips** any block the client sent before
    prepending the server-constructed one, so a block a user typed into the
    message body always comes after the trusted block and cannot impersonate it.
    """
    if not isinstance(content, str):
        return ""
    spec = spec or client_context_spec()
    text = content.lstrip()
    if not text.startswith(spec.open_tag):
        return ""
    end = text.find(spec.close_tag)
    if end < 0:
        return ""
    return text[len(spec.open_tag) : end]


def get_surface() -> str:
    """Which surface sent this turn -- ``"web"``, or ``""`` when undeclared.

    **An empty value means "not the web application"**: the existing paths
    (Channel / schedule / trigger / resumed runs) need not change a single
    character, and only the web application entry point has to declare itself
    explicitly. Every decision of the form "this only holds for a particular
    surface" should ask this rather than relying on the model to remember.

    Why it has to be carried in by the message: tools run inside Session, and
    the Session process cannot see the HTTP request -- the surface is a property
    of the **entry point**, and only the entry point knows it. The binding site
    is :func:`runtime_scope`, and the value is read by
    :func:`surface_of_message` out of the **trusted** leading block.
    """
    return _surface.get()


def surface_of_message(content: object) -> str:
    """Read ``surface:`` from the client-context block at the **start** of the message.

    Only the first block counts, and only if it is at the start. Both entry
    points put their block first -- Channel prepends its own header, and the web
    application's route first **strips** any block the client sent before
    prepending the server-constructed one -- so a block the user typed into the
    message body always comes after the trusted block and cannot impersonate it.
    """
    spec = client_context_spec()
    found = _field_line(spec.surface_key).search(_leading_context_block(content, spec=spec))
    return found.group(1).strip().lower() if found else ""


def get_sender_id() -> str:
    """The trusted upstream sender id for this turn, bound by :func:`runtime_scope`.

    ``""`` means the turn has no sender (schedule, trigger, CLI); callers fall back
    to acting as the bot.
    """
    return _sender.get()


def sender_of_message(content: object) -> str:
    """Read the sender field (``sender_id`` by default) from the client-context block at the **start** of the message.

    Same trust boundary as :func:`surface_of_message` (only the block at the
    start counts), because this is the **only** trustworthy source for "whose
    identity are we acting as": a ``user_key`` the model filled in itself is
    not trustworthy, and neither is a block the user typed into the message body
    (it comes after the trusted block).
    """
    spec = client_context_spec()
    found = _field_line(spec.sender_key).search(_leading_context_block(content, spec=spec))
    return found.group(1).strip() if found else ""


def chat_type_of_message(content: object) -> str:
    """Read ``chat_type`` (``p2p`` / ``group`` / ...) from the client-context block at the **start** of the message.

    Returns ``""`` when the field is absent.

    Same trust boundary as :func:`sender_of_message` (only the block at the
    start counts). The block from the web application's route carries no
    ``chat_type`` -- there is only ever the one person there, so the reader
    should treat ``""`` as "not a group chat".
    """
    spec = client_context_spec()
    found = _field_line(spec.chat_type_key).search(_leading_context_block(content, spec=spec))
    return found.group(1).strip().lower() if found else ""


def is_web_surface() -> bool:
    """Whether this turn was initiated from the web application."""
    return _surface.get() == _SURFACE_WEB


def get_workspace() -> str:
    """Workspace path for the current turn, or ``\"\"``."""
    return _workspace.get()


def get_agent() -> str:
    """Agent package path for the current turn, or ``\"\"``."""
    return _agent.get()


@contextmanager
def path_scope(*, workspace: str = "", agent: str = "") -> Iterator[None]:
    """Bind workspace + agent package paths for the current turn."""
    wt = _workspace.set(workspace.strip())
    at = _agent.set(agent.strip())
    try:
        yield
    finally:
        _workspace.reset(wt)
        _agent.reset(at)


@contextmanager
def runtime_scope(
    *, session_id: str, workspace: str = "", agent: str = "", surface: str = "", sender: str = ""
) -> Iterator[None]:
    """Bind session id + workspace + agent (+ surface + sender) for one turn or event dispatch."""
    st = _surface.set(surface.strip().lower())
    sd = _sender.set(sender.strip())
    try:
        with session_id_scope(session_id), path_scope(workspace=workspace, agent=agent):
            yield
    finally:
        _sender.reset(sd)
        _surface.reset(st)


# Explicit so the re-exports from ``_session_context`` are part of this module's
# advertised surface rather than looking like unused imports.
__all__ = [
    "ClientContextSpec",
    "chat_type_of_message",
    "client_context_spec",
    "get_agent",
    "get_sender_id",
    "get_session_id",
    "get_surface",
    "get_workspace",
    "is_web_surface",
    "path_scope",
    "reset_session_id",
    "runtime_scope",
    "sender_of_message",
    "session_id_scope",
    "set_session_id",
    "surface_of_message",
]
