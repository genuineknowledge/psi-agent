"""Public entry point for the per-turn runtime context (session / workspace / agent).

Product lines read this instead of ``psi_agent.session.runtime_context``: the
implementation stays where it is, this module is the supported name.

``get_session_id`` and the session-id writers are defined one level lower in
``psi_agent._session_context`` (a leaf module, so ``_logging`` can import it
without a cycle -- that module's docstring explains why).  Re-exported here so
callers need to know only one public name.
"""

from __future__ import annotations

from psi_agent.session.runtime_context import (
    ClientContextSpec,
    client_context_spec,
    get_agent,
    get_sender_id,
    get_session_id,
    get_surface,
    get_workspace,
    is_web_surface,
    path_scope,
    reset_session_id,
    runtime_scope,
    sender_of_message,
    session_id_scope,
    set_session_id,
    surface_of_message,
)

__all__ = [
    "ClientContextSpec",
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
