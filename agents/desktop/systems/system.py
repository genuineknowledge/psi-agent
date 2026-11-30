# ruff: noqa: E402, I001, T201

"""System prompt builder for the Haitun agent workspace.

It combines:

* A layered prompt engine (system prompt + per-turn context block, skills index,
  bootstrap context files) adapted from OpenClaw (MIT, see THIRD_PARTY_NOTICES.md).
  All configuration stays inside the workspace; there is no global config dir.
* The Method authoring capability (methods index + authoring guidance).
* A fixed Haitun agent persona, always stated in the system prompt.

``system_prompt_builder()``, ``system_prompt_rebuild_checker()``,
``turn_context_builder()``, ``compact_history()``, and ``system_after_turn()``
are invoked by psi-agent's session loader. ``System.after_turn``, the
self-evolution helpers and ``System.compact_history`` below are **not wired**: no loader
calls them, so no post-turn review or self-evolution runs and the module-level
``compact_history`` above is the one that compacts. They are kept on purpose as
future-extension hooks (see AGENTS.md).  Do not delete them as "dead code".
"""

from __future__ import annotations

import sys
import os as _os

# Context compaction is engine behavior, not product expression: copying it into
# every workspace means a fix has to be made once per copy, so it lives in the
# kernel.  Re-exported rather than
# imported inline because the hook lookup is `getattr(module, "compact_history")`
# (``session/system_prompt.py``) -- the name has to be resolvable as a *module*
# attribute here, so a method of a class in this file does not satisfy it, and a
# missing name degrades silently (``agent.py`` logs one warning and skips
# compaction).  A workspace that needs different behavior defines
# `compact_history` itself further down; the later binding wins.
#
# ``DISCOVERY_TOOLS`` is re-exported for the same module-attribute reason, by a
# different reader: ``tests/agents/desktop/test_prompt_gate_exposure_tier.py``
# asserts the narrowed tool set against ``system_mod.DISCOVERY_TOOLS``.
#
# ``__all__`` is what keeps both re-exports alive: neither name is used *in this
# file*, so without it ruff's F401 deletes the imports, and this repo allows no
# `noqa` and no redundant `X as X` alias (AGENTS.md principle 6, PLC0414).
from psi_agent.compaction import compact_history
from psi_agent.tools import DISCOVERY_TOOLS

__all__ = ["DISCOVERY_TOOLS", "compact_history"]

# Ensure this file's directory is on sys.path so sibling modules
# (prompt_sections.py) can be imported when loaded dynamically by psi-session.
_THIS_DIR = _os.path.dirname(_os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

# Pitfall: bare sibling names share one sys.modules key across packs, so the
# first pack loaded in a process would hand its prompt_sections / prompt_registry
# to every later pack. Pin this pack's own files by path before the bare imports.
for _BARE_NAME in ("prompt_sections", "prompt_registry"):
    _BARE_PATH = _os.path.join(_THIS_DIR, f"{_BARE_NAME}.py")
    if getattr(sys.modules.get(_BARE_NAME), "__file__", None) != _BARE_PATH:
        import importlib.util as _importlib_util

        _PS_SPEC = _importlib_util.spec_from_file_location(_BARE_NAME, _BARE_PATH)
        if _PS_SPEC is None or _PS_SPEC.loader is None:  # pragma: no cover - the file ships with the pack
            raise ImportError(f"cannot load {_BARE_NAME} from {_BARE_PATH}")
        _PS_MODULE = _importlib_util.module_from_spec(_PS_SPEC)
        sys.modules[_BARE_NAME] = _PS_MODULE
        _PS_SPEC.loader.exec_module(_PS_MODULE)

_TOOLS_DIR = _os.path.join(_os.path.dirname(_THIS_DIR), "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import contextlib
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import platform
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
import _method_authoring_context

from psi_agent.display import message_kind as _message_kind

get_runtime: Any = importlib.import_module("_fusion_memory.runtime").get_runtime

try:
    from psi_agent.runtime_context import get_agent as _runtime_agent
    from psi_agent.runtime_context import get_session_id as _runtime_session_id
    from psi_agent.runtime_context import get_workspace as _runtime_workspace
except ImportError:  # pragma: no cover — standalone import without editable install

    def _runtime_workspace() -> str:
        return ""

    def _runtime_agent() -> str:
        return ""

    def _runtime_session_id() -> str:
        return ""


def _package_fallback() -> str:
    """This package root, derived from ``__file__`` (``systems/`` parent).

    Last resort only. It follows the file, so it goes wrong the moment the
    package is re-laid-out — which is why every caller below prefers the root
    the kernel hands down (``agent_raw``) or binds per turn (``get_agent()``).
    """
    return str(Path(__file__).resolve().parents[1])


def _resolve_agent(agent_raw: str = "") -> anyio.Path:
    """Agent package root: explicit *agent_raw* → ``get_agent()`` → ``__file__``.

    Same priority chain as ``tools/_runtime_paths.agent_dir`` — the kernel is
    authoritative when it says something, the per-turn ContextVar covers the
    rest, and ``__file__`` only answers when nothing else did.
    """
    for candidate in (agent_raw, _runtime_agent()):
        text = (candidate or "").strip()
        if text:
            return anyio.Path(text)
    return anyio.Path(_package_fallback())


# Hard import, unlike the guarded ``runtime_context`` one above: this module is
# loaded *by* the kernel, so psi_agent is always importable in real use. A
# fallback here could only be a shim that silently drops the itemisation — the
# one number this section exists to produce.
from psi_agent.session import PromptBudget
from psi_agent.tools import ExposureTier, read_manifest, select_exposed, tier_from_env
from psi_agent.tools import ToolRegistry

from prompt_registry import (
    AllOf,
    Always,
    AnyOf,
    AssemblyContext,
    Not,
    Section,
    WhenEnv,
    WhenFile,
    WhenNotFile,
    WhenSkill,
    WhenTool,
    env_snapshot,
)
from prompt_sections import (
    ARTIFACT_ROUTING_SECTION,
    BOOTSTRAP_PENDING_SECTION,
    CONTEXT_FILE_ORDER,
    CLARIFY_ASSUMPTIONS_SECTION,
    CODE_CONVENTIONS_SECTION,
    DELIVERY_WRAPUP_SECTION,
    DYNAMIC_CONTEXT_FILE_BASENAMES,
    ERROR_HANDLING_RETRY_SECTION,
    IDENTITY_LINE,
    LANGUAGE_LOCALIZATION_SECTION,
    PLANNING_PROGRESS_SECTION,
    PSI_AGENT_HELP_GUIDANCE,
    FUSION_MEMORY_SECTION,
    SAFETY_SECTION,
    SEND_FILES_PROTOCOL_SECTION,
    SILENT_REPLIES_SECTION,
    SILENT_TOKEN,
    SESSION_MANAGEMENT_SECTION,
    SKILL_AUTHORING_SECTION,
    SYSTEM_CLI_TOOLS_SECTION,
    STRUCTURED_TABLES_SECTION,
    TASK_PLANNING_SECTION,
    SUBAGENT_DELEGATION_SECTION,
    TOOL_CALL_STYLE_SECTION,
    WEB_SEARCH_RECENCY_SECTION,
    build_model_identity_line,
    build_runtime_line,
    build_skills_section,
    build_tooling_section,
    build_workspace_section,
)

logger = logging.getLogger(__name__)

HEARTBEAT_OK = "HEARTBEAT_OK"


# Skill whose presence injects the ## Help guidance section.
HELP_SKILL_NAME = "psi-agent-help"

# Character limits for volatile / context sections
_USER_MD_MAX_CHARS = 10_000
_CONTEXT_FILE_MAX_CHARS = 40_000

# The skills index is the largest prompt section. Each entry only has to tell the
# model whether to open the skill, so it keeps the first sentence of the
# description, capped here; the full text is one read away.
_SKILL_DESCRIPTION_MAX_CHARS = 120
# A first sentence shorter than this is usually a title ("Plan mode"), not a trigger.
_SKILL_DESCRIPTION_MIN_CHARS = 40
_SENTENCE_END = re.compile(r"。|(?<=[a-z0-9)`])\. |\uff1b|; ")

_SKILLS_SNAPSHOT_FILE = ".skills_prompt_snapshot.json"

_SUPERVISOR_MANAGERS: dict[str, Any] = {}

# Global skills directory, shared across workspaces (AGENTS.md ecosystem
# convention). Each skill lives at ~/.agent/skills/<name>/SKILL.md, mirroring
# the per-workspace skills/ layout. Workspace skills override global ones on
# name conflict.
_GLOBAL_AGENT_SKILLS_DIR = anyio.Path(os.path.expanduser("~/.agent/skills"))

# Global AGENTS.md, shared across workspaces (AGENTS.md ecosystem convention).
# Loaded as its own bootstrap section, in addition to the workspace-root
# AGENTS.md that ``_build_bootstrap_files`` already handles.
_GLOBAL_AGENT_HOME = anyio.Path(os.path.expanduser("~/.agent"))

CompleteFn = Callable[[list[dict[str, Any]]], Awaitable[str]]
ReviewCompleteFn = Callable[
    [list[dict[str, Any]], list[dict[str, Any]] | None],
    Awaitable[dict[str, Any]],
]
ToolExecutors = dict[str, Callable[..., Awaitable[Any]]]

_TOOL_RESULT_MAX_CHARS = 2000
TOOL_RESULT_REAL_CONVERSATION_LOOKBACK = 20

_NON_CONVERSATION_BLOCK_TYPES = frozenset(["toolCall", "toolUse", "functionCall", "thinking", "reasoning"])

# Self-evolution (future extension; not invoked by the framework yet)
MAX_SELF_EVOLUTION_ITERATIONS = 6
SELF_EVOLUTION_TOOL_THRESHOLD = 2

_SELF_EVOLUTION_PROMPT = (
    "Review the completed turn and decide whether this capability pack should learn from it."
    """

Only update capability-pack assets when the conversation produced reusable knowledge:
- method-authoring patterns that should become reusable curated methods
- recurring structure, validation, or runtime practices
- corrections to an agent-created skill or a new class-level skill

Use `skill_manage` for reusable non-method procedures.
Use `method_manage` for reusable method templates.

Rules:
1. Do not update anything for one-off task facts, transient errors, secrets, local credentials, or user-private data.
2. Do not patch user-authored skills or the immutable `skills/method/` runtime skill.
3. Prefer patching an existing agent-created asset over creating a narrow duplicate.
4. If nothing is worth saving, reply exactly: Nothing to save.
"""
)

_SUMMARIZATION_SYSTEM_PROMPT = (
    "You are a context summarization assistant. "
    "Your task is to read a conversation between a user and an AI assistant, "
    "then produce a structured summary following the exact format specified.\n\n"
    "Do NOT continue the conversation. Do NOT respond to any questions in the "
    "conversation. ONLY output the structured summary."
)

_HISTORY_SUMMARY_PROMPT = """\
The messages above are a conversation to summarize.
Create a structured context checkpoint summary that another LLM will use to continue the work.

Use this EXACT format:

## Goal
[What is the user trying to accomplish?]

## Constraints & Preferences
- [Any constraints or preferences mentioned by user]
- [Or "(none)" if none were mentioned]

## Progress
### Done
- [x] [Completed tasks/changes]

### In Progress
- [ ] [Current work]

### Blocked
- [Issues preventing progress, if any]

## Key Decisions
- **[Decision]**: [Brief rationale]

## Next Steps
1. [Ordered list of what should happen next]

## Critical Context
- [Any data, examples, or references needed to continue]
- [Or "(none)" if not applicable]

Keep each section concise. Preserve exact file paths, function names, and error messages.\
"""

_UPDATE_SUMMARIZATION_PROMPT = """\
The messages above are NEW conversation messages to incorporate into the existing summary \
provided in <previous-summary> tags.

Update the existing structured summary with new information. RULES:
- PRESERVE all existing information from the previous summary
- ADD new progress, decisions, and context from the new messages
- UPDATE the Progress section: move items from "In Progress" to "Done" when completed
- UPDATE "Next Steps" based on what was accomplished
- PRESERVE exact file paths, function names, and error messages
- If something is no longer relevant, you may remove it

Use the EXACT same format as the existing summary.
Keep each section concise. Preserve exact file paths, function names, and error messages.\
"""

_TURN_PREFIX_SUMMARY_PROMPT = """\
This is the PREFIX of a turn that was too large to keep. The SUFFIX (recent work) is retained.

Summarize the prefix to provide context for the retained suffix:

## Original Request
[What did the user ask for in this turn?]

## Early Progress
- [Key decisions and work done in the prefix]

## Context for Suffix
- [Information needed to understand the retained recent work]

Be concise. Focus on what's needed to understand the kept suffix.\
"""


# ---------------------------------------------------------------------------
# Heartbeat / silent-token helpers
# ---------------------------------------------------------------------------


def strip_heartbeat_token(text: str) -> tuple[str, bool]:
    trimmed = text.strip()
    if not trimmed or HEARTBEAT_OK not in trimmed:
        return trimmed, False

    for wrapper in ["**", "__", "~~", "`"]:
        if trimmed.startswith(wrapper) and trimmed.endswith(wrapper):
            inner = trimmed[len(wrapper) : -len(wrapper)]
            if inner.strip() == HEARTBEAT_OK:
                return "", True
            if inner.startswith(HEARTBEAT_OK):
                return inner[len(HEARTBEAT_OK) :].strip(), True
            if inner.endswith(HEARTBEAT_OK):
                return inner[: -len(HEARTBEAT_OK)].strip(), True

    if trimmed.startswith(HEARTBEAT_OK):
        return trimmed[len(HEARTBEAT_OK) :].strip(), True
    for suffix in ["", ".", "!", "-", "---", "!!!"]:
        candidate = HEARTBEAT_OK + suffix
        if trimmed.endswith(candidate):
            return trimmed[: -len(candidate)].strip(), True

    return trimmed, False


def _has_meaningful_text(text: str) -> bool:
    if not text.strip():
        return False
    if text.strip() == SILENT_TOKEN:
        return False
    remaining, did_strip = strip_heartbeat_token(text.strip())
    if did_strip:
        return len(remaining.strip()) > 0
    return True


def has_meaningful_conversation_content(message: dict[str, Any]) -> bool:
    content = message.get("content")
    if isinstance(content, str):
        return _has_meaningful_text(content)
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            if _has_meaningful_text(block.get("text", "")):
                return True
        elif btype not in _NON_CONVERSATION_BLOCK_TYPES:
            return True
    return False


def is_real_conversation_message(
    message: dict[str, Any],
    history: list[dict[str, Any]],
    index: int,
) -> bool:
    role = message.get("role")
    if role in ("user", "assistant"):
        return has_meaningful_conversation_content(message)
    if role in ("tool", "toolResult", "tool_result"):
        start = max(0, index - TOOL_RESULT_REAL_CONVERSATION_LOOKBACK)
        for i in range(index - 1, start - 1, -1):
            if history[i].get("role") == "user" and has_meaningful_conversation_content(history[i]):
                return True
        return False
    return False


def _contains_real_conversation_messages(history: list[dict[str, Any]]) -> bool:
    return any(is_real_conversation_message(m, history, i) for i, m in enumerate(history))


def _estimate_tokens(message: dict[str, Any]) -> int:
    content = message.get("content", "")
    if isinstance(content, str):
        return len(content) // 4 + 4
    if isinstance(content, list):
        total = 4
        for block in content:
            if isinstance(block, dict):
                total += len(str(block.get("text") or block.get("content") or "")) // 4
        return total
    return 4


def _truncate_for_summary(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n\n[... {len(text) - max_chars} more characters truncated]"


def _find_cut_point(history: list[dict[str, Any]], keep_tokens: int) -> tuple[int, bool]:
    accumulated = 0
    for i in range(len(history) - 1, -1, -1):
        accumulated += _estimate_tokens(history[i])
        if accumulated >= keep_tokens:
            cut = i
            is_split = history[cut].get("role") == "assistant" and cut > 0
            return cut, is_split
    return 0, False


def _find_turn_start(history: list[dict[str, Any]], from_index: int) -> int:
    for i in range(from_index - 1, -1, -1):
        if history[i].get("role") == "user":
            return i + 1
    return 0


def _build_summarization_prompt(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "user":
            if isinstance(content, str):
                parts.append(f"[User]: {content}")
            elif isinstance(content, list):
                texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                if texts:
                    parts.append(f"[User]: {' '.join(texts)}")
        elif role == "assistant":
            if isinstance(content, str):
                parts.append(f"[Assistant]: {content}")
            elif isinstance(content, list):
                thinking, texts, calls = [], [], []
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype in ("thinking", "reasoning"):
                        thinking.append(b.get("thinking") or b.get("content") or "")
                    elif btype == "text":
                        texts.append(b.get("text", ""))
                    elif btype in ("tool_use", "function_call"):
                        name = b.get("name") or b.get("function", {}).get("name", "")
                        calls.append(name)
                if thinking:
                    parts.append(f"[Assistant thinking]: {' '.join(thinking)}")
                if texts:
                    parts.append(f"[Assistant]: {' '.join(texts)}")
                if calls:
                    parts.append(f"[Assistant tool calls]: {'; '.join(calls)}")
        elif role in ("tool", "toolResult", "tool_result"):
            if isinstance(content, str):
                truncated = _truncate_for_summary(content, _TOOL_RESULT_MAX_CHARS)
                parts.append(f"[Tool result]: {truncated}")
            elif isinstance(content, list):
                text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                if text:
                    truncated = _truncate_for_summary(text, _TOOL_RESULT_MAX_CHARS)
                    parts.append(f"[Tool result]: {truncated}")
    return "<conversation>\n" + "\n\n".join(parts) + "\n</conversation>"


# ---------------------------------------------------------------------------
# File / context helpers (all workspace-relative - no global config)
# ---------------------------------------------------------------------------


def _strip_frontmatter(content: str) -> str:
    if not content.startswith("---"):
        return content
    end = content.find("\n---", 3)
    if end == -1:
        return content
    return content[end + len("\n---") :].lstrip("\n")


async def _read_file_optional(path: anyio.Path, max_chars: int = 0) -> str | None:
    if not await path.exists():
        return None
    try:
        content = await path.read_text(encoding="utf-8", errors="replace")
        if max_chars > 0 and len(content) > max_chars:
            content = content[:max_chars] + f"\n\n[... truncated at {max_chars} chars]"
        return content
    except OSError:
        return None


async def _read_bootstrap_file(path: anyio.Path, max_chars: int = 0) -> str | None:
    content = await _read_file_optional(path, max_chars)
    if content is None:
        return None
    return _strip_frontmatter(content)


async def _load_soul_md(workspace_dir: anyio.Path) -> str:
    """Identity line is always the Haitun agent persona; workspace SOUL.md augments it."""
    soul = await _read_bootstrap_file(workspace_dir / "SOUL.md")
    if soul and soul.strip():
        return IDENTITY_LINE + "\n\n" + soul.strip()
    return IDENTITY_LINE


async def _collect_skill_dirs(skills_dir: anyio.Path) -> list[tuple[str, anyio.Path]]:
    """Return (name, SKILL.md) pairs for every skill dir under ``skills_dir``.

    Returns an empty list if the directory is missing or unreadable.
    """
    entries: list[tuple[str, anyio.Path]] = []
    if not await skills_dir.exists():
        return entries
    with contextlib.suppress(OSError):
        async for entry in skills_dir.iterdir():
            if await entry.is_dir():
                skill_md = entry / "SKILL.md"
                if await skill_md.exists():
                    entries.append((entry.name, skill_md))
    return entries


async def _resolve_skill_path(agent_dir: anyio.Path, skill: str) -> anyio.Path | None:
    """Return the **resolved** path of ``<root>/skills/<skill>/SKILL.md``, or None if absent.

    Why resolved and not relative: ``read`` (and the other file tools) resolve relative paths under
    the **user workspace**, while skills live in the **agent package**. In the installer layout those
    are different roots (``--default-agent {app}`` / ``--default-workspace {Desktop}\\haitun交付``),
    so a prompt that says "read ``skills/<name>/SKILL.md``" points at a path that does not exist and
    the rule set silently never loads. Injection sites should embed the string returned here.

    Search order is the same one ``_build_skills_index`` uses, and ``_collect_skill_dirs`` is reused
    rather than re-implemented: a prompt that tells the model to read a skill the index listed must
    be able to find it, so the two lookups may not disagree about where skills live.
    """
    for root in (agent_dir, _GLOBAL_AGENT_SKILLS_DIR):
        for name, skill_md in await _collect_skill_dirs(root / "skills"):
            if name != skill:
                continue
            # Resolve so the injected path is absolute and free of `..`/symlink indirection.
            with contextlib.suppress(OSError):
                return await skill_md.resolve()
            return skill_md
    return None


def _truncate_skill_description(description: str) -> str:
    """Reduce one skills-index ``description`` to its first sentence, capped.

    A longer first sentence is cut at the last clause boundary in the back half
    of the budget, else hard-cut. Chinese punctuation counts as a boundary
    because most descriptions here are Chinese.
    """
    description = description.strip()
    for found in _SENTENCE_END.finditer(description):
        end = found.start() + (1 if found.group() == "。" else 0)
        if end >= _SKILL_DESCRIPTION_MIN_CHARS:
            description = description[:end].rstrip()
            break
    if len(description) <= _SKILL_DESCRIPTION_MAX_CHARS:
        return description
    head = description[:_SKILL_DESCRIPTION_MAX_CHARS]
    # Cut *after* the separator, so a multi-char one like ". " does not leave its
    # period dangling in front of the ellipsis. Only a boundary in the back half
    # is honoured, otherwise an early comma would throw away most of the budget.
    separators = ("。", "；", "，", ". ", "; ", ", ", " ")  # noqa: RUF001 - CJK separators are the point
    cut = max((found + len(sep) for sep in separators if (found := head.rfind(sep)) != -1), default=-1)
    if cut >= _SKILL_DESCRIPTION_MAX_CHARS // 2:
        head = head[:cut]
    return head.rstrip().rstrip(",;，；") + "…"  # noqa: RUF001 - same, trailing CJK punctuation


def _group_skills_by_category(
    skills: list[dict[str, str]], use_groups: bool
) -> list[tuple[str | None, list[dict[str, str]]]]:
    """Skills grouped for rendering, or one flat group when no skill has a category.

    Category order follows first appearance, and members keep the caller's order,
    so the index stays byte-stable for a given skill set — the prompt is the
    cached prefix of every request, and a reordered index would invalidate it.
    """
    if not use_groups:
        return [(None, skills)]
    groups: dict[str, list[dict[str, str]]] = {}
    for skill in skills:
        groups.setdefault(skill.get("category") or "general", []).append(skill)
    return list(groups.items())


def _skill_path_override(skill: dict[str, str], workspace_dir: anyio.Path) -> str:
    """The skill's path, but only when it is not mechanically derivable.

    The model is told skills live at ``skills/<name>/SKILL.md``; repeating that
    for every entry costs ~47 chars each and tells it nothing. A skill whose
    directory name differs from its declared ``name`` (frontmatter ``name:`` not
    matching the folder) is the real case, and it still needs the literal path or
    the read silently misses.
    """
    path = skill.get("path") or ""
    if not path:
        return ""
    normalised = path.replace("\\", "/")
    derivable = f"{str(workspace_dir).replace(chr(92), '/').rstrip('/')}/skills/{skill['name']}/SKILL.md"
    return "" if normalised == derivable else path


async def _build_skills_index(workspace_dir: anyio.Path) -> str:
    skills_dir = workspace_dir / "skills"

    # Merge global (~/.agent/skills) with workspace skills. Workspace skills
    # override globals on name conflict, so collect globals first and let the
    # workspace pass replace them. This keeps the "nearest wins" convention
    # consistent with AGENTS.md/CLAUDE.md context lookup.
    skill_md_by_name: dict[str, anyio.Path] = {}
    for name, skill_md in await _collect_skill_dirs(_GLOBAL_AGENT_SKILLS_DIR):
        skill_md_by_name[name] = skill_md
    for name, skill_md in await _collect_skill_dirs(skills_dir):
        skill_md_by_name[name] = skill_md

    # Directory names starting with "_" stay on disk and out of this per-turn
    # index. `_universal` is an evaluation prompt, not a product skill;
    # listing it makes that prompt look like a resident product skill.
    # Deliberate: do not delete the file. `_collect_skill_dirs` still returns it,
    # so a direct read by folder name keeps working.
    skill_entries: list[tuple[str, anyio.Path]] = sorted(
        (name, skill_md) for name, skill_md in skill_md_by_name.items() if not name.startswith("_")
    )

    if not skill_entries:
        return ""

    # The manifest keys the snapshot cache. It hashes SKILL.md *contents*, so a
    # change to how this function renders them is invisible to it and a stale
    # snapshot would be served forever (the file is gitignored, so deploying new
    # code does not clear it). Carry the renderer's own version in the manifest
    # and bump it whenever the output shape changes.
    manifest: dict[str, str] = {"__renderer__": f"v4-first-sentence{_SKILL_DESCRIPTION_MAX_CHARS}"}
    skill_contents: dict[str, str] = {}
    path_by_name: dict[str, str] = {}
    for name, skill_md in skill_entries:
        content = await _read_file_optional(skill_md)
        if content is None:
            continue
        path_by_name[name] = str(skill_md)
        skill_contents[name] = content
        manifest[name] = hashlib.sha256(content.encode("utf-8")).hexdigest()

    if not skill_contents:
        return ""

    snapshot_path = workspace_dir / _SKILLS_SNAPSHOT_FILE
    with contextlib.suppress(OSError, json.JSONDecodeError, KeyError):
        if await snapshot_path.exists():
            raw = await snapshot_path.read_text(encoding="utf-8")
            cached = json.loads(raw)
            if cached.get("manifest") == manifest:
                return cached.get("skills_xml", "")

    skills: list[dict[str, str]] = []
    for name in sorted(skill_contents):
        content = skill_contents[name]
        if not content:
            continue
        skill_info: dict[str, str] = {
            "name": name,
            "description": "",
            "category": "",
            # Where this skill's SKILL.md actually is. With the name alone in the
            # index, the prompt tells the model to read `skills/<name>/SKILL.md`
            # — a relative path, which the file tools resolve under the **user
            # workspace** while skills live in the **agent package**. When those two
            # roots differ (installer layout, and every `agent != workspace` Session)
            # the model could only guess an absolute path and silently skip the
            # skill when it guessed wrong. The read tool resolves the `skills/`
            # literal itself (see `_runtime_paths.is_skill_ref`); this attribute is
            # the second half — the reader never has to guess at all.
            "path": path_by_name.get(name, ""),
        }
        if content.startswith("---"):
            end = content.find("\n---", 3)
            if end != -1:
                fm = content[3:end]
                for line in fm.splitlines():
                    if ":" in line:
                        key, _, val = line.partition(":")
                        skill_info[key.strip()] = val.strip().strip('"').strip("'")
        if not skill_info["description"]:
            body = _strip_frontmatter(content)
            for line in body.splitlines():
                line = line.strip().lstrip("#").strip()
                if line:
                    skill_info["description"] = line
                    break
        # Cap after both paths above have had their say, so a long first body
        # line is trimmed the same as long frontmatter. See
        # ``_SKILL_DESCRIPTION_MAX_CHARS``.
        skill_info["description"] = _truncate_skill_description(skill_info["description"])
        skills.append(skill_info)

    if not skills:
        return ""

    use_groups = any(s.get("category") for s in skills)

    # One line per skill, not a four-line XML element. An XML element spends
    # framing (`<skill name="` / `/>` / indentation) plus a full `path="..."` on
    # every entry, a large share of the index carrying no information the model
    # does not already have. ``path`` is emitted only when it is NOT the derivable
    # ``<root>/skills/<name>/SKILL.md``: a frontmatter ``name`` that does not
    # match its directory. That is the case the attribute was added for.
    lines = ["<available_skills>"]
    for cat, cat_skills in _group_skills_by_category(skills, use_groups):
        if cat is not None:
            lines.append(f"  {cat}:")
        for s in cat_skills:
            entry = f"{s['name']}: {s['description']}" if s.get("description") else f"{s['name']}"
            if override := _skill_path_override(s, workspace_dir):
                entry += f" [path: {override}]"
            lines.append(f"    - {entry}" if cat is not None else f"  - {entry}")
    lines.append("</available_skills>")
    skills_xml = "\n".join(lines)

    with contextlib.suppress(OSError):
        await snapshot_path.write_text(
            json.dumps({"manifest": manifest, "skills_xml": skills_xml}, indent=2),
            encoding="utf-8",
        )

    return skills_xml


async def _build_methods_index(methods_dir: anyio.Path) -> str:
    """Index curated + generated method assets."""
    workspace = await methods_dir.parent.resolve()
    methods_dir = workspace / methods_dir.name
    flows_dir = workspace / "flows"
    curated_by_name: dict[str, str] = {}
    for curated_dir in (methods_dir / "curated", flows_dir / "curated"):
        if not await curated_dir.exists():
            continue
        async for method_dir in curated_dir.iterdir():
            if not await method_dir.is_dir() or method_dir.name.startswith(".") or method_dir.name in curated_by_name:
                continue
            method_md: anyio.Path | None = None
            for filename in ("METHOD.md", "FLOW.md"):
                candidate = method_dir / filename
                if await candidate.is_file():
                    method_md = candidate
                    break
            if method_md is None:
                continue
            raw = await method_md.read_text(encoding="utf-8", errors="replace")
            frontmatter_match = re.match(r"^---\n(.*?)\n---", raw, re.DOTALL)
            description = ""
            category = "general"
            if frontmatter_match:
                frontmatter = frontmatter_match.group(1)
                desc_match = re.search(r"^description:\s*(.+)$", frontmatter, re.MULTILINE)
                category_match = re.search(r"^category:\s*(.+)$", frontmatter, re.MULTILINE)
                if desc_match:
                    description = desc_match.group(1).strip().strip('"').strip("'")
                if category_match:
                    category = category_match.group(1).strip().strip('"').strip("'") or "general"
            relative = Path(str(method_md)).relative_to(Path(str(workspace))).as_posix()
            suffix = f": {description}" if description else ""
            curated_by_name[method_dir.name] = f"    - {method_dir.name} ({category}){suffix} [{relative}]"

    task_by_name: dict[str, str] = {}
    task_roots = (methods_dir, methods_dir / "registry", flows_dir, flows_dir / "workflows")
    reserved = {"curated", "adhoc", "registry", "workflows"}
    for task_root in task_roots:
        if not await task_root.exists():
            continue
        async for task_dir in task_root.iterdir():
            if (
                not await task_dir.is_dir()
                or task_dir.name.startswith(".")
                or task_dir.name in reserved
                or task_dir.name in task_by_name
            ):
                continue
            candidates = (
                task_dir / f"{task_dir.name}.method",
                task_dir / f"{task_dir.name}.g4",
                task_dir / f"{task_dir.name}.workflow",
            )
            selected: anyio.Path | None = None
            for candidate in candidates:
                if await candidate.is_file():
                    selected = candidate
                    break
            if selected is None:
                for pattern in ("*.method", "*.g4", "*.workflow"):
                    async for method_file in task_dir.glob(pattern):
                        selected = method_file
                        break
                    if selected is not None:
                        break
            if selected is not None:
                relative = Path(str(selected)).relative_to(Path(str(workspace))).as_posix()
                task_by_name[task_dir.name] = f"    - {task_dir.name}: `{relative}`"

    curated_lines = list(curated_by_name.values())
    task_lines = list(task_by_name.values())
    if not curated_lines and not task_lines:
        return "No reusable methods configured."

    index_lines = [
        "Before creating a new method, scan the reusable methods below. If a curated method fits, "
        "view it with `method_manage` and adapt it instead of starting from scratch.",
        "",
        "<available_methods>",
    ]
    if curated_lines:
        index_lines.append("  curated:")
        index_lines.extend(sorted(curated_lines))
    if task_lines:
        index_lines.append("  generated_tasks:")
        index_lines.extend(sorted(task_lines))
    index_lines.append("</available_methods>")
    return "\n".join(index_lines)


async def _build_context_file(workspace_dir: anyio.Path) -> str:
    """Scan for a project context file (CLAUDE.md / .cursorrules) and return it.

    AGENTS.md is not read here, and no longer by ``_build_bootstrap_files``
    either — it is a maintainer document, see ``CONTEXT_FILE_ORDER``.
    """
    for name in ("CLAUDE.md", ".cursorrules"):
        candidate = workspace_dir / name
        content = await _read_bootstrap_file(candidate, _CONTEXT_FILE_MAX_CHARS)
        if content and content.strip():
            return f"# Project Context\n\n{content.strip()}"
    return ""


BOOTSTRAP_DONE_MARKER = "BOOTSTRAP_DONE"


async def _bootstrap_done(workspace_dir: anyio.Path, user_workspace: anyio.Path | None = None) -> bool:
    """Whether the onboarding marker exists in *either* root.

    The marker is read here but written by the model, through a file tool. Those
    resolve a relative path against the **user workspace**
    (``resolve_user_path``), and the one documented exception is the ``skills/``
    prefix — so under the installer layout, where ``--default-agent`` and
    ``--default-workspace`` are different directories, "create ``BOOTSTRAP_DONE``
    next to this one" lands in the user workspace while a check against the agent
    dir alone never sees it, and onboarding never retires.

    Accepting either location rather than moving the check: the agent root is
    where an operator pre-seeding the marker would put it, the user workspace is
    where the agent can actually write (the app install dir may be read-only), and
    both mean the same thing. Single-root deployments collapse to one path, so
    this is identical to the old behaviour there.
    """
    if await (workspace_dir / BOOTSTRAP_DONE_MARKER).exists():
        return True
    if user_workspace is None:
        return False
    return await (user_workspace / BOOTSTRAP_DONE_MARKER).exists()


async def _bootstrap_pending(workspace_dir: anyio.Path, user_workspace: anyio.Path | None = None) -> bool:
    """True while first-run onboarding still has to happen.

    ``BOOTSTRAP.md`` ships inside the pack, so "the file exists" is permanently
    true and its five sections — including ``## Required First Reply Shape``,
    which dictates how to open the *first* reply — were still being sent on
    every turn of every later conversation.

    Completion is recorded by a sibling ``BOOTSTRAP_DONE`` marker rather than by
    deleting ``BOOTSTRAP.md``: the file is operator-placed content, deleting it
    is not ours to do, and a marker makes the whole change revertible by
    removing one empty file. See ``_bootstrap_done`` for why the marker counts
    from either root.
    """
    if not await (workspace_dir / "BOOTSTRAP.md").exists():
        return False
    return not await _bootstrap_done(workspace_dir, user_workspace)


def _label_context_file(filename: str, content: str) -> str:
    """Prefix a context file with ``## <filename>`` unless it titles itself.

    These files are authored with their own leading ``#``/``##`` heading
    (``# BOOTSTRAP.md - First Run Onboarding``, ``# HEARTBEAT.md``), so the
    wrapper stacked a second, contentless heading on top of a real one — a
    ``## HEARTBEAT.md`` immediately followed by ``# HEARTBEAT.md``. The label
    exists to tell the model which file it is reading; a file that already says
    so does not need it.
    """
    body = content.strip()
    if body.startswith("#"):
        return body
    return f"## {filename}\n\n{body}"


def _strip_comment_lines(content: str) -> str:
    """Drop ``#``-prefixed lines from a dynamic context file.

    ``HEARTBEAT.md`` ships as a commented-out template — "keep this file empty",
    plus four example tasks — and is read whole into the prompt, so the template
    scaffolding was being sent as if it were live heartbeat content. Comments are
    instructions to whoever edits the file, not to the model.

    Markdown headings are also ``#``-prefixed, and dropping them is intended:
    what remains is the heartbeat task list itself. A file holding nothing but
    comments strips to whitespace, which the caller's existing emptiness check
    then filters out — so an untouched template contributes nothing.

    Fenced code blocks are the one exception. Inside a fence a ``#`` line is a
    shell comment belonging to a command the user wrote, not an instruction to
    the editor, and dropping it changes what the command says. Fence state is
    tracked so those lines survive verbatim.
    """
    kept: list[str] = []
    in_fence = False
    for line in content.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            kept.append(line)
            continue
        if not in_fence and stripped.startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


async def _build_bootstrap_files(workspace_dir: anyio.Path, user_workspace: anyio.Path | None = None) -> str:
    """Load workspace-root bootstrap context files in CONTEXT_FILE_ORDER.

    Dynamic files (heartbeat.md) are excluded and injected in the dynamic suffix.
    SOUL.md / USER.md are handled separately (identity line / volatile profile).
    AGENTS.md / TOOLS.md / IDENTITY.md are excluded by ``CONTEXT_FILE_ORDER``
    itself — see the rationale on that constant.
    """
    bootstrap_pending = await _bootstrap_pending(workspace_dir, user_workspace)

    candidates: list[tuple[int, str]] = []
    try:
        async for entry in workspace_dir.iterdir():
            if not await entry.is_file():
                continue
            name_lower = entry.name.lower()
            if name_lower in DYNAMIC_CONTEXT_FILE_BASENAMES:
                continue
            # Onboarding instructions retire once onboarding is done; see
            # ``_bootstrap_pending``.
            if name_lower == "bootstrap.md" and not bootstrap_pending:
                continue
            priority = CONTEXT_FILE_ORDER.get(name_lower)
            if priority is not None:
                candidates.append((priority, entry.name))
    except OSError:
        return ""

    candidates.sort()

    sections: list[str] = []
    for _, filename in candidates:
        content = await _read_bootstrap_file(workspace_dir / filename, _CONTEXT_FILE_MAX_CHARS)
        if content and content.strip():
            sections.append(_label_context_file(filename, content))

    if not sections:
        return ""
    return "# Bootstrap Files\n\n" + "\n\n".join(sections)


async def _build_global_agents_md() -> str:
    """Load the global ~/.agent/AGENTS.md (AGENTS.md ecosystem convention).

    This one stays: it is the *user's* cross-workspace instructions, written to
    be followed, not this pack's maintainer document (which
    ``CONTEXT_FILE_ORDER`` deliberately no longer injects). The source is
    labelled so its global scope is explicit in the prompt. Accepts either
    ``AGENTS.md`` or ``agents.md``; returns an empty string when absent.
    """
    for name in ("AGENTS.md", "agents.md"):
        content = await _read_bootstrap_file(_GLOBAL_AGENT_HOME / name, _CONTEXT_FILE_MAX_CHARS)
        if content and content.strip():
            return f"# Global AGENTS.md (~/.agent/{name})\n\n{content.strip()}"
    return ""


def _build_runtime_info(model: str | None) -> str:
    """Build the Runtime: line. Reads HAITUN_CHANNEL / HAITUN_AGENT_ID / HAITUN_MODEL.

    Deliberate: no hostname. The line is sent to the model every turn and the machine name is
    user-identifying data that answering never needs; os / arch / shell stay.
    """
    effective_model = os.environ.get("HAITUN_MODEL") or model or None
    return build_runtime_line(
        agent_id=os.environ.get("HAITUN_AGENT_ID") or None,
        os_str=f"{platform.system()} {platform.release()}".strip() or None,
        arch=platform.machine() or None,
        model=effective_model,
        shell=(os.environ.get("SHELL", "").split("/")[-1] or None),
        channel=os.environ.get("HAITUN_CHANNEL") or None,
    )


_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")

_CALENDAR_DAYS = 8


def _weekday_label(day: date) -> str:
    """Render one day as ``2026-08-03 Monday 周一`` — computed, never inferred."""
    return f"{day.strftime('%Y-%m-%d')} {day.strftime('%A')} 周{_WEEKDAY_ZH[day.weekday()]}"


def _build_calendar_lines(today: date) -> list[str]:
    """Lay out today plus the next week as an explicit date→weekday table.

    Deliberate: users say "周一晚上" / "下周二", never "2026-08-03". Resolving that
    to a date is calendar arithmetic, which an LLM does by recall rather than by
    calculation and therefore gets wrong — the failure this exists to prevent is
    the agent calling one date a Sunday, then a Monday one turn later. A table it can
    read a row out of removes the arithmetic entirely. Yesterday is included
    because "昨天/上周X" references land there.
    """
    lines = [f"- {_weekday_label(today - timedelta(days=1))} (yesterday)"]
    for offset in range(_CALENDAR_DAYS):
        day = today + timedelta(days=offset)
        if offset == 0:
            suffix = " (TODAY)"
        elif offset == 1:
            suffix = " (tomorrow)"
        else:
            suffix = ""
        lines.append(f"- {_weekday_label(day)}{suffix}")
    return lines


def _build_datetime_section() -> str:
    """Build the ## Current Date & Time section.

    Reads the standard TZ env var for the timezone and
    HAITUN_KNOWLEDGE_CUTOFF (optional, e.g. "2026-01") for the knowledge
    cutoff anchor. When the cutoff is unset, emit a neutral line rather
    than fabricating a date.

    The clock and the label are computed from the same source so they
    always agree — otherwise a UTC container would show UTC wall-clock
    time under an "Asia/Shanghai" label (or vice versa), silently feeding
    the agent a time that is off by the UTC offset. When TZ is unset or
    invalid, fall back to the system's local timezone via astimezone(),
    so no tzdata package is strictly required.

    The weekday of *today* and of the surrounding week are printed, not left
    to the model: see ``_build_calendar_lines``. The heading also marks the
    block as belonging to the turn being built, because every past turn keeps
    the block it was sent with (see ``SystemPrompt.turn_context``) — a
    conversation that spans midnight otherwise carries several equally
    plausible ``Date:`` lines with nothing to say which one is now.
    """
    tz_name = os.environ.get("TZ", "").strip()
    try:
        now = datetime.now(ZoneInfo(tz_name)) if tz_name else datetime.now().astimezone()
    except (ZoneInfoNotFoundError, ValueError):
        # Unknown tz name: fall back to system local time and label it
        # honestly so the agent knows the zone is unverified.
        now = datetime.now().astimezone()
        tz_name = f"{tz_name} (unresolved — using system local time)"
    if not tz_name:
        tz_name = str(now.tzinfo)
    cutoff = os.environ.get("HAITUN_KNOWLEDGE_CUTOFF", "").strip()
    if cutoff:
        cutoff_line = (
            f"Knowledge cutoff: {cutoff} (facts that may have changed after this "
            "date are not reliable from memory — verify online)."
        )
    else:
        cutoff_line = (
            "Knowledge cutoff: unknown — treat any fact that may have changed "
            "recently as possibly stale and verify online."
        )
    return (
        "## Current Date & Time (THIS TURN — authoritative; ignore any earlier "
        "Date/Time block in this conversation)\n"
        f"Date: {_weekday_label(now.date())}\n"
        f"Time: {now.strftime('%H:%M:%S')}\nTime zone: {tz_name}\n{cutoff_line}\n"
        "\nCalendar (read the weekday off this table — do not compute it):\n"
        + "\n".join(_build_calendar_lines(now.date()))
    )


async def _build_volatile(workspace_dir: anyio.Path) -> str:
    """Build the volatile user-profile section from workspace USER.md."""
    parts: list[str] = []
    user_content = await _read_file_optional(workspace_dir / "USER.md", _USER_MD_MAX_CHARS)
    if user_content and user_content.strip():
        user_body = _strip_frontmatter(user_content).strip()
        if user_body:
            parts.append(f"## User Profile\n\n{user_body}")
    return "\n\n".join(parts)


async def _scan_tool_names(workspace_dir: anyio.Path) -> list[str]:
    """Return the *registered* tool names in ``workspace/tools``.

    The ``## Tooling`` section must name what dispatch can resolve. Filenames
    are not tool names: ``discord.py`` declares six tools, ``github.py``
    declares ``inspect_codebase``, and ``@mcp`` publishes generated tools that
    have no ``async def`` in the source at all. Scanning stems therefore
    advertised names that fail on call and omitted names that work — measured
    on the desktop pack at 71 stems against 106 registered names, with 9 ghosts
    and 44 omissions.

    Names come from the same static index ``tool_search`` / ``tool_describe``
    use (``tools/_tool_index.py``): AST for ordinary tools plus
    ``.mcp_cache/<decl>.json`` for ``@mcp`` generated ones. It never imports a
    tool module, so it cannot trigger ``_mcp``'s import-time server connection.

    A pack whose index cannot be loaded falls back to the old filename scan
    rather than returning nothing: a prompt with some names is less misleading
    than one claiming no tools exist.
    """
    tools_dir = workspace_dir / "tools"
    if not await tools_dir.exists():
        return []
    # Load by file location rather than ``import _tool_index``: a bare import
    # needs the tools dir on ``sys.path`` for the rest of the process, which
    # would let this pack's helpers resolve over another pack's in a process
    # hosting both.
    module_name = f"_psi_tool_index_{abs(hash(str(tools_dir))) & 0xFFFFFFFF:x}"
    try:
        module = sys.modules.get(module_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(module_name, Path(str(tools_dir)) / "_tool_index.py")
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {tools_dir / '_tool_index.py'}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                # Do not cache a half-initialised module: the next call would
                # reuse it and skip the fallback.
                sys.modules.pop(module_name, None)
                raise
        metas = await module.index_tools(anyio.Path(str(tools_dir)))
    except Exception as exc:  # a prompt probe must not become a new failure source
        logger.warning("Cannot index tool names from %s: %r; falling back to filenames", tools_dir, exc)
        return await _scan_tool_filenames(tools_dir)
    return sorted({meta.name for meta in metas})


async def _scan_tool_filenames(tools_dir: anyio.Path) -> list[str]:
    """Old filename scan, kept only as the degraded fallback for ``_scan_tool_names``."""
    names: list[str] = []
    async for entry in tools_dir.iterdir():
        if await entry.is_file() and entry.suffix == ".py" and not entry.name.startswith("_"):
            names.append(entry.stem)
    return sorted(names)


async def _registered_tool_names(workspace_dir: anyio.Path) -> list[str]:
    """Tool names the registry actually dispatches, for the prompt to advertise.

    The prompt tells the model ``Names are case-sensitive; call exactly as listed``,
    so the list has to come from the same place dispatch does: ``ToolRegistry``
    registers ``func.__name__``, while ``_scan_tool_names`` reads *file* names. One
    file may declare several tools (``background_list`` lives in
    ``background_stop.py``) and a declaration may resolve to no callable at all, so
    the two never agreed — the model was told to call 9 names that dispatch to
    nothing and never told about 44 that work.

    Falls back to the filename scan when the registry cannot be loaded; an
    advertised-but-wrong list is still better than no tooling section, and
    ``check_tool_exposure`` reports the mismatch either way.
    """
    names, _ = await _registered_with_layers(workspace_dir)
    return names


async def _registered_with_layers(
    workspace_dir: anyio.Path,
) -> tuple[list[str], tuple[Mapping[str, str], Mapping[str, frozenset[str] | None]] | None]:
    """``_registered_tool_names``, plus the layer data the gate needs.

    One load serving both: the advertised name list and the per-layer manifests
    come off the same registry, so reading it twice would let the prompt gate
    and the tooling section disagree about what is even registered. ``None`` for
    the layer half means the registry could not be loaded and the gate has to
    fall back to its own single-root read.
    """
    try:
        registry = await ToolRegistry.load(Path(workspace_dir) / "tools")
    except Exception as exc:  # pragma: no cover - registry import is environment-dependent
        logger.warning(f"tool registry load failed, prompt falls back to filename scan: {exc}")
        return await _scan_tool_names(workspace_dir), None
    names = sorted(str(name) for name in registry.tools)
    return names, (registry.layer_of_tool, registry.exposure_manifests)


async def _gating_tool_names(
    workspace_dir: anyio.Path,
    registered: list[str],
    *,
    layer_of: Mapping[str, str] | None = None,
    manifests: Mapping[str, frozenset[str] | None] | None = None,
) -> set[str]:
    """The names a usage section should gate on: what the model can *see*.

    Deliberately not ``_registered_tool_names``. That list is what the ``##
    Tooling`` section advertises, and it is the full registry on purpose —
    narrowing the manifest narrows *discovery*, not capability, so an unlisted
    tool is still callable once ``tool_search`` turns it up. But a usage
    section is guidance about calls the model would make unprompted, and the
    question there is whether it can see the tool at all.

    The two diverge sharply here: 106 registered against 22 declared. Gating on
    the registry is why the gates that already existed never fired — every one
    of ``sessions_*`` / ``memory_*`` / ``skill_manage`` is registered and none
    is declared, so three sections written to be conditional were being sent
    unconditionally, and the saving attributed to those gates was never real.
    Intersecting with the manifest is what makes the condition mean what it
    reads as.

    An undeclared manifest (``None``) means the layer has no opinion and is
    exposed in full under ``LAYERED``, so the registry *is* the visible surface
    and gates fall back to it — matching ``select_exposed``. Discovery tools
    ride along for the same reason the kernel exposes them unconditionally.

    The manifest is resolved **per layer**, via the registry's own
    ``layer_of_tool`` / ``exposure_manifests``, because that is what
    ``select_exposed`` does. Reading one manifest at the agent root and
    intersecting every name against it agrees only while there is a single
    root: under ``PSI_CONTENT_ROOTS`` a tool from a second root that declares
    nothing is in the array under ``LAYERED``, and a single-manifest gate calls
    it invisible and withholds its usage section — the "tool visible but its
    section not sent" drift this function exists to prevent.

    ``PSI_TOOL_EXPOSURE`` has to be read here for the same reason: it is what
    decides whether the manifest narrows anything at all. Under ``off``
    ``select_exposed`` returns the registry untouched, so a gate that kept
    consulting the manifest would withhold usage guidance for tools that are
    in the array and visible — "tool visible but its section not sent", the
    one direction of drift that teaches the model *wrong* rather than *less*.
    Under ``declared`` a layer without a manifest contributes nothing, so the
    fallback to the registry would be equally wrong in the other direction.
    """
    tier = tier_from_env()
    if tier is ExposureTier.OFF:
        # No narrowing anywhere: the whole registry is in the array.
        return set(registered)
    try:
        if layer_of is None or manifests is None:
            # Single root: the agent's own tools dir is the only layer, so the
            # one manifest applies to every name. Same answer the old
            # single-read path gave, stated as a one-layer map.
            layer_of = dict.fromkeys(registered, "")
            manifests = {"": await read_manifest(Path(workspace_dir) / "tools")}
    except Exception as exc:  # pragma: no cover - mirrors the registry-load guard above
        logger.warning(f"exposure manifest unreadable, prompt gates fall back to the registry: {exc}")
        return set(registered)

    # Delegated rather than reimplemented: this is the same decision the kernel
    # makes for the ``tools`` array, and the two disagreeing is the whole bug
    # class. ``select_exposed`` wants a name→value mapping; the values are
    # irrelevant here, so the names stand in for themselves.
    visible = set(
        select_exposed(
            dict.fromkeys(registered, True),
            tier=tier,
            layer_of=layer_of,
            manifests=manifests,
        )
    )
    # ``select_exposed`` already returns the registry untouched when narrowing
    # would empty a non-empty one (the async-load window) and already adds the
    # discovery tools, so neither needs repeating here.
    return visible


# Env vars any registry condition reads. Listed so the assembly context carries
# a narrow snapshot instead of the whole environment.
_REGISTRY_ENV_VARS = ("FUSION_MEMORY_ENABLE_JOURNAL",)

# Tool-name sets the gates key off. Named rather than inlined because each one
# is a claim about which tools a section is *about*, and that claim is what a
# reviewer checks against the section text.
_ARTIFACT_TOOLS = frozenset({"write_excel", "generate_image", "text_to_speech"})
_CLI_TOOLS = frozenset({"bash", "powershell", "python_run"})
_WEB_TOOLS = frozenset({"serper_google_search", "fetch"})
_MEMORY_TOOLS = frozenset({"memory_add", "memory_search", "memory_answer_context"})
_SESSION_TOOLS = frozenset(
    {
        "sessions_list",
        "sessions_history",
        "session_status",
        "session_keyword_search",
        "session_task_search",
        "sessions_export",
        "sessions_create",
        "sessions_handoff",
    }
)


def _static_registry() -> tuple[Section, ...]:
    """The sections whose text is a constant, in assembly order.

    Split from the file- and path-fed ones because only these can be listed
    without a workspace, which is what lets the criteria check the resident set
    without building a prompt. The order here is the order they ship in: the
    prompt is a prefix-cached string, so reordering it is a cache flush for
    every live conversation, not a cosmetic change.

    Every ``Always`` below carries the argument for its own residency. Those
    arguments are the point of this registry: a section's "cannot be gated" status
    recorded only in a separate document is exactly where it stops being checked.
    """
    return (
        Section(
            id="static: language localization",
            text=LANGUAGE_LOCALIZATION_SECTION,
            when=Always(),
            reason=(
                "Picks the reply language from the user's own message. Applies to the "
                "first token of every reply, including replies that call no tool and "
                "read no file, so there is no condition that could precede it."
            ),
        ),
        Section(
            id="static: tool call style",
            text=TOOL_CALL_STYLE_SECTION,
            when=Always(),
            reason=(
                "Mostly the 'names must match this turn's live tools list' discipline. "
                "A narrowed exposure surface needs this *more*, not less: gating it on "
                "the tools it mentions would withdraw the anti-fabrication rule exactly "
                "where fabrication gets likelier. It also names subagent_chat/plan/wait, "
                "which are exposed, so it cannot be gated by tool name either."
            ),
        ),
        Section(
            id="static: send files protocol",
            text=SEND_FILES_PROTOCOL_SECTION,
            when=Always(),
            reason=(
                "The [RECV:]/[SEND:] marker protocol. Gating this drops every outbound "
                "attachment on every channel, silently and with no error — which is why "
                "the artifact-routing half was split out of it rather than gating the "
                "whole section. Channel protocol, not tool guidance: nothing about it "
                "depends on which tools are exposed."
            ),
        ),
        Section(
            id="static: delivery and wrap-up",
            text=DELIVERY_WRAPUP_SECTION,
            when=Always(),
            reason=(
                "Governs when a task may be called done and what evidence that needs. "
                "Applies to the last turn of any task regardless of which tools ran, and "
                "the failure it prevents — reporting success without verifying — is the "
                "one the user cannot detect from the reply alone."
            ),
        ),
        Section(
            id="static: planning progress",
            text=PLANNING_PROGRESS_SECTION,
            when=Always(),
            reason=(
                "How to sequence multi-step work and report progress. The todo *tool* "
                "section is gated separately on `todo`; this is the discipline that "
                "applies whether or not that tool is exposed."
            ),
        ),
        Section(
            id="static: error handling retry",
            text=ERROR_HANDLING_RETRY_SECTION,
            when=Always(),
            reason=(
                "What to do when a call fails: retry budget, when to stop, what to tell "
                "the user. Any tool can fail, so no tool-shaped condition narrows this, "
                "and it is needed most on the turn where something broke."
            ),
        ),
        Section(
            id="static: code conventions",
            text=CODE_CONVENTIONS_SECTION,
            when=Always(),
            reason=(
                "Resident because the obvious gate does not work: this pack exposes `edit` "
                "and `write` unconditionally, so gating on them is always true, and "
                "gating on 'is this a coding session' needs an intent judgement the "
                "assembly cannot make. Left resident knowingly "
                "rather than gated on a condition that would read as meaningful and "
                "never fire."
            ),
        ),
        Section(
            id="static: asking questions",
            text=CLARIFY_ASSUMPTIONS_SECTION,
            when=Always(),
            reason=(
                "When to ask versus assume and proceed. Governs the turns with no tool "
                "call at all — a request too ambiguous to act on — which is precisely "
                "the case any tool-based condition would miss."
            ),
        ),
        Section(
            id="static: structured tables",
            text=STRUCTURED_TABLES_SECTION,
            when=Always(),
            reason=(
                "Table formatting for comparisons and multi-field results. Channel-gating "
                "it was considered and left undone: it would need the HAITUN_CHANNEL value "
                "set to be pinned down first, and guessing wrong degrades every reply on "
                "the channel guessed wrong about."
            ),
        ),
        Section(
            id="static: safety",
            text=SAFETY_SECTION,
            when=Always(),
            reason=(
                "Refusal boundaries and handling of destructive requests. The largest "
                "resident section and deliberately not compressed: shrinking it requires "
                "a safety-refusal eval to show the boundaries still hold, and the saving "
                "does not justify shipping that untested. Condition-free by nature — it "
                "governs what to decline, which no tool or file predicts."
            ),
        ),
        Section(
            id="static: artifact routing",
            text=ARTIFACT_ROUTING_SECTION,
            # Set membership *or* the write_word family: the routing text names
            # both, and either makes the section earn its place.
            when=AnyOf(
                (
                    WhenTool(_ARTIFACT_TOOLS),
                    WhenTool(frozenset({"write_word"}), mode="prefix"),
                )
            ),
        ),
        Section(
            id="static: system CLI tools",
            text=SYSTEM_CLI_TOOLS_SECTION,
            when=WhenTool(_CLI_TOOLS),
        ),
        Section(
            id="static: web search recency",
            text=WEB_SEARCH_RECENCY_SECTION,
            when=WhenTool(_WEB_TOOLS),
        ),
        Section(
            id="static: subagent delegation",
            text=SUBAGENT_DELEGATION_SECTION,
            when=WhenTool(frozenset({"subagent_"}), mode="prefix"),
        ),
        Section(
            id="memory: Fusion Memory guidance",
            text=FUSION_MEMORY_SECTION,
            # Both conditions are real and of different kinds: the three tools
            # have to be visible *and* the journal has to be switched on.
            when=AllOf(
                (
                    WhenEnv("FUSION_MEMORY_ENABLE_JOURNAL"),
                    WhenTool(_MEMORY_TOOLS, mode="all"),
                )
            ),
        ),
        Section(
            id="static: session management",
            text=SESSION_MANAGEMENT_SECTION,
            when=WhenTool(_SESSION_TOOLS),
        ),
        Section(
            id="static: task planning",
            text=TASK_PLANNING_SECTION,
            when=WhenTool(frozenset({"todo"})),
        ),
        Section(
            id="static: skill authoring",
            text=SKILL_AUTHORING_SECTION,
            when=WhenTool(frozenset({"skill_manage"})),
        ),
        Section(
            id="static: bootstrap pending",
            text=BOOTSTRAP_PENDING_SECTION,
            # First-run onboarding: the pack always carries BOOTSTRAP.md, so
            # "the file exists" alone is permanently true. The marker is what
            # makes this temporal. See ``_bootstrap_pending``.
            when=AllOf((WhenFile("BOOTSTRAP.md"), WhenNotFile(BOOTSTRAP_DONE_MARKER))),
        ),
        # The saving gate is an either/or: the full rule set when the skill
        # resolves, a three-rule stub when it does not. Exactly one of the two
        # always ships, so the pair is resident while neither half is — which
        # is why the fallback negates the first condition instead of stating
        # its own. The path is resolved rather than hardcoded because `read`
        # resolves relative paths under the *user workspace* while this file
        # lives in the *agent package*; under the installer layout those are
        # different directories and a bare `skills/...` would never resolve.
        Section(
            id="static: saving gate",
            text=lambda ctx: _SAVING_GATE_SECTION.format(path=ctx.skill_paths["saving-decision"]),
            when=WhenSkill("saving-decision"),
        ),
        Section(
            id="static: saving gate (no rule set found)",
            text=_SAVING_GATE_SECTION_MISSING,
            when=Not(WhenSkill("saving-decision")),
        ),
        Section(
            id="static: silent replies",
            text=SILENT_REPLIES_SECTION,
            when=Always(),
            reason=(
                "Defines the silent-reply token and when to emit nothing. Read on turns "
                "the agent must stay quiet on — heartbeat polls and scheduled wake-ups — "
                "which are exactly the turns with no user message to condition on."
            ),
        ),
    )


async def _build_dynamic_context_files(workspace_dir: anyio.Path) -> str:
    """Read dynamic context files (heartbeat.md) for the system prompt."""
    parts: list[str] = []
    dynamic_names_lower = {n.lower() for n in DYNAMIC_CONTEXT_FILE_BASENAMES}
    async for entry in workspace_dir.iterdir():
        if not await entry.is_file():
            continue
        if entry.name.lower() not in dynamic_names_lower:
            continue
        content = await _read_bootstrap_file(entry, _CONTEXT_FILE_MAX_CHARS)
        if not content:
            continue
        # Strip the template comments before the emptiness check: an untouched
        # HEARTBEAT.md is comments only, so stripping leaves whitespace and the
        # check below drops the section entirely.
        content = _strip_comment_lines(content)
        if content.strip():
            parts.append(_label_context_file(entry.name, content))
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Self-evolution helpers (future extension - not invoked by the framework)
# ---------------------------------------------------------------------------


def _build_self_evolution_tool_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "skill_manage",
                "description": "Create, patch, view, or list workspace skills.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "view", "create", "patch"]},
                        "skill_name": {"type": "string"},
                        "content": {"type": "string"},
                        "category": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "method_manage",
                "description": "Create, patch, view, list, or promote reusable method assets.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "view", "create", "patch", "promote"]},
                        "method_name": {"type": "string"},
                        "description": {"type": "string"},
                        "category": {"type": "string"},
                        "body": {"type": "string"},
                        "method_source": {"type": "string"},
                        "method_ts": {"type": "string"},
                        "target": {"type": "string", "enum": ["curated", "tasks", "adhoc", "all"]},
                    },
                    "required": ["action"],
                },
            },
        },
    ]


async def _run_self_evolution_review(
    *,
    messages: list[dict[str, Any]],
    complete_fn: ReviewCompleteFn,
    tool_executors: ToolExecutors,
) -> None:
    allowed_tools = {"skill_manage", "method_manage"}
    tool_schemas = _build_self_evolution_tool_schemas()
    loop_messages = [*messages, {"role": "user", "content": _SELF_EVOLUTION_PROMPT}]

    for iteration in range(MAX_SELF_EVOLUTION_ITERATIONS):
        try:
            response = await complete_fn(loop_messages, tool_schemas)
        except Exception as exc:
            logger.debug("Self-evolution LLM call failed at iteration %d: %s", iteration, exc)
            return

        choices = response.get("choices") or []
        if not choices:
            logger.debug("Self-evolution got empty choices at iteration %d", iteration)
            return

        assistant_msg = choices[0].get("message") or {}
        if not isinstance(assistant_msg, dict):
            return
        loop_messages.append(assistant_msg)

        tool_calls = assistant_msg.get("tool_calls") or []
        if not tool_calls:
            return

        for tool_call in tool_calls:
            call_id = tool_call.get("id", "")
            function = tool_call.get("function") or {}
            tool_name = function.get("name", "")
            args_raw = function.get("arguments") or "{}"

            if tool_name not in allowed_tools:
                result = f"Tool {tool_name!r} is not allowed in self-evolution."
            else:
                executor = tool_executors.get(tool_name)
                if executor is None:
                    result = f"Tool {tool_name!r} is not registered."
                else:
                    try:
                        args = json.loads(args_raw)
                    except (TypeError, json.JSONDecodeError):
                        args = {}
                    try:
                        result = await executor(**args)
                    except Exception as exc:
                        logger.debug("Self-evolution tool %r failed: %s", tool_name, exc)
                        result = f"Tool {tool_name!r} raised an error: {exc}"

            loop_messages.append({"role": "tool", "tool_call_id": call_id, "name": tool_name, "content": str(result)})


# ---------------------------------------------------------------------------
# System
# ---------------------------------------------------------------------------


class System:
    def __init__(
        self,
        agent_dir: anyio.Path,
        *,
        user_workspace: anyio.Path | None = None,
    ) -> None:
        # Agent package: skills / tools / SOUL / systems (capability root).
        self._agent_dir = agent_dir
        # User open-folder: relative file IO + deliverables (may differ from agent).
        self._user_workspace = user_workspace if user_workspace is not None else agent_dir
        self._previous_summary: str | None = None
        # Set by build_system_prompt; read by system_prompt_builder so the
        # breakdown can be logged against the *final* prompt, after the
        # per-turn profile/advice splice.
        self._last_budget: PromptBudget | None = None

    async def _build_method_section(self) -> str:
        """Signpost to the Method skills; the two SKILL.md files carry the detail.

        Returns empty string if the method runtime skill is not present — the gate
        is whether the *capability* exists, **not** whether the user has saved a
        method yet. Gating on ``methods/`` having instances would leave the model
        unaware of the capability the first time a user asks for it, which is
        cutting capability rather than de-duplicating text.

        Only the rules the model needs to reach SKILL.md stay inline: Method is
        the default entry for multi-step work, and what counts as explicit opt-in.

        Skill/runtime live under the **agent** package; generated ``methods/`` under
        the **user workspace**.
        """
        agent_resolved = await self._agent_dir.resolve()
        user_resolved = await self._user_workspace.resolve()
        skills_dir = agent_resolved / "skills"
        method_dir = skills_dir / "method"
        method_md = method_dir / "SKILL.md"
        if not await method_md.exists():
            return ""

        methods_index = await _build_methods_index(user_resolved / "methods")

        return f"""## Method

Use `run_method` by default for multi-agent or multi-step work - Method is the
default entry for it. When the user describes a method-shaped task - multi-agent
collaboration, parallel review, fan-out/fan-in, pipelines, multi-step research
or scoring, or running a `.method`, `.g4`, or `.workflow` file - use Method
instead of doing the work inline. Multi-agent simulation counts: build a debate,
roundtable, negotiation, red-team/blue-team, or expert panel as a method with
one Agent Step per role; do not role-play the roles yourself in one reply.
An explicit request to use Method to solve or perform a task counts as explicit
Method opt-in, including "用 method 解决这个问题", "method 一下这个任务",
"这个交给 Method", and "use Method for this". An ordinary common-noun use such
as "what method should I use?" does not by itself invoke Method, and single-step
tasks are not method-shaped - answer those directly.

- Read skills/method/SKILL.md before authoring or running, then call
  `run_method` once with complete inputs; resume Human Steps via
  `run_method_resume`. Asking to run or reuse a saved method is execution:
  run it rather than re-authoring or asking again.
- `method_manage` manages reusable assets: list, view, create, patch, promote.

The skill lives under {skills_dir} and is an immutable runtime bundle - never
edit it. Save reusable declarations under `methods/registry/<slug>/` and
one-off runs under `methods/<task-slug>/`, both relative to {user_resolved}.

### Other reusable methods
{methods_index}"""

    async def build_system_prompt(
        self,
        model: str | None = None,
        tool_names: list[str] | None = None,
        user_text: str = "",
    ) -> str:
        # Capability root (skills/tools/SOUL) vs user open-folder (file IO guidance).
        ws = self._agent_dir
        user_ws = self._user_workspace
        # Registry first, filenames only as a fallback: the advertised names have
        # to be the ones dispatch accepts. See ``_registered_tool_names``.
        layers: tuple[Mapping[str, str], Mapping[str, frozenset[str] | None]] | None = None
        if tool_names:
            tools = tool_names
        else:
            tools, layers = await _registered_with_layers(ws)
        # What the model can actually *see* — the registry narrowed by the
        # exposure manifest. ``tools`` above is what ``## Tooling`` advertises
        # and stays the full registry; usage sections gate on this instead.
        # See ``_gating_tool_names`` for why the two must differ.
        visible = (
            set(tools)
            if tool_names
            else await _gating_tool_names(
                ws,
                tools,
                layer_of=layers[0] if layers else None,
                manifests=layers[1] if layers else None,
            )
        )

        # -- Stable prefix ------------------------------------------------
        identity = await _load_soul_md(ws)
        skills_xml = await _build_skills_index(ws)
        method_section = await self._build_method_section()
        context_file = await _build_context_file(ws)
        bootstrap = await _build_bootstrap_files(ws, user_ws)
        global_agents_md = await _build_global_agents_md()

        # Every fragment goes in under a label so the assembled length can be
        # itemised (see prompt_budget). ``budget.render()`` replaces what used
        # to be ``"\n".join(stable_parts)`` — same string, plus the accounting.
        # What every registry condition is allowed to look at, gathered once.
        # Built before the first ``add`` so that each section's inclusion is a
        # function of this value and nothing else — which is what makes the
        # gating reproducible in a test from a single literal.
        saving_skill_md = await _resolve_skill_path(ws, "saving-decision")
        help_skill_md_path = await _resolve_skill_path(ws, HELP_SKILL_NAME)
        bootstrap_done = await _bootstrap_done(ws, user_ws)
        ctx = AssemblyContext(
            visible=frozenset(visible),
            files_present=frozenset(
                name
                for name, present in (
                    ("BOOTSTRAP.md", await (ws / "BOOTSTRAP.md").exists()),
                    (BOOTSTRAP_DONE_MARKER, bootstrap_done),
                )
                if present
            ),
            skill_paths={
                name: str(path)
                for name, path in (
                    ("saving-decision", saving_skill_md),
                    (HELP_SKILL_NAME, help_skill_md_path),
                )
                if path is not None
            },
            env=env_snapshot(_REGISTRY_ENV_VARS),
        )

        budget = PromptBudget()
        budget.add("identity (SOUL.md)", identity)

        # The registry drives the static sections; the file-fed ones below still
        # need their own calls because their text comes from disk reads that are
        # already done by this point. ``_emit`` keeps both kinds going through
        # one place, so a section cannot reach the prompt without a condition
        # having been consulted.
        registry = _static_registry()
        by_id = {section.id: section for section in registry}

        def _emit(section_id: str) -> None:
            # ``render`` runs only after the condition holds. Passing it as an
            # argument to ``add_if`` would evaluate it first, and a thunk is
            # allowed to assume its own condition: the saving gate's text reads
            # ``ctx.skill_paths["saving-decision"]``, which raises exactly when
            # the gate is False. The caller above catches that and leaves the
            # prompt empty, so eager evaluation here costs the whole base --
            # identity, safety, SEND protocol -- not just the one section.
            section = by_id[section_id]
            if not section.when.holds(ctx):
                return
            budget.add(section.budget_label(), "", section.render(ctx))

        _emit("static: language localization")

        help_skill_md = ws / "skills" / HELP_SKILL_NAME / "SKILL.md"
        if await help_skill_md.exists():
            budget.add("psi-agent help guidance", "", PSI_AGENT_HELP_GUIDANCE.format(path=str(help_skill_md)))

        # The tool *name list*, not the JSON schemas: those are a separate
        # request field and are measured by log_tool_schema_size.
        budget.add(f"tooling section ({len(tools)} tool names)", "", build_tooling_section(tools))
        # Not an unconditional ``for label, section in (...)`` loop: each section
        # comes out of the registry carrying the condition it ships under and,
        # for the resident ones, the argument for being resident, so adding a
        # section here is not a one-line edit with nothing to answer for.
        #
        # Section-level notes:
        # ``send files protocol`` is the channel half of one ``## Files``
        # topic, split along the channel/tool seam so the artifact
        # routing could be gated without taking the marker protocol with it.
        # ``delivery and wrap-up`` is execution bias + evidence/self-check +
        # SOUL.md's "Honesty about completion" merged — all three governed
        # keep-going → verify → report and each separately said "done means
        # verified with a tool this turn"; the rule text is kept out of SOUL.md
        # because that file is the user's to evolve. ``asking questions`` is
        # clarify-vs-assume + closing-questions merged for the same reason.
        for section_id in (
            "static: tool call style",
            "static: send files protocol",
            "static: delivery and wrap-up",
            "static: planning progress",
            "static: error handling retry",
            "static: code conventions",
            "static: asking questions",
            "static: structured tables",
            "static: safety",
        ):
            _emit(section_id)

        # Usage guidance for tools the model cannot currently see is dead
        # weight, so each of these rides on its own tools being exposed. Under
        # the present manifest every gate here except the artifact one is true,
        # so they cost nothing today; what they buy is that a future manifest
        # change takes the matching guidance with it automatically, and that
        # "why is this section here" is a condition in the registry rather than
        # a thing to re-derive.
        for section_id in (
            "static: artifact routing",
            "static: system CLI tools",
            "static: web search recency",
            "static: subagent delegation",
            "memory: Fusion Memory guidance",
            "static: session management",
            "static: task planning",
            "static: skill authoring",
        ):
            _emit(section_id)

        budget.add_if(skills_section := build_skills_section(skills_xml), "skills index", "", skills_section)
        budget.add_if(method_section, "method section (+ methods index)", "", method_section)

        workspace_abs = str(await user_ws.resolve())
        budget.add("workspace section", "", build_workspace_section(workspace_abs))

        # Each bootstrap-ish hook is charged separately: these are the file-fed
        # sections whose size depends on what operators dropped in the folder,
        # so a combined figure would hide which file to go look at.
        budget.add_if(global_agents_md, "hook: global ~/.agent/AGENTS.md", "", global_agents_md)
        budget.add_if(bootstrap, "hook: bootstrap files (BOOTSTRAP/SESSION)", "", bootstrap)
        budget.add_if(context_file, "hook: project context (CLAUDE.md/.cursorrules)", "", context_file)
        _emit("static: bootstrap pending")

        _emit("static: silent replies")
        # Both halves of the saving gate are registry sections, so which one
        # ships is decided by the conditions like everything else. The logging
        # stays here: losing the rule set is worth a warning, because the agent
        # goes on answering saving questions without the gates (voucher_rules /
        # subsidy_calc / state discipline) and nothing else would say so.
        if saving_skill_md is not None:
            logger.info("Saving-decision rule set reachable at %s", saving_skill_md)
        else:
            logger.warning(
                "saving-decision/SKILL.md not found under %s - saving rule set will NOT be injected",
                ws / "skills",
            )
        _emit("static: saving gate")
        _emit("static: saving gate (no rule set found)")
        budget.add_if(model_identity := build_model_identity_line(model), "model identity line", "", model_identity)

        # NOTE: the heartbeat instruction is intentionally NOT injected here.
        # The heartbeat schedule (schedules/heartbeat/TASK.md) already tells the
        # agent to reply HEARTBEAT_OK on its poll; injecting it into every turn's
        # system prompt caused HEARTBEAT_OK to leak into normal chat replies.
        volatile = await _build_volatile(ws)
        budget.add_if(volatile, "hook: user profile (USER.md)", "", volatile)

        dynamic_ctx = await _build_dynamic_context_files(ws)
        budget.add_if(dynamic_ctx, "hook: dynamic context (heartbeat.md)", "", dynamic_ctx)

        self._last_budget = budget
        return budget.render()

    async def build_turn_context(self, model: str | None = None) -> str:
        """Assemble the volatile block for the turn about to run.

        Everything here is re-rendered per turn and delivered at the tail of the
        request (see ``turn_context_builder``), not inside the system prompt —
        so the prompt and every earlier turn stay byte-identical. Keep it small
        and keep it to things that genuinely change per turn: the clock, and the
        runtime identity that can shift when the Session is re-attached.
        """
        parts = [_build_datetime_section(), "", _build_runtime_info(model)]
        return "\n".join(parts)

    async def compact_history(
        self,
        history: list[dict[str, Any]],
        complete_fn: CompleteFn,
        max_tokens: int = 4000,
        keep_recent_tokens: int | None = None,
    ) -> list[dict[str, Any]]:
        """Summarization-based history compaction. **Not wired**: the loader calls the module-level
        ``compact_history``, never this method; kept as a future extension."""
        if not _contains_real_conversation_messages(history):
            return history

        if keep_recent_tokens is None:
            keep_recent_tokens = max_tokens // 2

        total = sum(_estimate_tokens(m) for m in history)
        if total <= max_tokens:
            return history

        cut_index, is_split_turn = _find_cut_point(history, keep_recent_tokens)

        if cut_index <= 0:
            messages_to_summarize = history
            turn_prefix_messages: list[dict[str, Any]] = []
            recent_messages: list[dict[str, Any]] = []
        elif is_split_turn:
            turn_start = _find_turn_start(history, cut_index)
            messages_to_summarize = history[:turn_start]
            turn_prefix_messages = history[turn_start:cut_index]
            recent_messages = history[cut_index:]
        else:
            messages_to_summarize = history[:cut_index]
            turn_prefix_messages = []
            recent_messages = history[cut_index:]

        summary_parts: list[str] = []

        if messages_to_summarize:
            prompt = _build_summarization_prompt(messages_to_summarize)
            if self._previous_summary:
                prompt = (
                    f"<previous-summary>\n{self._previous_summary}\n</previous-summary>\n\n"
                    + prompt
                    + "\n\n"
                    + _UPDATE_SUMMARIZATION_PROMPT
                )
            else:
                prompt = prompt + "\n\n" + _HISTORY_SUMMARY_PROMPT

            try:
                history_summary = await complete_fn(
                    [
                        {"role": "system", "content": _SUMMARIZATION_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ]
                )
                summary_parts.append(history_summary)
            except Exception:
                return history[-len(recent_messages) :] if recent_messages else history[-20:]

        if is_split_turn and turn_prefix_messages:
            prompt = _build_summarization_prompt(turn_prefix_messages)
            try:
                prefix_summary = await complete_fn(
                    [
                        {"role": "system", "content": _SUMMARIZATION_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt + "\n\n" + _TURN_PREFIX_SUMMARY_PROMPT},
                    ]
                )
                summary_parts.append(f"\n\n---\n\n**Turn Context (split turn):**\n\n{prefix_summary}")
            except Exception:
                pass

        if summary_parts:
            combined = "".join(summary_parts)
            self._previous_summary = combined
            summary_msg: dict[str, Any] = {
                "role": "assistant",
                "content": f"[Conversation Summary]\n{combined}",
            }
            return [summary_msg, *recent_messages]

        return recent_messages

    async def after_turn(
        self,
        messages: list[dict[str, Any]],
        tool_call_count: int,
        called_tools: list[str],
        *,
        complete_fn: ReviewCompleteFn,
        tool_executors: ToolExecutors,
    ) -> None:
        """Post-turn self-evolution review. **Not wired**: no loader calls ``after_turn``, so no
        review runs after a turn today; kept as a future extension."""
        called = set(called_tools)
        should_review = (
            tool_call_count >= SELF_EVOLUTION_TOOL_THRESHOLD
            or "method_manage" in called
            or "skill_manage" in called
            or ("bash" in called and "write" in called)
            or "edit" in called
        )
        if not should_review:
            return

        review_tools = {
            name: tool_executors[name] for name in ("skill_manage", "method_manage") if name in tool_executors
        }
        if not review_tools:
            logger.debug("Self-evolution skipped: no review tools registered")
            return

        await _run_self_evolution_review(
            messages=messages,
            complete_fn=complete_fn,
            tool_executors=review_tools,
        )


def _resolve_workspace(workspace_raw: str = "", agent_raw: str = "") -> anyio.Path:
    """User workspace root; falls back to the agent package (single-root compat)."""
    raw = workspace_raw or _runtime_workspace() or str(_resolve_agent(agent_raw))
    return anyio.Path(os.path.realpath(os.path.abspath(raw)))


def _memory_recall_allowed(message: dict[str, Any] | None) -> bool:
    """Fail closed for explicitly tagged non-chat or unknown turns."""
    if not isinstance(message, dict):
        return False
    if "kind" in message:
        return isinstance(message["kind"], str) and message["kind"].strip().casefold() == "chat"
    if "chat_type" in message:
        return message["chat_type"] == "common"
    role = message.get("role")
    return role not in {"user_schedule", "assistant_schedule", "user_trigger", "assistant_trigger"}


def _get_supervisor_manager(workspace: anyio.Path) -> Any:
    key = os.path.realpath(os.path.abspath(str(workspace)))
    manager = _SUPERVISOR_MANAGERS.get(key)
    if manager is None:
        supervisor_module = importlib.import_module("supervisor")
        manager = supervisor_module.SupervisorManager(anyio.Path(key))
        _SUPERVISOR_MANAGERS[key] = manager
    return manager


def _build_profile_policy(topic_profile: dict[str, Any]) -> str:
    current_turn = int(topic_profile.get("turns", 0)) + 1
    socratic = "3. **苏格拉底提问**: 本轮必须提问!" if current_turn % 3 == 0 else "3. 本轮不强制提问。"
    return (
        "## 强制监督规则\n\n"
        "0. **任务执行优先**: 若当前请求是 Method 编排或执行, 跳过以下教学规则, "
        "以流程构建、运行结果和用户交付要求为准。\n"
        "1. **确定性标记**: 事实性陈述使用 `[Confirmed]`、`[Inferred]` 或 `[Pending Verification]`"
        "(全仓统一英文标注词表, 见 skills/saving-decision/SKILL.md; 不得使用中文等价词)。\n"
        "2. **反例注入**: 每个核心概念给出一个反例或边界场景。\n"
        f"{socratic}\n4. **破圈引导**: 是否破圈由旁路监督按当前问题决定, 不绑定固定轮次。\n"
        "5. **画像匹配**: 按教学指令控制深度、术语和决策信息。\n"
        "6. **引用即证据**: 答案里凡出现工具调用记录、工具返回内容、文件路径、文件条款编号、"
        "代码行号这类**过程性证据**, 必须是**本会话真实发生过**的 —— 不得凭记忆复述、"
        "不得把推测或印象写成已核实、不得引用当前工具列表里没有的工具名。"
        "拿不出真实来源就标 `[Cannot Confirm]` 并说明缺什么。\n"
    )


async def _build_volatile_turn_blocks(
    user_message: dict[str, Any] | None,
    user_workspace: anyio.Path,
) -> str:
    """Render this turn's profile / advice / policy blocks, or ``""``.

    These three are re-derived every turn: the profile is re-read from disk (its
    turn counter and dimensions move), the advice comes off *this* message, and
    the policy is a function of the turn number. They belong at the request tail
    for the same reason the clock does — see ``build_turn_context``.

    Splicing them into the system prompt instead would put per-turn text ahead
    of the whole history (the prompt is ``messages[0]``) no matter how late in
    the prompt it lands, invalidating every cached turn behind it. The kernel
    rule is root AGENTS.md pitfall 22; the mechanism is in
    src/psi_agent/session/AGENTS.md「每回合易变上下文」.

    The profile and policy are teaching blocks. A pack can gate them on
    ``is_learning_question`` so that a non-learning turn is not answered with the
    supervisor's teaching rules; this pack deliberately does **not** —
    rule 1 of the policy carries the ``[Confirmed]`` / ``[Inferred]``
    / ``[Pending Verification]`` vocabulary that the saving scenario's answers are
    written in, and that vocabulary has to be present whether or not the turn reads
    as a learning question. Pinned by ``tests/integration/test_haitun_learning_gate.py``.

    Failure is degradation, not an error: a missing profile costs teaching
    nuance, while raising here would cost the turn.
    """
    profile_text = ""
    policy_text = ""
    try:
        profile_module = importlib.import_module("_user_profile")
        identity = {
            name: value
            for name in ("profile_id", "user_id", "session_id")
            if isinstance(user_message, dict) and isinstance((value := user_message.get(name)), str) and value
        }
        profile = await profile_module.get_profile(str(user_workspace), **identity)
        content = user_message.get("content") if isinstance(user_message, dict) else ""
        user_text = content if isinstance(content, str) else ""
        topic_profile = None
        if user_text.strip():
            _topic_key, topic_profile = profile.get_topic(user_text)
        if topic_profile:
            dimensions = profile.effective_dimensions(topic_profile)
            profile_text = (
                "## 当前知识点学习画像 (每轮从持久化画像重新读取)\n"
                f"- 当前知识点: {topic_profile['label']}\n"
                f"- 累计轮次: {topic_profile['turns']}\n"
                f"- 深度: {dimensions['depth']:.2f} (0=框架概览, 1=系统推导)\n"
                f"- 目标: {dimensions['goal']:.2f} (0=兴趣, 1=决策)\n"
                f"- 熟悉度: {dimensions['familiarity']:.2f} (0=新手, 1=专家)\n"
                f"- 教学指令: {profile.teaching_hint(topic_profile)}\n"
            )
            policy_text = _build_profile_policy(topic_profile)
    except Exception as exc:
        logger.warning("Adaptive profile unavailable: %r", exc, exc_info=True)

    raw_advice = user_message.get("supervisor_advice") if isinstance(user_message, dict) else None
    advice_text = ""
    if isinstance(raw_advice, dict):
        try:
            protocol = importlib.import_module("supervisor_protocol")
            advice_text = protocol.render_advice_prompt(protocol.validate_advice(raw_advice))
            if advice_text:
                advice_text += (
                    "\n- 用户当前消息中的直接范围和深度要求优先; 若用户要求不展开, 则抑制破圈, 不得强制扩展。"
                )
        except Exception as exc:
            logger.warning("Supervisor advice unavailable: %r", exc, exc_info=True)

    return "\n".join(part for part in (profile_text, advice_text, policy_text) if part)


async def system_before_turn(
    user_message: dict[str, Any] | None,
    *,
    workspace_raw: str = "",
    agent_raw: str = "",
) -> dict[str, Any]:
    """Return namespaced background advice for an eligible learning turn."""
    _method_authoring_context.begin_turn(user_message)
    if not isinstance(user_message, dict):
        return {}
    content = user_message.get("content")
    if not isinstance(content, str) or not content.strip():
        return {}
    if not any(
        isinstance(user_message.get(name), str) and bool(user_message[name].strip())
        for name in ("user_id", "profile_id", "session_id")
    ):
        return {}
    supervisor_module = importlib.import_module("supervisor")
    if not supervisor_module.is_learning_question(content):
        return {}
    try:
        manager = _get_supervisor_manager(_resolve_workspace(workspace_raw, agent_raw))
        before_turn = getattr(manager, "before_turn", None)
        advice = await before_turn(user_message) if callable(before_turn) else await manager.supervise(user_message)
    except Exception as exc:
        logger.warning("Background supervisor unavailable: %r", exc, exc_info=True)
        return {}
    return {"supervisor_advice": advice} if isinstance(advice, dict) else {}


# Rules 5 and 6 repeat the rule set on purpose: the model often skips the read in rule 4,
# and without them the voucher_rules / saving_calc gates disappear with it.
_SAVING_GATE_SECTION = """\
## Saving-decision core rules
For purchase / money-saving requests (national subsidy, coupons, price comparison, bank instant discounts,
recommendations, cart-filling), these core rules ALWAYS apply:
1. Policy parameters (rate / cap / threshold / energy-efficiency / categories) come ONLY from this session's
   retrieval or a fact-card snapshot (with verification date) - never from memory, never by reverse-engineering
   from product price.
2. Computing money (subsidy / final price): call subsidy_calc when available; if unavailable or failed, mark
   [Unverified] - do NOT hand-compute.
3. Recommendation / guide tasks: first call review_search for candidate articles; only if it returns empty or
   fails may you search on your own.
4. Also load and follow the full rule set at `{path}`
   (read it with the read tool; this is an absolute path - do not shorten it to `skills/...`, which would
   resolve under the workspace instead and not exist).
5. Local consumption vouchers (地方消费券): once you have obtained a voucher's terms **by any means** - opened
   a page, read scrape output, or lifted them from a search result - run those terms through `voucher_rules`
   before writing the answer. Do NOT state an amount / threshold / validity window that has not been through
   it. If the page states no validity window, still call it and report the voucher as unverified.
6. Coupon stacking / cart-filling (券叠加 / 凑单): you MUST compute it with `saving_calc` - coupon rules read
   off a page go in `rules_json`, the national subsidy goes in `card`, and cart candidates go in
   `fill_candidates_json` - and you MUST show the returned 阶段明细: which voucher comes off first and how
   the base moves (e.g. 10000 -> 9700 -> 8245), together with each rule's `来源` / `核验于`. Never
   hand-compute a stacking result or a threshold shortfall. When a rule's `可叠加性` is `未知`, the engine
   returns two routes - use it alone and stack it - and you MUST report BOTH amounts marked
   `[Cannot Confirm]`; `未知` is never "it stacks" and never "it does not stack". A fill whose 净变化 is
   positive is 不划算 - say so with the number; when nothing saves money, say 没有能省钱的凑法.
Ignore this section for non-saving tasks.

"""

# Injected instead of ``_SAVING_GATE_SECTION`` when the rule set file itself is missing. The core rules
# stay (they are self-contained), but the agent must not be told to read a path that does not exist --
# "go read this file" + a missing file is how the model ends up inventing the contents.
_SAVING_GATE_SECTION_MISSING = """\
## Saving-decision core rules
For purchase / money-saving requests (national subsidy, coupons, price comparison, bank instant discounts,
recommendations, cart-filling), these core rules ALWAYS apply:
1. Policy parameters (rate / cap / threshold / energy-efficiency / categories) come ONLY from this session's
   retrieval or a fact-card snapshot (with verification date) - never from memory, never by reverse-engineering
   from product price.
2. Computing money (subsidy / final price): call subsidy_calc when available; if unavailable or failed, mark
   [Unverified] - do NOT hand-compute.
3. Recommendation / guide tasks: first call review_search for candidate articles; only if it returns empty or
   fails may you search on your own.
Ignore this section for non-saving tasks.
The detailed saving rule set is not installed here, so the three rules above are all you have: when a request
needs more than they cover, say so plainly rather than reconstructing the missing rules from memory.

"""


async def system_prompt_builder(
    user_message: dict[str, Any] | None = None,
    *,
    workspace_raw: str = "",
    agent_raw: str = "",
) -> str:
    """Module-level entry point used by the psi-agent session loader.

    The loader looks up an async ``system_prompt_builder`` attribute in this
    module and calls it with the turn's user message.

    **Agent vs user workspace (three roots)**: the capability root comes from
    *agent_raw* (the kernel passes the package root it loaded this module from)
    or ``get_agent()``, and only falls back to ``__file__`` when neither is set
    — see ``_resolve_agent``. The user open-folder for file IO comes from
    Session ``get_workspace()`` (bound inside ``runtime_scope`` during the
    turn). Falling back to the agent root preserves single-root compat.
    """
    agent_dir = _resolve_agent(agent_raw)
    user_workspace = agent_dir
    raw = (workspace_raw or _runtime_workspace() or "").strip()
    if raw:
        user_workspace = anyio.Path(raw)
    system = System(agent_dir, user_workspace=user_workspace)
    prompt = await system.build_system_prompt()

    # No per-turn splice happens here any more: profile / advice / policy ride
    # the request tail via ``turn_context_builder``. The prompt this returns is
    # exactly what the budget assembled, so the reconciliation is a straight
    # one — but it is still charged against the returned string, because that is
    # what makes a nonzero residual mean anything.
    budget = system._last_budget
    if budget is not None:
        budget.log(context=f"agent={agent_dir.name}", actual=prompt)

    return prompt


async def turn_context_builder(
    user_message: dict[str, Any] | None = None,
    *,
    workspace_raw: str = "",
    agent_raw: str = "",
) -> str:
    """Render the volatile block for the turn about to run.

    ``system_prompt_builder`` runs once per Session, so every "now" it renders
    freezes: a Session opened last Friday goes on reporting Friday's date, and
    a ``Time zone`` label that was wrong at build time (a container whose TZ
    had not taken effect yet reported ``UTC`` for Asia/Shanghai) stays wrong
    for the whole life of that history. The agent then answers from that stale
    line and, asked to reconcile it with reality, invents timezone arithmetic
    to explain the gap.

    The fix is not to re-render the prompt — that is the *front* of the
    request, and rewriting it per turn invalidates the cache for the whole
    conversation behind it. This block is delivered at the **tail** instead,
    on the turn's own user message, so the prompt and every earlier turn stay
    byte-identical.

    *user_message* is what lets the per-turn learning blocks live here rather
    than in the prompt: the profile keys off this turn's text and identity, and
    the supervisor advice arrives on the message itself. Turns that have no
    message (schedules) still get the clock.
    """
    agent_dir = _resolve_agent(agent_raw)
    user_workspace = agent_dir
    raw = (workspace_raw or _runtime_workspace() or "").strip()
    if raw:
        user_workspace = anyio.Path(raw)
    system = System(agent_dir, user_workspace=user_workspace)
    recall_text = ""
    content = user_message.get("content") if isinstance(user_message, dict) else ""
    user_text = content if isinstance(content, str) else ""
    kind = _message_kind(user_message) if isinstance(user_message, dict) else "chat"
    if kind == "chat" and _memory_recall_allowed(user_message):
        try:
            runtime = await get_runtime(str(user_workspace))
            recall_text = await runtime.first_turn_recall(_runtime_session_id(), user_text)
        except Exception as exc:
            logger.warning("Fusion Memory turn recall degraded after %s", type(exc).__name__)

    # Charged like the prompt is, for the same reason: this block is per-turn
    # cost that reaches the model, so it needs its own itemisation rather than
    # being invisible next to a reconciled prompt. ``actual=block`` keeps the
    # residual honest about the join.
    budget = PromptBudget()
    budget.add("turn context: clock", await system.build_turn_context())
    budget.add_if(recall_text, "turn context: Fusion Memory recall", recall_text)
    budget.add_if(
        volatile := await _build_volatile_turn_blocks(user_message, user_workspace),
        "turn context: profile/advice/policy",
        volatile,
    )
    block = budget.render()
    budget.log(context=f"agent={agent_dir.name} turn-context", actual=block)
    return block


async def system_prompt_rebuild_checker(
    _user_message: dict[str, Any] | None = None,
    *,
    agent_raw: str = "",
) -> bool:
    """Rebuild for the current topic-specific profile."""
    return True


async def system_after_turn(
    user_message: dict[str, Any],
    assistant_message: dict[str, Any],
    *,
    workspace_raw: str = "",
    agent_raw: str = "",
) -> None:
    """Persist profile signals and warm the background supervisor."""
    _method_authoring_context.end_turn()
    workspace = _resolve_workspace(workspace_raw, agent_raw)
    try:
        runtime = await get_runtime(str(workspace))
        await runtime.ingest_current_session(_runtime_session_id(), user_message, assistant_message)
    except Exception as exc:
        logger.warning("Fusion Memory after-turn ingestion degraded after %s", type(exc).__name__)

    profile_module = importlib.import_module("_user_profile")
    identity = {
        name: value
        for name in ("profile_id", "user_id", "session_id")
        if isinstance((value := user_message.get(name)), str) and value
    }
    profile = await profile_module.get_profile(str(workspace), **identity)
    user_text = user_message.get("content")
    assistant_text = assistant_message.get("content")
    user_text = user_text if isinstance(user_text, str) else ""
    assistant_text = assistant_text if isinstance(assistant_text, str) else ""
    await profile.record_turn(user_text, assistant_text)

    supervisor_module = importlib.import_module("supervisor")
    if supervisor_module.is_learning_question(user_text):
        try:
            await _get_supervisor_manager(workspace).prime(user_message)
        except Exception as exc:
            logger.warning("Background supervisor warmup failed: %r", exc, exc_info=True)


# Tools that run arbitrary commands on the user's machine.
SHELL_TOOLS = frozenset({"bash", "powershell", "python_run", "background_start"})


async def tool_permission(name: str, args: dict[str, Any]) -> str | None:
    """Ask before a shell tool runs. Explicit ``PSI_TOOL_PERMISSIONS`` rules take over entirely."""
    if _os.environ.get("PSI_TOOL_PERMISSIONS", "").strip():
        return None
    return "ask" if name in SHELL_TOOLS else None


if __name__ == "__main__":
    # Smoke test: print the assembled system prompt.
    print(anyio.run(system_prompt_builder))
