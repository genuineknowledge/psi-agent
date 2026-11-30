"""Public entry point for the tool-loading mechanism.

``ToolFunction`` is the single most-imported kernel symbol in ``agents/`` (22
call sites): every workspace tool is one.  The implementation stays in
``psi_agent.session.tool_registry``; this module is the supported name.

Tool *exposure* (which tools a given tier advertises) is re-exported here too
rather than given its own public module -- it is part of how tools are loaded
and selected, not a separate mechanism, and the contract's table has no
``psi_agent.tool_exposure`` row.
"""

from __future__ import annotations

from psi_agent.session.tool_exposure import (
    DISCOVERY_TOOLS,
    ExposureTier,
    read_manifest,
    select_exposed,
    tier_from_env,
)
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

__all__ = [
    "DISCOVERY_TOOLS",
    "ExposureTier",
    "FileEntry",
    "ToolFunction",
    "ToolRegistry",
    "read_manifest",
    "select_exposed",
    "tier_from_env",
]
