from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import anyio
from loguru import logger

from psi_agent._appdata import resolve_appdata_root
from psi_agent._logging import setup_logging
from psi_agent.session.agent import AgentError, SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.event_protocol import (
    EventEnvelope,
    EventProtocolError,
    parse_event_envelope,
)
from psi_agent.session.history_display import (
    KIND_CHAT,
    EvidenceMarkerFilter,
    VisibleMarkerFilter,
    extract_recv_paths,
    extract_send_paths,
    is_displayable_chat_message,
    message_kind,
    strip_elision_handles,
    strip_evidence_markers,
    strip_transfer_markers,
    wire_role,
)
from psi_agent.session.live_agent import resume_payload, resume_session_turn
from psi_agent.session.mcp import parse_mcp_servers
from psi_agent.session.prompt_budget import PromptBudget
from psi_agent.session.protocol import DEFAULT_MAX_TOOL_ROUNDS, AgentChunk, AiDelta
from psi_agent.session.schedule_registry import ACTIVATE_ALL
from psi_agent.session.server import serve_session
from psi_agent.session.tool_ai_socket import current_tool_ai_socket, tool_ai_socket_scope
from psi_agent.session.tool_permissions import ToolPermissions

# Session's public facade. The history_display / schedule_registry names below
# are depended on by Runtime (runtime/_history_manager projects /history from
# them; runtime/_scheduler_manager / _session_manager use ACTIVATE_ALL to decide
# which schedules run). The dependency is deliberate -- Runtime's projection
# must match Session's on-disk semantics byte for byte, or the same history
# renders two different ways -- so this gives it a formal channel rather than
# leaving Runtime to import Session's internal modules directly. Existing
# import paths remain valid; this is an additional channel, not a
# forced migration.
#
# The host-facing names below (``AiClient`` / ``Conversation`` /
# ``PromptBudget`` / the chunk types / the event-envelope parser) let a product
# line hosting a Session avoid reaching into ``session.<module>`` for them.
# ``tool_ai_socket_scope`` is the write entry for the tool AI socket:
# ``current_tool_ai_socket`` can only be read, so without it a test and the
# kernel's own ``schedule_registry`` would poke the private ContextVar instead.
#
# ``resume_payload`` / ``resume_session_turn`` are named here rather than letting
# callers take the ``live_agent`` module object out of this package, which is how
# a product surface's authorization watcher would otherwise reach them.  Resuming a turn
# after it ended is kernel mechanism -- ``live_agent`` mentions a product surface
# only in prose, explaining the case that motivated it -- but a module object exports whatever happens to be in
# it, so ``register`` / ``get`` / ``reset_all`` came along silently.  Those three
# are the registry's own lifecycle, driven by the Session that owns it; a product
# line calling them would be re-parenting live turns behind the kernel's back.
__all__ = [
    "ACTIVATE_ALL",
    "DEFAULT_MAX_TOOL_ROUNDS",
    "KIND_CHAT",
    "AgentChunk",
    "AgentError",
    "AiClient",
    "AiDelta",
    "Conversation",
    "EventEnvelope",
    "EventProtocolError",
    "EvidenceMarkerFilter",
    "PromptBudget",
    "Session",
    "SessionAgent",
    "VisibleMarkerFilter",
    "current_tool_ai_socket",
    "extract_recv_paths",
    "extract_send_paths",
    "is_displayable_chat_message",
    "message_kind",
    "parse_event_envelope",
    "resume_payload",
    "resume_session_turn",
    "serve_session",
    "strip_elision_handles",
    "strip_evidence_markers",
    "strip_transfer_markers",
    "tool_ai_socket_scope",
    "wire_role",
]


@dataclass
class Session:
    """CLI entry point and orchestrator for the Session layer."""

    ai_socket: str
    channel_socket: str
    workspace: str = ""
    """User / legacy single-root directory. Empty → ``Path.cwd()``."""

    agent: str = ""
    """Agent package directory (tools / system).

    Empty → use *workspace* (backward compatible single-root behaviour).
    """

    appdata: str = ""
    """AppData memory root for history JSONL.

    Empty → ``PSI_APPDATA`` / ``platformdirs`` via ``resolve_appdata_root``.
    """

    active_schedules: str = ""
    """Schedules to fire, comma-separated; ``*`` = all. Default fires none."""

    deactive_schedules: str = ""
    """Schedule names excluded from the above, comma-separated; wins over it."""

    # Ceiling on agent-loop rounds per turn. Rationale for the value (and why
    # hitting it must be visible to the user) lives on DEFAULT_MAX_TOOL_ROUNDS
    # in session/protocol.py — kept there so all three entry points cite one
    # source instead of three drifting literals.
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    session_id: str | None = None
    verbose: bool = False

    mcp_servers: str = ""
    """MCP servers as JSON, name to config: ``{"fs": {"command": ["npx", "-y", "server-fs", "."]}}``.

    A config sets ``command`` (stdio) or ``url`` (streamable HTTP), plus optional ``env``,
    ``headers`` and ``prefix``. Tools are named ``<name>_<tool>``. Needs ``psi-agent[mcp]``."""

    tool_permissions: str = ""
    """Per-tool rules, first match wins: ``bash=ask,delete_*=deny,*=allow``. Empty falls back to
    ``PSI_TOOL_PERMISSIONS``, and with neither every tool is allowed.

    ``ask`` sends an approval request to the channel and waits for its answer."""

    resolved_agent_path: str = field(default="", init=False, repr=False)
    """The agent package directory this Session actually resolved and loaded from.

    Set once by :meth:`run`, before the Session serves, and never changed. Whoever
    needs to know which pack a running Session is on (``SessionManager``) must read this
    instead of resolving ``agent`` again: a symlinked pack path can be retargeted between
    two resolutions, and only this value is the directory the tools came from.
    """

    async def run(self) -> None:
        setup_logging(verbose=self.verbose)

        workspace_path = Path.cwd() if self.workspace == "" else Path(str(await anyio.Path(self.workspace).resolve()))
        agent_path = workspace_path if self.agent == "" else Path(str(await anyio.Path(self.agent).resolve()))
        self.resolved_agent_path = str(agent_path)
        appdata_root = self.appdata.strip()
        if not appdata_root:
            appdata_root = await resolve_appdata_root()
        # So process-wide mechanisms that have no Session handle to ask resolve to the
        # same root this Session writes history to.  ``metrics.record`` is the one that
        # made this necessary: it is a mechanism, not a component (see metrics.py's
        # docstring), so it takes no ``appdata`` argument and calls
        # ``resolve_appdata_root()`` bare — which ignores ``appdata:`` from config.yml
        # and lands on platformdirs.
        #
        # Without this export, ``metrics.record`` would write to the platformdirs
        # location even when config.yml sets ``appdata`` (histories would land in
        # ``appdata`` but ``{appdata}/metrics/`` would never appear). A Gateway process was
        # unaffected only because ``Gateway._run_with_appdata`` already does this same
        # export (gateway/__init__.py), and ``psi-agent run`` never goes through
        # Gateway. So this line closes an asymmetry between the two entry points, it
        # does not invent a new convention.
        #
        # Deliberately an export rather than threading ``appdata_root`` down to
        # ``metrics.record``'s two call sites: those sit in ``agent.py``'s turn loop and
        # the root is not a property of a turn. Making it a ``record()`` parameter also
        # means every future call site must remember to pass it, and forgetting is
        # silent — exactly the failure this is fixing.
        os.environ["PSI_APPDATA"] = appdata_root
        active = self._name_set(self.active_schedules)
        deactive = self._name_set(self.deactive_schedules)

        logger.info(f"Loading workspace from {workspace_path}")
        if agent_path != workspace_path:
            logger.info(f"Loading agent package from {agent_path}")
        # Says "AppData root", not "history root": since the export above, this one
        # directory is where metrics jsonl lands too. The old wording read as if it
        # bounded the line to histories/, which is how the metrics gap stayed invisible
        # in logs that were printing the correct path all along.
        logger.info(f"AppData root: {appdata_root}")
        if active:
            names = "all" if ACTIVATE_ALL in active else sorted(active)
            logger.info(f"Active schedules under {workspace_path / 'schedules'}: {names}")
            if deactive:
                logger.info(f"Excluded schedules: {sorted(deactive)}")

        permissions = ToolPermissions.parse(self.tool_permissions or os.environ.get("PSI_TOOL_PERMISSIONS", ""))
        servers = parse_mcp_servers(self.mcp_servers)
        agent = await SessionAgent.create(
            permissions=permissions,
            ai_socket=self.ai_socket,
            workspace_path=workspace_path,
            agent_path=agent_path,
            appdata_root=appdata_root,
            max_tool_rounds=self.max_tool_rounds,
            session_id=self.session_id,
            active_schedules=active,
            deactive_schedules=deactive,
        )

        async with anyio.create_task_group() as task_group:
            if servers:
                await agent.connect_mcp(servers, task_group)
            agent.start_all(task_group)
            task_group.start_soon(partial(serve_session, channel_socket=self.channel_socket, agent=agent))

    @staticmethod
    def _name_set(raw: str) -> set[str]:
        """Comma-separated list string -> set of names (empties and whitespace stripped)."""
        names = {part.strip() for part in raw.split(",")}
        names.discard("")
        return names
