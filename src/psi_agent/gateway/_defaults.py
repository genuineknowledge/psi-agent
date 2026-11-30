"""Gateway path defaults (agent / workspace / AppData root) — brand values.

What this module is for
-----------------------
Callers that create Sessions (spa-v2, channels, haitun ``sessions_create``, …)
need a shared answer to: "what is the default agent package?" and "what is the
default user workspace?". ``GET /defaults`` and ``SessionManager`` both use
these resolvers.

**This module owns only the brand literals.** The mechanism (desktop path math,
mkdir, ``tools/`` + ``skills/`` probing) lives in ``psi_agent._workspace_paths``,
outside this package, so Session-spawning managers can reach it without
importing a product package. Splitting it this way keeps the brand names
(``haitun交付``, ``agents/desktop``) in exactly one place — renaming
the workspace touches only ``gateway/``.

AppData path helpers live in ``psi_agent._appdata`` (Session-safe; no circular
import). This module re-exports them, and ``ensure_workspace_dir``, for existing
Gateway / workspace-tool call sites.

Explicit agent (``--default-agent`` non-empty)
---------------------------------------------
Two shapes, tried in order: the value as given (absolute or cwd-relative dir),
then ``agents/<value>`` — so a short name like ``desktop`` selects
``agents/desktop``. Neither existing is a **startup error**, not a silent
fallback: when pointed at a non-existent directory the Gateway never touches the
path during startup, so the log is clean and the port works normally, and the error
only surfaces at Session creation time as "this Session has no tools/skills".

Soft default (agent)
--------------------
If CLI ``--default-agent`` is empty:

1. Prefer ``cwd/agents/desktop`` when present (repo-local Gateway).
2. Else if *cwd itself* looks like a haitun agent package (``tools/`` + ``skills/``
   directories) — an installed layout, where the install directory *is* the pack —
   use cwd. This keeps ``psi-agent.exe gateway`` usable from the install dir
   even without launcher flags.
3. Otherwise agent stays ``\"\"`` → Session single-root compat (agent ≡ workspace).

Soft default (workspace)
------------------------
If CLI ``--default-workspace`` is empty, announce ``{Desktop}/haitun交付``
(**path only** — do not mkdir here). Ordinary users get deliverables on the
Desktop without picking a folder; power users override via CLI / spa settings.
Intentional: mkdir only in ``SessionManager.create`` (start chat / new task),
so opening Haitun does not leave an empty Desktop folder. Not AppData.
"""

from __future__ import annotations

import os

import anyio

from psi_agent._appdata import (
    appdata_history_path,
    appdata_state_dir,
    appdata_state_latest_path,
    appdata_todo_path,
    appdata_todo_segments_path,
    legacy_history_path,
    legacy_state_latest_path,
    legacy_todo_path,
    resolve_appdata_root,
    resolve_history_read_path,
    resolve_state_read_path,
    resolve_todo_read_path,
)
from psi_agent._workspace_paths import (
    ensure_workspace_dir,
    resolve_agent_package,
    resolve_user_workspace,
)
from psi_agent.i18n import DEFAULT_LANGUAGE, normalize_language

# Soft default under the OS Desktop — layered for non-technical users.
DEFAULT_USER_WORKSPACE_NAME = "haitun交付"
# Optional file next to the agent package holding the install-time UI language.
INSTALL_LANGUAGE_FILENAME = "haitun-language.txt"
# Repo-local agent package, relative to cwd (developers starting from repo root).
DEFAULT_AGENT_REPO_CANDIDATE = "agents/desktop"
# Search directory for short names: ``--default-agent desktop`` →
# ``agents/desktop``.
#
# **Derived** from the constant above rather than writing "agents" out a second
# time: with the literal written in two places, missing one of them while changing
# the layout produces a mismatch where the soft default points at one directory
# while short names are looked up somewhere else — and that mismatch does not report
# itself. A short name that cannot be found does raise, but it raises "no such
# package", which does not point at the real cause.
DEFAULT_AGENT_SHORT_NAME_ROOT = DEFAULT_AGENT_REPO_CANDIDATE.rsplit("/", 1)[0]

__all__ = [
    "DEFAULT_AGENT_REPO_CANDIDATE",
    "DEFAULT_AGENT_SHORT_NAME_ROOT",
    "DEFAULT_USER_WORKSPACE_NAME",
    "INSTALL_LANGUAGE_FILENAME",
    "appdata_history_path",
    "appdata_state_dir",
    "appdata_state_latest_path",
    "appdata_todo_path",
    "appdata_todo_segments_path",
    "ensure_workspace_dir",
    "legacy_history_path",
    "legacy_state_latest_path",
    "legacy_todo_path",
    "read_install_language",
    "resolve_appdata_root",
    "resolve_default_agent",
    "resolve_default_language",
    "resolve_default_workspace",
    "resolve_history_read_path",
    "resolve_state_read_path",
    "resolve_todo_read_path",
]


async def resolve_default_workspace(explicit: str = "") -> str:
    """Absolute user workspace path (announce only — does not create).

    Thin brand wrapper over ``_workspace_paths.resolve_user_workspace``: supplies
    ``haitun交付`` as the soft Desktop folder name. Directory creation is
    deferred to ``ensure_workspace_dir`` at Session create time.
    """
    return await resolve_user_workspace(explicit, default_name=DEFAULT_USER_WORKSPACE_NAME)


async def resolve_default_agent(explicit: str = "") -> str:
    """Absolute agent package path, or ``\"\"`` for Session workspace fallback.

    Thin brand wrapper over ``_workspace_paths.resolve_agent_package``: supplies
    ``agents/desktop`` as the repo-local candidate and ``agents`` as the dir short
    names are looked up in, so ``--default-agent desktop`` finds
    ``agents/desktop``. Raises ``FileNotFoundError`` when a non-empty value
    matches neither shape (empty stays a legal third state).
    """
    return await resolve_agent_package(
        explicit,
        repo_candidate=DEFAULT_AGENT_REPO_CANDIDATE,
        short_name_root=DEFAULT_AGENT_SHORT_NAME_ROOT,
        label="--default-agent",
    )


async def read_install_language(install_hint: str) -> str:
    """Read the installer-written language file, normalized (empty if absent)."""
    hint = install_hint.strip()
    if not hint:
        return ""
    candidate = anyio.Path(hint) / INSTALL_LANGUAGE_FILENAME
    try:
        content = (await candidate.read_text(encoding="utf-8")).strip()
    except OSError:
        return ""
    return normalize_language(content) if content else ""


async def resolve_default_language(
    explicit: str = "",
    install_language: str = "",
    user_language: str = "",
    install_language_seen: str = "",
) -> str:
    """Resolve the app UI language in priority order.

    CLI ``--language`` / ``HAITUN_LANG`` env wins.  Otherwise the **last
    explicit choice** wins:

    - If the installer language differs from ``install_language_seen`` (the
      language already applied on a previous boot), the user just changed it in
      the installer → installer wins.
    - Else the user's in-app choice wins when present.
    - Else the installer language (fresh install) or ``zh-CN``.

    ``install_language_seen`` is persisted by the Gateway after applying, so a
    same-language update/install never overrides the in-app choice.
    """
    raw = explicit.strip() or os.environ.get("HAITUN_LANG", "").strip()
    if raw:
        return normalize_language(raw)
    if install_language and install_language != install_language_seen:
        return normalize_language(install_language)
    if user_language:
        return normalize_language(user_language)
    if install_language:
        return normalize_language(install_language)
    return DEFAULT_LANGUAGE
