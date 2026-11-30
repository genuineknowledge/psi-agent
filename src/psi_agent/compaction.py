"""Public entry point for the default context-compaction behaviour.

``compact_history`` is engine behaviour, not product expression, so it lives
in the kernel rather than in each workspace.  It lives in ``psi_agent.session._compaction``;
this module is the supported name for the workspaces that re-export it.

**Why a workspace re-exports rather than calls it.**  The hook lookup is
``getattr(module, "compact_history")`` (``session/system_prompt.py:348``, and
``session/AGENTS.md`` spells out the rule), so the name has to resolve as an
attribute of the workspace's ``systems/system.py``.  A workspace that needs
different behaviour defines ``compact_history`` itself; the later binding
wins.

Only ``compact_history`` is exported.  The module's other names
(``SUMMARIZE_TASK``, ``_cap_summary``, ...) are internals of that one
behaviour -- no caller outside the kernel referenced any of them, so
publishing them would invent a surface nobody asked for.
"""

from __future__ import annotations

from psi_agent.session._compaction import compact_history

__all__ = ["compact_history"]
