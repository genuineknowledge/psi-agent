"""Public entry point for history display: message kinds, roles, truncation, handles.

How a stored history row is shown, and how an oversized tool result is cut
down, are kernel decisions -- Runtime projects ``/history`` from them and a
product line that renders the same rows differently produces two transcripts
for one conversation.  The implementation stays in
``psi_agent.session.history_display``.

The ``[SEND:]`` / ``[RECV:]`` marker readers come from
``psi_agent._send_markers``.  They belong with the rest of the transcript
markers: a caller that strips handles from a row usually also wants to know
which files that row delivered, and the two lived one import apart for no
reason.

**What this module deliberately does not export.**
``ELISION_HANDLE_TEMPLATE`` is the *render* format.  Callers wanted it for two
things, and both now have a named entry point: reading the handle back out of a
rendered string is :func:`parse_elision_handle`, and producing one is
:func:`render_elision_handle`.  Both live next to the template, so the pair
cannot drift from it.  Exporting the template instead would make its field list
(``kind`` / ``chars`` / ``label`` / ``sent`` / ``handle``) part of the public
contract and re-open exactly that drift.
"""

from __future__ import annotations

from psi_agent._send_markers import iter_recv_paths, iter_send_paths
from psi_agent.session.history_display import (
    ELISION_HANDLE_PREFIX,
    KIND_CHAT,
    KIND_COMPACTED,
    KIND_SCHEDULE_DISPLAY,
    KIND_SCHEDULE_SILENT,
    KIND_TRIGGER_DISPLAY,
    KIND_TRIGGER_SILENT,
    MAX_TOOL_RESULT_CHARS,
    compact_elision_handle,
    is_displayable_chat_message,
    is_schedule_chat,
    message_kind,
    normalize_kind,
    parse_elision_handle,
    render_elision_handle,
    strip_elision_handles,
    strip_evidence_markers,
    strip_transfer_markers,
    truncate_tool_result,
    wire_role,
    with_chat_type,
    with_kind,
)

__all__ = [
    "ELISION_HANDLE_PREFIX",
    "KIND_CHAT",
    "KIND_COMPACTED",
    "KIND_SCHEDULE_DISPLAY",
    "KIND_SCHEDULE_SILENT",
    "KIND_TRIGGER_DISPLAY",
    "KIND_TRIGGER_SILENT",
    "MAX_TOOL_RESULT_CHARS",
    "compact_elision_handle",
    "is_displayable_chat_message",
    "is_schedule_chat",
    "iter_recv_paths",
    "iter_send_paths",
    "message_kind",
    "normalize_kind",
    "parse_elision_handle",
    "render_elision_handle",
    "strip_elision_handles",
    "strip_evidence_markers",
    "strip_transfer_markers",
    "truncate_tool_result",
    "wire_role",
    "with_chat_type",
    "with_kind",
]
