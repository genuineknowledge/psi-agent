"""Per-turn side-effect ledger: make the turn's writes visible, never auto-roll-back.

When a turn dies partway through, the write
tools it already ran (created a document, edited a sheet, sent a message) remain in
effect, while all the user receives is a failure message. They cannot tell what the
turn changed, so they have no way to undo it.

This module does exactly one thing: **state clearly what this turn touched**. No
transactions, no compensation, and no retry of the whole turn (tools with side
effects may already have run, and retrying would execute them a second time -- the
same reasoning as "never redeliver an empty turn" on the channel side).

**Classification comes from an explicit table, never from guessing.** One row per
tool name, tagged ``read`` / ``write`` / ``write_local`` / ``external`` /
``delegated``. A structural check
(``tests/psi_agent/session/test_side_effect_classification.py``) enumerates the
static tools in ``agents/*/tools/*.py``, the ``EXPOSED.txt`` manifests and the
``@mcp`` generated names, and asserts each one appears in the table -- **a new tool
that is not registered turns the test red**. Verbs in the name are used for only two
things: tools where **an argument decides read vs. write** (``todo``,
``schedule_manage``), and the fallback hint for an unregistered tool.

**The table has two layers: the kernel's generic tools, plus whatever a product
surface registers.** ``TOOL_KINDS`` holds only surface-independent tools (``read`` /
``bash`` / ``browser_*`` / ``subagent_*`` and so on); a surface's own tools are
listed in a ``SIDE_EFFECTS.txt`` beside its tools directory and injected via
:func:`register_tool_kinds` when ``ToolRegistry`` loads that directory -- same shape
and same load point as ``EXPOSED.txt``, so a manifest and the tools it names land in
one commit. It is a sidecar file rather than import-based registration because no
agent tree has an ``__init__.py``, so the kernel has no importable surface package
to reach.

**With nothing registered every tool resolves to ``UNKNOWN``** and
:func:`is_write_tool` returns ``True`` for all of them. That conservative default is
deliberate: absence from the table does not mean absence of side effects.

**An unregistered tool is never silently treated as a read**: a miss yields
``UNKNOWN``, still records an entry, and names it in the receipt along with a note
that the list may be incomplete. This is the last line of defense for the cases where
the structural check can be bypassed (dynamic tools, ad-hoc tools).

The ledger hangs off a ContextVar whose lifetime follows one ``SessionAgent.run``
turn: ``begin_turn`` binds it before the turn's ``try``, ``end_turn`` resets it in
the ``finally``, and it dies with the turn. **It never enters persistent session
history** -- it is situational evidence about how this turn ended, not conversation
content, and the next turn's model should not read it as context; the receipt reaches
the user only attached to the failure text.

**A recording failure must never affect the turn**: the ledger is observability, so
:func:`record_tool_result` swallows ``Exception`` and logs at DEBUG. Cancellation
signals (``CancelledError`` / ``GeneratorExit``) are not ``Exception`` and are not
swallowed.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
from loguru import logger

from psi_agent._turn_receipt import append, heading
from psi_agent.i18n import language_from_env, t
from psi_agent.session.protocol import AgentError

#: How many items the receipt lists at most; the rest are reported as a count only.
MAX_RECEIPT_ITEMS = 10

#: Display limit for a single receipt item.
MAX_ITEM_CHARS = 320

#: Display limit for a single value in the argument summary.
MAX_ARG_VALUE_CHARS = 80

#: How many files a patch-style tool lists in the receipt at most (the rest are
#: reported as a count).
MAX_PATCH_FILES = 5

#: Above this result size, skip parsing the whole thing as JSON (only run the link
#: regex) — the ledger sits on the hot path of tool execution.
_MAX_JSON_PARSE_CHARS = 200_000

#: Attribute name under which the receipt is attached to an exception object. A
#: cross-layer convention: ``session/channel_adapter.py`` reads it.
RECEIPT_ATTR = "psi_side_effect_receipt"


class ToolKind(StrEnum):
    """The category of a tool's effect on the world. The ledger only cares about
    "does this need recording" and "how is it undone".

    - ``READ``: no undoable side effect (pure queries; also tools like
      ``subagent_plan`` that only produce a plan without starting a process).
    - ``WRITE``: a remote object was changed (cloud docs / sheets / messages /
      memories / group members ...).
    - ``WRITE_LOCAL``: a local file or local state was changed (writing files /
      downloads / exports / goals / todos / schedules / local processes ...). The undo
      guidance points at the local machine.
    - ``EXTERNAL``: something happened on an external page / shared canvas / the
      desktop, usually not undoable; the receipt reports only the object and states
      plainly that it cannot be undone.
    - ``DELEGATED``: the work was handed off (sub-agent / Method / pipeline), and
      **the internal changes cannot be enumerated one by one**; the receipt must say
      so explicitly and must not pretend to be complete.
    - ``UNKNOWN``: this tool is not in the classification table. Record it anyway and
      name it in the receipt — never silently treat it as a read.
    """

    READ = "read"
    WRITE = "write"
    WRITE_LOCAL = "write_local"
    EXTERNAL = "external"
    DELEGATED = "delegated"
    UNKNOWN = "unknown"


#: The kernel's built-in classification table — **it holds only surface-independent
#: tools**. A product surface's tools live in the :data:`SIDE_EFFECTS_MANIFEST_NAME`
#: in its own tools directory and are injected at startup via
#: :func:`register_tool_kinds` into :data:`_REGISTERED`. Lookup order: the registry
#: first, then the kernel table (see :func:`tool_kind_of`).
#:
#: A new kernel tool must be registered with a row here, and a new surface tool in the
#: corresponding sidecar, or the structural check fails (an unregistered tool resolves
#: to ``UNKNOWN`` at runtime and still gets recorded, but that is the fuse, not the
#: normal path).
#:
#: Classification follows **what the tool actually does**, not what the name looks
#: like: ``subagent_plan`` only returns a launch plan (read), ``subagent_chat`` hands
#: work to a sub-agent and waits for the result (delegated), ``goal_*`` writes goal
#: files in the workspace (write_local), and ``clarify`` only assembles question text
#: (read).
#:
#: **"Surface-independent" must be judged by where the implementation lives, not by a
#: name prefix.** A tool name need not carry a product name, so sorting by prefix
#: leaves surface tools in the kernel table. To decide "is this a surface tool",
#: search for which agent tree the implementation lives under; do not look at the name.
TOOL_KINDS: dict[str, ToolKind] = {
    # read (50) — read-only
    "background_list": ToolKind.READ,
    "background_output": ToolKind.READ,
    "clarify": ToolKind.READ,
    "describe_image": ToolKind.READ,
    "fetch": ToolKind.READ,
    "fetch_channel": ToolKind.READ,
    "fetch_messages": ToolKind.READ,
    "find_files": ToolKind.READ,
    "goal_get": ToolKind.READ,
    "goal_list": ToolKind.READ,
    "haibao_ask": ToolKind.READ,
    "haibao_list_datasets": ToolKind.READ,
    "inspect_codebase": ToolKind.READ,
    "list_channels": ToolKind.READ,
    "list_dir": ToolKind.READ,
    "list_guilds": ToolKind.READ,
    "list_roles": ToolKind.READ,
    "memory_answer_context": ToolKind.READ,
    "memory_search": ToolKind.READ,
    "policy_query": ToolKind.READ,
    "read": ToolKind.READ,
    "read_document": ToolKind.READ,
    "read_pdf": ToolKind.READ,
    "review_search": ToolKind.READ,
    "saving_calc": ToolKind.READ,
    "saving_facts": ToolKind.READ,
    "saving_read": ToolKind.READ,
    "search_content": ToolKind.READ,
    "search_members": ToolKind.READ,
    "serper_call": ToolKind.READ,
    "serper_google_search": ToolKind.READ,
    "session_keyword_search": ToolKind.READ,
    "session_status": ToolKind.READ,
    "session_task_search": ToolKind.READ,
    "sessions_history": ToolKind.READ,
    "sessions_list": ToolKind.READ,
    "speech_to_text": ToolKind.READ,
    "subagent_plan": ToolKind.READ,
    "subagent_wait": ToolKind.READ,
    "subsidy_calc": ToolKind.READ,
    "tool_describe": ToolKind.READ,
    "tool_search": ToolKind.READ,
    "tool_search_code": ToolKind.READ,
    "voucher_clues": ToolKind.READ,
    "voucher_rules": ToolKind.READ,
    "wiki_links": ToolKind.READ,
    "wiki_list": ToolKind.READ,
    "wiki_read": ToolKind.READ,
    "wiki_search": ToolKind.READ,
    "x_search": ToolKind.READ,
    # write (13) — remote writes
    "ban_member": ToolKind.WRITE,
    "create_channel": ToolKind.WRITE,
    "delete_channel": ToolKind.WRITE,
    "edit_channel": ToolKind.WRITE,
    "grant_role": ToolKind.WRITE,
    "kick_member": ToolKind.WRITE,
    "memory_add": ToolKind.WRITE,
    "react": ToolKind.WRITE,
    "revoke_role": ToolKind.WRITE,
    "send_message": ToolKind.WRITE,
    "sessions_create": ToolKind.WRITE,
    "timeout_member": ToolKind.WRITE,
    "unban_member": ToolKind.WRITE,
    # write_local (28) — local writes
    "background_start": ToolKind.WRITE_LOCAL,
    "background_stop": ToolKind.WRITE_LOCAL,
    "bash": ToolKind.WRITE_LOCAL,
    "c_drive_cleanup": ToolKind.WRITE_LOCAL,
    "edit": ToolKind.WRITE_LOCAL,
    "generate_image": ToolKind.WRITE_LOCAL,
    "goal_delete": ToolKind.WRITE_LOCAL,
    "goal_progress": ToolKind.WRITE_LOCAL,
    "goal_set": ToolKind.WRITE_LOCAL,
    "method_manage": ToolKind.WRITE_LOCAL,
    "powershell": ToolKind.WRITE_LOCAL,
    "profile_update": ToolKind.WRITE_LOCAL,
    "python_run": ToolKind.WRITE_LOCAL,
    "saving_login": ToolKind.WRITE_LOCAL,
    "schedule_manage": ToolKind.WRITE_LOCAL,
    "secret_scrub": ToolKind.WRITE_LOCAL,
    "sessions_export": ToolKind.WRITE_LOCAL,
    "share_brief_guard": ToolKind.WRITE_LOCAL,
    "skill_manage": ToolKind.WRITE_LOCAL,
    "text_to_speech": ToolKind.WRITE_LOCAL,
    "todo": ToolKind.WRITE_LOCAL,
    "trigger_manage": ToolKind.WRITE_LOCAL,
    "wiki_delete": ToolKind.WRITE_LOCAL,
    "wiki_write": ToolKind.WRITE_LOCAL,
    "write": ToolKind.WRITE_LOCAL,
    "write_excel": ToolKind.WRITE_LOCAL,
    "write_word": ToolKind.WRITE_LOCAL,
    "write_word_from_markdown": ToolKind.WRITE_LOCAL,
    # external (9) — external operations
    "browser_call": ToolKind.EXTERNAL,
    "browser_click": ToolKind.EXTERNAL,
    "browser_navigate": ToolKind.EXTERNAL,
    "browser_snapshot": ToolKind.EXTERNAL,
    "browser_tabs": ToolKind.EXTERNAL,
    "browser_take_screenshot": ToolKind.EXTERNAL,
    "browser_type": ToolKind.EXTERNAL,
    "canvas_call": ToolKind.EXTERNAL,
    "computer_use": ToolKind.EXTERNAL,
    # delegated (5) — delegation
    "run_method": ToolKind.DELEGATED,
    "run_method_resume": ToolKind.DELEGATED,
    "sessions_handoff": ToolKind.DELEGATED,
    "subagent_chat": ToolKind.DELEGATED,
}

#: Classifications registered by a product surface, stored separately from
#: :data:`TOOL_KINDS`.
#:
#: Kept separate rather than doing ``TOOL_KINDS.update()``: the kernel table is a
#: constant in the source while the registry is state injected at startup, and once
#: they are mixed into one dict ``clear_tool_kinds`` cannot clear just the injected
#: part — tests mount and unmount repeatedly, and clearing wrongly once would wipe the
#: kernel table too.
_REGISTERED: dict[str, ToolKind] = {}


def register_tool_kinds(kinds: Mapping[str, ToolKind]) -> None:
    """Register a batch of "tool name -> kind"; the host calls this when it loads tool
    directories at startup.

    Re-registering the same name takes **the last one**, matching ``ToolRegistry``'s
    last-wins behaviour (the highest-priority layer loads last, so a per-user tool
    overrides a shared tool of the same name). Empty names are skipped.
    """
    for name, kind in kinds.items():
        cleaned = (name or "").strip().lower()
        if cleaned:
            _REGISTERED[cleaned] = kind


def clear_tool_kinds() -> None:
    """Clear all registered entries (only the registered ones; the kernel table is
    untouched); for tests and session reloads."""
    _REGISTERED.clear()


def tool_kind_of(name: str) -> ToolKind:
    """Look up: the registry first, then the kernel table, and ``UNKNOWN`` if neither
    has it.

    The registry takes precedence so that a product surface can override the kernel's
    judgement about a tool of the same name — the same override direction as
    ``ToolRegistry.get()``.
    """
    if name in _REGISTERED:
        return _REGISTERED[name]
    return TOOL_KINDS.get(name, ToolKind.UNKNOWN)


#: Name of the file in which a product surface declares the kinds of its own tools,
#: read from that layer's tools directory. It sits beside ``EXPOSED.txt`` and moves
#: with the tools in the same commit — keeping the manifest in the kernel (or in
#: deployment config) would make it a second place you have to remember to change. The loader only
#: globs ``*.py``, so putting a text file here is inert.
SIDE_EFFECTS_MANIFEST_NAME = "SIDE_EFFECTS.txt"


def parse_side_effects_text(raw: str) -> dict[str, ToolKind]:
    """Parse the sidecar text: one ``<tool name> <kind>`` per line, ``#`` starts a
    comment, blank lines are skipped.

    Separate from ``parse_manifest_text`` for the same reason: a caller that already
    holds the text (structural checks, on-disk audits) should not have to fake a
    filesystem just to ask "what does this pack declare".

    An unrecognised kind is **skipped with a warning** rather than raising: this
    function sits on the Session startup path, and one misspelled kind must not stop
    the whole container from starting. The skipped entry resolves to ``UNKNOWN``, which
    means it still gets recorded — the failure direction is the conservative one.
    """
    kinds: dict[str, ToolKind] = {}
    valid = {kind.value for kind in ToolKind} - {ToolKind.UNKNOWN.value}
    for line in raw.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) != 2:
            logger.warning(f"Malformed {SIDE_EFFECTS_MANIFEST_NAME} line (want '<tool> <kind>'): {stripped!r}")
            continue
        name, raw_kind = parts[0].strip().lower(), parts[1].strip().lower()
        if raw_kind not in valid:
            logger.warning(
                f"Unknown tool kind {raw_kind!r} for {name!r} in {SIDE_EFFECTS_MANIFEST_NAME} "
                f"(valid: {', '.join(sorted(valid))}); skipped, it will classify as UNKNOWN"
            )
            continue
        kinds[name] = ToolKind(raw_kind)
    return kinds


async def read_side_effects_manifest(tools_dir: Path) -> dict[str, ToolKind] | None:
    """The classifications declared by *tools_dir*, or ``None`` if it declares none.

    ``None`` and ``{}`` are two different answers, consistent with ``read_manifest``:
    no file means "this layer has no opinion", while an empty file means "this layer
    declares zero entries". The logs must be able to tell them apart: a missing manifest
    fails by **silently doing nothing**, not by crashing.

    Unreadable -> ``None`` plus a warning: missing classifications only make the
    receipt more verbose (everything resolves to ``UNKNOWN`` and is recorded anyway),
    whereas tearing down a Session over one permission error costs far more.
    """
    path = anyio.Path(str(tools_dir / SIDE_EFFECTS_MANIFEST_NAME))
    try:
        if not await path.is_file():
            return None
        raw = await path.read_text(encoding="utf-8")
    except Exception as exc:
        logger.warning(f"Cannot read side-effect manifest {str(path)!r}: {exc!r}")
        return None
    kinds = parse_side_effects_text(raw)
    logger.debug(f"Side-effect manifest {str(path)!r} declares {len(kinds)} tool(s)")
    return kinds


async def register_from_tools_dir(tools_dir: Path) -> int:
    """Read *tools_dir*'s sidecar and register it; returns the number of entries
    registered (0 when there is no sidecar).

    The host calls this as part of loading a tools directory. Same load point as
    ``read_manifest``, so it adds no new I/O moment.
    """
    kinds = await read_side_effects_manifest(tools_dir)
    if not kinds:
        return 0
    register_tool_kinds(kinds)
    return len(kinds)


#: Tools where an argument decides read vs. write -> the read-only values (the default
#: action also counts as a read).
#:
#: ``todo`` with empty ``todos`` is a read; the default action of the four manage tools
#: is ``list``; only ``saving_login``'s ``confirm`` / ``blocked`` / ``forget`` write a
#: local authorization record.
_ACTION_TOOLS: frozenset[str] = frozenset(
    {"schedule_manage", "trigger_manage", "method_manage", "skill_manage", "saving_login"}
)
_READ_ACTIONS: frozenset[str] = frozenset(
    {"", "list", "view", "get", "show", "status", "read", "search", "query", "check", "history", "report"}
)

#: Forward-looking tools: not in the source yet, but once they appear they must be
#: recorded as ``write_local`` with a count of changed files. ``apply_patch``-shaped
#: tools share the same ``patch`` / ``diff`` arguments and ``+++ b/<path>`` text, and
#: recognising them separately is what makes it possible to report "which files were
#: changed".
_PATCH_TOOLS: frozenset[str] = frozenset({"apply_patch", "apply_patch_edit"})
_PATCH_ARG_KEYS: tuple[str, ...] = ("patch", "diff", "changes", "input")
_PATCH_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\+\+\+ b/(.+)$"),
    re.compile(r"^--- a/(.+)$"),
    re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$"),
    re.compile(r"^diff --git a/(.+?) b/"),
)

#: Generic API callers: read vs. write is decided by the HTTP method.
_READ_METHODS: frozenset[str] = frozenset({"", "GET", "HEAD"})

#: Raw HTTP passthrough tools — read vs. write is decided by the ``method`` argument,
#: not by the tool name, so the kind registered in the table only says "what it counts
#: as when the method is not GET". The argument summary is special too: it shows
#: ``method`` + ``path`` instead of going through :data:`_SUMMARY_KEYS`.
#:
#: Matched by suffix rather than hard-coded tool names: these tools all have the shape
#: "the REST entry point of some SaaS", each product surface has one
#: ``<product>_api``, and the kernel recognises the shape, not the brand.
_HTTP_PASSTHROUGH_SUFFIX = "_api"


def _is_http_passthrough(tool: str) -> bool:
    """Whether this tool is a raw HTTP passthrough (read vs. write comes from
    ``method``, not from the name)."""
    return tool.endswith(_HTTP_PASSTHROUGH_SUFFIX)


#: Verbs in the name are used in only two places: tools where an argument decides read
#: vs. write (the action above), and the fallback hint for an unregistered tool. **They
#: are no longer used as a classification criterion** — that heuristic missed
#: sub-agents / the browser / downloads and exports, and could not tell write from
#: write_local either.
_READ_VERBS: frozenset[str] = frozenset(
    {
        "read",
        "list",
        "get",
        "search",
        "find",
        "query",
        "status",
        "health",
        "describe",
        "recall",
        "check",
        "view",
        "preview",
        "inspect",
        "similarity",
        "compare",
        "download",
    }
)
_WRITE_VERBS: frozenset[str] = frozenset(
    {
        "create",
        "add",
        "append",
        "update",
        "write",
        "edit",
        "set",
        "clear",
        "delete",
        "remove",
        "send",
        "upload",
        "publish",
        "notify",
        "format",
        "fill",
        "tick",
        "untick",
        "transition",
        "accept",
        "reject",
        "submit",
        "confirm",
        "remind",
        "dismiss",
        "reconcile",
        "ensure",
        "sync",
        "manage",
        "assign",
        "feedback",
        "refresh",
        "share",
        "revoke",
        "move",
        "copy",
        "rename",
        "import",
        "post",
        "reply",
        "forward",
        "pin",
        "record",
        "save",
        "generate",
        "export",
        "push",
        "announce",
        "run",
        "replay",
        "prepare",
        "start",
        "stop",
        "cancel",
        "archive",
        "rollback",
        "cleanup",
        "launch",
        "invoke",
        "execute",
        "apply",
        "insert",
        "patch",
        "claim",
        "provision",
        "onboard",
        "login",
        "upsert",
    }
)


def _tokens(name: str) -> list[str]:
    return [token for token in name.lower().split("_") if token]


def classify_tool(tool: str, args: Mapping[str, Any] | None = None) -> ToolKind:
    """Which category this particular call falls into (see :class:`ToolKind`).

    Arguments take part in the decision for only a few tools: ``todo``, action-style
    tools, and the HTTP method of an ``*_api`` passthrough. An unregistered tool returns ``UNKNOWN``, which the
    ledger records and names anyway — this is the fuse for "a new tool whose
    classification row has not been added yet".
    """
    name = (tool or "").strip().lower()
    if not name:
        return ToolKind.UNKNOWN
    if name in _PATCH_TOOLS:
        return ToolKind.WRITE_LOCAL
    kind = tool_kind_of(name)
    if kind is ToolKind.READ or kind is ToolKind.UNKNOWN:
        return kind
    values = args or {}
    if name == "todo":
        # ``todos=[]`` means "clear the list", not a read; only an absent argument or
        # None is a read.
        return kind if values.get("todos") is not None else ToolKind.READ
    if name in _ACTION_TOOLS:
        action = str(values.get("action") or "").strip().lower()
        return ToolKind.READ if action in _READ_ACTIONS else kind
    if _is_http_passthrough(name):
        method = str(values.get("method") or "").strip().upper()
        return ToolKind.READ if method in _READ_METHODS else kind
    return kind


def is_write_tool(tool: str, args: Mapping[str, Any] | None = None) -> bool:
    """Whether this call leaves something undoable or non-undoable in the world.

    ``UNKNOWN`` also counts as "needs recording": absence from the classification table
    does not mean absence of side effects, and silently treating it as a read is
    precisely the hole being guarded against.
    """
    return classify_tool(tool, args) is not ToolKind.READ


def _heuristic_hint(tool: str) -> str:
    """Fallback hint for an unregistered tool; it is only a hint and does not change the
    fact that the call is recorded anyway."""
    tokens = set(_tokens(tool))
    if tokens & _READ_VERBS:
        return _t("receipt.hint.read")
    if tokens & _WRITE_VERBS:
        return _t("receipt.hint.write")
    return _t("receipt.hint.unknown")


# -- Argument summaries and object extraction ----------------------------------
#
# The receipt is only for the user to read, but users forward and screenshot receipts
# to colleagues, and the same values are persisted in history. 刻意为之: no argument or
# result text is shown as written. A receipt carries only structured facts: tool and
# argument names, a file's last path segment, a link's scheme and host, an identifier's
# key and length, an exception type. A shell command gets no special case: like any
# argument outside the summary keys it is not shown, since a program name can be a
# pasted secret. Pattern-based redaction has to anticipate every spelling of a secret;
# a whitelist has nothing to miss.

#: Argument keys the summary shows first (order is priority).
_SUMMARY_KEYS: tuple[str, ...] = (
    "title",
    "name",
    "file_name",
    "file_path",
    "path",
    "save_path",
    "output_path",
    "output_dir",
    "document_id",
    "table_id",
    "sheet_id",
    "range",
    "chat_id",
    "thread_id",
    "message_id",
    "channel_id",
    "guild_id",
    "user_id",
    "role_id",
    "platform",
    "subject",
    "region",
    "target_session_id",
    "session_id",
    "channel_socket",
    "socket",
    "workspace",
    "action",
    "method",
    "tool",
    "url",
    "target",
    "page",
    "once_at",
    "cron",
    "schedule_name",
    "trigger_name",
    "skill_name",
    "method_name",
    "identity",
)

#: Large fields: report the length only, never the content.
_LARGE_KEYS: tuple[str, ...] = (
    "content",
    "text",
    "code",
    "markdown",
    "prompt",
    "query",
    "message",
    "task",
    "patch",
    "diff",
    "changes",
    "rows_json",
    "values_json",
    "card_json",
    "body_json",
    "json",
    "blocks_json",
    "params_json",
    "args_json",
    "items_json",
    "case_json",
    "analysis_json",
    "draft_json",
    "order_json",
    "rules_json",
    "records_json",
    "fill_candidates_json",
    "observed_json",
)

_LINK_SCHEMES: frozenset[str] = frozenset({"http", "https", "ws", "wss", "ftp", "sftp", "ssh", "git", "file"})
_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

#: Arguments holding the path a file lands at (a write_local receipt must include it).
_PATH_KEYS: tuple[str, ...] = ("save_path", "output_path", "file_path", "path", "output_dir", "dest")

#: Link arguments for outbound operations.
_URL_ARG_KEYS: tuple[str, ...] = ("url", "page_url", "target_url", "href", "link")

_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")
#: Object-identifier keys in a result (only the ones that are stable across write-tool results).
_IDENTIFIER_KEYS: frozenset[str] = frozenset(
    {
        "document_id",
        "sheet_id",
        "table_id",
        "message_id",
        "chat_id",
        "comment_id",
        "card_id",
        "record_id",
        "channel_id",
        "guild_id",
        "user_id",
        "role_id",
        "task_id",
    }
)

#: Object nouns: (tool-name lemmas, i18n noun key, default undo category). Order is priority.
_NOUN_RULES: tuple[tuple[frozenset[str], str, str], ...] = (
    (frozenset({"message", "msg"}), "message", "message"),
    (frozenset({"card"}), "card", "message"),
    (frozenset({"docx", "doc", "docs"}), "document", "drive"),
    (frozenset({"wiki"}), "wiki", "drive"),
    (frozenset({"bitable"}), "bitable", "drive"),
    (frozenset({"sheet", "spreadsheet"}), "sheet", "drive"),
    (frozenset({"table"}), "sheet", "drive"),
    (frozenset({"chart"}), "chart", "drive"),
    (frozenset({"folder"}), "folder", "drive"),
    (frozenset({"image", "img"}), "image", "drive"),
    (frozenset({"file"}), "file", "drive"),
    (frozenset({"schedule"}), "schedule", "schedule"),
    (frozenset({"trigger"}), "trigger", "schedule"),
    (frozenset({"announcement"}), "announcement", "other"),
    (frozenset({"comment"}), "comment", "other"),
    (frozenset({"chat"}), "chat", "other"),
    (frozenset({"todo"}), "todo", "other"),
    (frozenset({"goal"}), "goal", "other"),
    (frozenset({"memory"}), "memory", "other"),
    (frozenset({"task", "assignment"}), "task", "other"),
    (frozenset({"skill"}), "skill", "local"),
    (frozenset({"method"}), "method", "local"),
    (frozenset({"profile"}), "profile", "local"),
    (frozenset({"session", "sessions"}), "session", "other"),
    (frozenset({"background"}), "background", "local"),
)

#: Verb -> i18n action key. Order is priority.
_ACTION_LABELS: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"create"}), "create"),
    (frozenset({"append", "add", "insert"}), "write"),
    (frozenset({"write", "save", "record", "upsert"}), "write"),
    (frozenset({"update", "edit", "patch", "set", "format", "fill", "tick", "untick"}), "update"),
    (frozenset({"send", "post", "reply", "forward", "push", "notify", "announce", "digest", "nudge"}), "send"),
    (frozenset({"upload", "import"}), "upload"),
    (frozenset({"delete", "remove", "clear", "cleanup", "scrub"}), "delete"),
    (frozenset({"export"}), "export"),
    (frozenset({"generate"}), "generate"),
    (frozenset({"download"}), "download"),
    (frozenset({"run", "execute", "replay", "invoke", "launch"}), "run"),
    (frozenset({"publish"}), "publish"),
    (frozenset({"move", "copy", "rename"}), "modify"),
    (frozenset({"share"}), "share"),
    (frozenset({"revoke"}), "revoke"),
    (frozenset({"pin"}), "pin"),
    (frozenset({"start"}), "start"),
    (frozenset({"stop", "cancel"}), "stop"),
    (frozenset({"archive"}), "archive"),
    (frozenset({"assign"}), "assign"),
    (frozenset({"remind"}), "remind"),
    (frozenset({"transition", "accept", "reject", "submit", "confirm"}), "change"),
    (
        frozenset({"manage", "sync", "reconcile", "ensure", "refresh", "feedback", "claim", "provision", "onboard"}),
        "modify",
    ),
    (frozenset({"prepare"}), "prepare"),
    (frozenset({"rollback"}), "rollback"),
    (frozenset({"login", "auth"}), "authorize"),
)


def _t(key: str, **kwargs: Any) -> str:
    return t(key, language_from_env(), **kwargs)


def _link_label(url: str) -> str:
    """A link as the receipt shows it: scheme and host (with port); ``""`` when unreadable."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ""
    # 刻意为之: the scheme is shown only from a fixed list; an unknown one is argument text.
    if parts.scheme.lower() not in _LINK_SCHEMES or not host:
        return ""
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme.lower()}://{host}" + (f":{port}" if port is not None else "")


def _file_label(path: str) -> str:
    """A path as the receipt shows it: the last segment, cut at ``?`` or ``#``; ``""`` when empty."""
    return re.split(r"[?#]", re.split(r"[\\/]", path.strip())[-1], maxsplit=1)[0].strip()


def _path_label(path: str) -> str:
    """A path argument, which may be written as a link (``scheme://``)."""
    return _link_label(path) if "://" in path else _file_label(path)


def _path_shown(path: str) -> str:
    return _path_label(path) or _t("receipt.link" if "://" in path else "receipt.unnamed")


def _id_label(key: str, value: str) -> str:
    return f"{key}={_t('receipt.chars', count=len(value))}"


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _args_summary(tool: str, args: Mapping[str, Any]) -> str:
    """Which arguments were given, never what they said; see the section comment."""
    if _is_http_passthrough(tool):
        method = str(args.get("method") or "").strip().upper()
        return method if method in _HTTP_METHODS else _t("receipt.no_args")
    parts: list[str] = []
    for key in _SUMMARY_KEYS:
        if len(parts) >= 3:
            break
        value = args.get(key)
        if value in (None, "", [], {}):
            continue
        if key in _PATH_KEYS and isinstance(value, str):
            parts.append(f"{key}={_truncate(_path_shown(value), MAX_ARG_VALUE_CHARS)}")
        else:
            parts.append(key)
    for key in _LARGE_KEYS:
        if len(parts) >= 4:
            break
        value = args.get(key)
        if value in (None, "", [], {}):
            continue
        parts.append(f"{key}={_t('receipt.chars', count=len(str(value)))}")
    return ", ".join(parts[:4]) or _t("receipt.no_args")


def _walk_json(node: Any, *, on_url: Any, on_identifier: Any, depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            lowered = str(key).lower()
            if isinstance(value, str):
                if "url" in lowered or lowered.endswith("link"):
                    if value.startswith(("http://", "https://")):
                        on_url(value)
                elif lowered in _IDENTIFIER_KEYS and value.strip() and len(value) <= 200:
                    on_identifier(lowered, value)
            else:
                _walk_json(value, on_url=on_url, on_identifier=on_identifier, depth=depth + 1)
    elif isinstance(node, list):
        for item in node[:20]:
            _walk_json(item, on_url=on_url, on_identifier=on_identifier, depth=depth + 1)


def _parse_json(text: str) -> Any:
    stripped = text.lstrip()
    if len(stripped) > _MAX_JSON_PARSE_CHARS or not stripped.startswith(("{", "[")):
        return None
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None


def _urls(text: str) -> list[str]:
    found: list[str] = []
    data = _parse_json(text)
    if data is not None:

        def _collect(url: str) -> None:
            cleaned = url.rstrip(".,;)]")
            if cleaned not in found:
                found.append(cleaned)

        _walk_json(data, on_url=_collect, on_identifier=lambda _k, _v: None)
    if not found:
        for match in _URL_RE.finditer(text):
            cleaned = match.group(0).rstrip(".,;)]")
            if cleaned not in found:
                found.append(cleaned)
            if len(found) >= 2:
                break
    return found[:2]


def _identifiers(text: str) -> list[tuple[str, str]]:
    data = _parse_json(text)
    if data is None:
        return []
    found: list[tuple[str, str]] = []

    def _collect(key: str, value: str) -> None:
        if all(existing[0] != key for existing in found):
            found.append((key, value))

    _walk_json(data, on_url=lambda _u: None, on_identifier=_collect)
    return found[:2]


def _first_scalar(args: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = args.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _result_path(text: str) -> str:
    """Find the landing path in a tool result.

    Result shapes differ per tool, so this recognises only the common keys and
    searches to a limited depth.
    """
    data = _parse_json(text)
    if data is None:
        return ""

    def _find(node: Any, depth: int = 0) -> str:
        if depth > 4:
            return ""
        if isinstance(node, dict):
            for key in _PATH_KEYS:
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            for value in node.values():
                if isinstance(value, (dict, list)):
                    found = _find(value, depth + 1)
                    if found:
                        return found
        elif isinstance(node, list):
            for item in node[:5]:
                found = _find(item, depth + 1)
                if found:
                    return found
        return ""

    return _find(data)


def _patch_paths(args: Mapping[str, Any]) -> list[str]:
    """Extract the changed files from ``apply_patch``-shaped arguments.

    Handles both spellings: a git diff and a patch hunk.
    """
    explicit = _first_scalar(args, ("file_path", "path"))
    if explicit:
        return [explicit]
    paths: list[str] = []
    for key in _PATCH_ARG_KEYS:
        raw = args.get(key)
        if not isinstance(raw, str):
            continue
        for line in raw.splitlines():
            stripped = line.strip()
            for pattern in _PATCH_LINE_PATTERNS:
                match = pattern.match(stripped)
                if match:
                    path = match.group(1).strip()
                    if path and path not in paths:
                        paths.append(path)
    return paths


def _looks_like_failure(text: str) -> bool:
    """Whether the result is a failure/refusal -- a failed call does not count as "the change took effect"."""
    head = text.lstrip()
    if head.startswith(("Error:", "[Error]", "Error executing tool")):
        return True
    data = _parse_json(head)
    if isinstance(data, dict):
        if data.get("ok") is False:
            return True
        if data.get("refused_reason"):
            return True
        if data.get("error") and not (data.get("url") or data.get("message_id")):
            return True
    return False


@dataclass
class _Entry:
    tool: str
    text: str
    key: str
    kind: ToolKind
    category: str
    count: int = 1
    #: Where the effect landed (URL / path / object name), best effort. The retry draft needs a
    #: destination so a retry can reconcile before repeating an external action.
    destination: str = ""
    #: A stable id from the result (message_id / document_id / ...), best effort.
    receipt_id: str = ""
    #: ``confirmed`` when the tool reported success **and** gave us something to
    #: check against; ``uncertain`` for external/delegated/unknown effects and for
    #: a tool that raised part-way (it may have applied before failing).
    certainty: str = "confirmed"
    #: Stable id assigned when the entry is created; persisted as ``id`` so the
    #: reminder window (``effect_reminder``) can close exactly the effects it listed.
    effect_id: str = field(default_factory=lambda: secrets.token_hex(8))


_GENERIC_NOUN = "object"


def _noun_for(tool: str) -> tuple[str, str]:
    """``(noun key, undo category)``; the key is rendered with :func:`_action_noun`."""
    tokens = set(_tokens(tool))
    for names, noun, category in _NOUN_RULES:
        if tokens & names:
            return noun, category
    return _GENERIC_NOUN, "other"


def _action_label(tool: str) -> str:
    tokens = set(_tokens(tool))
    for verbs, label in _ACTION_LABELS:
        if tokens & verbs:
            return label
    return "run"


def _action_noun(action: str, noun: str) -> str:
    return _t("receipt.action_object", action=_t(f"receipt.action.{action}"), noun=_t(f"receipt.noun.{noun}"))


def _local_category(tool: str) -> str:
    if set(_tokens(tool)) & {"schedule", "trigger"}:
        return "schedule"
    return "local"


@dataclass
class _Facts:
    """Everything a receipt line may show about one call, extracted once.

    刻意为之: every receipt line, ``destination`` and ``receipt_id`` read only these
    fields, never ``args`` or the result. Each field is already a whitelisted label, so
    no branch can forget a filter. ``paths`` are for display and may be placeholders;
    ``checkable`` holds only real labels, so a placeholder never makes an effect
    "confirmed".
    """

    paths: list[str]
    checkable: list[str]
    link: str
    link_given: bool
    ids: list[str]
    target: str

    @property
    def link_shown(self) -> str:
        return self.link or (_t("receipt.link") if self.link_given else "")


def _facts(tool: str, args: Mapping[str, Any], result: str) -> _Facts:
    if tool in _PATCH_TOOLS:
        raw_paths = _patch_paths(args)
    elif _is_http_passthrough(tool):
        # 刻意为之: an HTTP passthrough's ``path`` is a request path, not a file.
        raw_paths = []
    else:
        path = _first_scalar(args, _PATH_KEYS) or _result_path(result)
        raw_paths = [path] if path else []
    url = _first_scalar(args, _URL_ARG_KEYS)
    if not url:
        urls = _urls(result)
        url = urls[0] if urls else ""
    if not url:
        nested = args.get("args_json")
        nested_urls = _urls(nested) if isinstance(nested, str) else []
        url = nested_urls[0] if nested_urls else ""
    # 刻意为之: a dispatcher's target is shown only when it names a registered tool.
    target = _first_scalar(args, ("tool",))
    return _Facts(
        paths=[_truncate(_path_shown(path), MAX_ARG_VALUE_CHARS) for path in raw_paths],
        checkable=[_truncate(label, MAX_ARG_VALUE_CHARS) for path in raw_paths if (label := _path_label(path))],
        link=_link_label(url) if url else "",
        link_given=bool(url),
        ids=[_id_label(key, value) for key, value in _identifiers(result)],
        target=target if target and tool_kind_of(target) is not ToolKind.UNKNOWN else "",
    )


def _external_target(facts: _Facts, *, shown: bool) -> str:
    link = facts.link_shown if shown else facts.link
    return " ".join(part for part in (facts.target, link) if part)


def _describe(tool: str, args: Mapping[str, Any], facts: _Facts, kind: ToolKind) -> tuple[str, str]:
    """One receipt line: (human-readable text, undo category)."""
    noun, noun_category = _noun_for(tool)
    action = _action_label(tool)
    summary = _args_summary(tool, args)
    label = _action_noun(action, noun)

    if kind is ToolKind.UNKNOWN:
        text = _t("receipt.unregistered", tool=tool, hint=_heuristic_hint(tool), summary=summary)
        return _truncate(text, MAX_ITEM_CHARS), "unknown"

    if kind is ToolKind.DELEGATED:
        delegated = _t("receipt.delegated_subagent" if tool.startswith("subagent_") else "receipt.delegated_task")
        text = _t("receipt.delegated", label=delegated, tool=tool, summary=summary)
        return _truncate(text, MAX_ITEM_CHARS), "delegated"

    if kind is ToolKind.EXTERNAL:
        target = _external_target(facts, shown=True)
        tail = f" {target}" if target else f" ({summary})"
        text = _t("receipt.external", tool=tool, tail=tail)
        return _truncate(text, MAX_ITEM_CHARS), "external"

    if tool in _PATCH_TOOLS:
        if facts.paths:
            listed = ", ".join(facts.paths[:MAX_PATCH_FILES])
            count = len(facts.paths)
            extra = "" if count <= MAX_PATCH_FILES else _t("receipt.patch_more", count=count)
            text = _t("receipt.patch", tool=tool, count=count, listed=listed, extra=extra)
        else:
            text = _t("receipt.patch_unknown", tool=tool, summary=summary)
        return _truncate(text, MAX_ITEM_CHARS), "local"

    if kind is ToolKind.WRITE_LOCAL:
        shown = facts.paths[0] if facts.paths else facts.link_shown
        text = f"{label} {shown}" if shown else f"{label} ({tool}; {summary})"
        return _truncate(text, MAX_ITEM_CHARS), _local_category(tool)

    # WRITE: a remote object.
    if facts.link_shown:
        text = f"{label} {facts.link_shown}"
    elif facts.ids:
        text = f"{label} {', '.join(facts.ids[:2])}"
    elif facts.paths:
        text = f"{label} {facts.paths[0]}"
    elif noun == _GENERIC_NOUN:
        text = f"{tool} ({summary})"
    else:
        text = f"{label} ({tool}; {summary})"
    category = noun_category if noun_category in ("message", "drive") else "other"
    return _truncate(text, MAX_ITEM_CHARS), category


def _destination_and_receipt(kind: ToolKind, facts: _Facts) -> tuple[str, str]:
    """``(destination, receipt_id)`` from checkable labels only, never a placeholder."""
    receipt_id = facts.ids[0] if facts.ids else ""
    if kind is ToolKind.EXTERNAL:
        return _truncate(_external_target(facts, shown=False), MAX_ARG_VALUE_CHARS), receipt_id
    if kind is ToolKind.WRITE_LOCAL:
        return (facts.checkable[0] if facts.checkable else facts.link), receipt_id
    if kind is ToolKind.WRITE:
        return facts.link or receipt_id or (facts.checkable[0] if facts.checkable else ""), receipt_id
    return "", receipt_id


def _certainty(kind: ToolKind, destination: str, receipt_id: str) -> str:
    """Whether the user can check this effect before retrying.

    External / delegated / unclassified effects are never "confirmed": we cannot
    enumerate what changed or prove it stayed changed. A write with neither a
    destination nor an id is also uncertain -- "success" with nothing to point at
    is exactly the case a blind retry duplicates.
    """
    if kind in (ToolKind.EXTERNAL, ToolKind.DELEGATED, ToolKind.UNKNOWN):
        return "uncertain"
    return "confirmed" if (destination or receipt_id) else "uncertain"


class SideEffectLedger:
    """A turn's side-effect ledger. Only non-read tools enter it; see :data:`TOOL_KINDS`."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self._effects = 0

    def record(self, tool: str, args: Mapping[str, Any] | None, result: object) -> bool:
        """Record one successfully executed tool call.

        Read tools return ``False``; everything else is recorded, including
        tools that are not in the classification table.
        """
        # 刻意为之: one spelling for every lookup below, the same one classify_tool uses,
        # so the ``*_api`` and patch special cases cannot miss a differently cased name.
        tool = (tool or "").strip().lower()
        kind = classify_tool(tool, args)
        if kind is ToolKind.READ:
            return False
        text = result if isinstance(result, str) else str(result)
        text = text if text.strip() else "(no output)"
        if _looks_like_failure(text):
            return False
        facts = _facts(tool, args or {}, text)
        line, category = _describe(tool, args or {}, facts, kind)
        destination, receipt_id = _destination_and_receipt(kind, facts)
        certainty = _certainty(kind, destination, receipt_id)
        key = f"{kind}|{category}|{line}"
        self._effects += 1
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _Entry(
                tool=tool,
                text=line,
                key=key,
                kind=kind,
                category=category,
                destination=destination,
                receipt_id=receipt_id,
                certainty=certainty,
            )
        else:
            entry.count += 1
        return True

    def record_failure(self, tool: str, args: Mapping[str, Any] | None, error: object) -> bool:
        """Record a tool that raised part-way through.

        **Not** "nothing happened": the tool may have applied part of its effect
        before failing, and saying "did not run" would be a false assurance. This
        is always ``uncertain`` and is what the user needs to reconcile before
        retrying the turn.
        """
        # 刻意为之: one spelling for every lookup below, the same one classify_tool uses,
        # so the ``*_api`` and patch special cases cannot miss a differently cased name.
        tool = (tool or "").strip().lower()
        kind = classify_tool(tool, args)
        if kind is ToolKind.READ:
            return False
        summary = _args_summary(tool, args or {})
        noun, noun_category = _noun_for(tool)
        action = _action_label(tool)
        # 刻意为之: only the exception type. Error text often echoes the request or a JSON
        # body, and no pattern list reliably strips every secret from it.
        reason = type(error).__name__ if isinstance(error, BaseException) else _t("receipt.redacted")
        detail = f"{tool}; {summary}; {reason}"
        text = _truncate(_t("receipt.failed", action_noun=_action_noun(action, noun), detail=detail), MAX_ITEM_CHARS)
        if kind is ToolKind.EXTERNAL:
            category = "external"
        elif kind is ToolKind.DELEGATED:
            category = "delegated"
        elif kind is ToolKind.UNKNOWN:
            category = "unknown"
        elif kind is ToolKind.WRITE_LOCAL:
            category = _local_category(tool)
        else:
            category = noun_category
        key = f"{kind}|{category}|{text}"
        self._effects += 1
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _Entry(
                tool=tool,
                text=text,
                key=key,
                kind=kind,
                category=category,
                certainty="uncertain",
            )
        else:
            entry.count += 1
        return True

    def effects_payload(self) -> list[dict[str, Any]]:
        """The ledger as JSON-serializable records for persistence.

        Values are the same whitelisted labels the human receipt uses; the
        structured form adds ``certainty`` / ``destination`` / ``receipt_id`` so a
        retry can show what was attempted and reconcile before repeating it.
        """
        return [
            {
                "id": entry.effect_id,
                "tool": entry.tool,
                "kind": entry.kind.value,
                "category": entry.category,
                "text": entry.text,
                "certainty": entry.certainty,
                "destination": entry.destination,
                "receipt_id": entry.receipt_id,
                "count": entry.count,
            }
            for entry in self._entries.values()
        ]

    @property
    def effects(self) -> int:
        return self._effects

    @property
    def tools(self) -> list[str]:
        return sorted({entry.tool for entry in self._entries.values()})

    def receipt(self) -> str:
        """A compact receipt; the empty string when no non-read tool ran.

        A normal successful turn therefore appends nothing.
        """
        if not self._entries:
            return ""
        entries = list(self._entries.values())
        lines = [heading()]
        shown = entries[:MAX_RECEIPT_ITEMS]
        for index, entry in enumerate(shown, 1):
            repeat = _t("receipt.repeat", count=entry.count) if entry.count > 1 else ""
            lines.append(f"{index}) {entry.text}{repeat}")
        remaining = len(entries) - len(shown)
        if remaining > 0:
            lines.append(_t("receipt.more", remaining=remaining, effects=self._effects, shown=MAX_RECEIPT_ITEMS))
        lines.append(_t("receipt.undo", hints=_undo_hint({entry.category for entry in entries})))
        return "\n".join(lines)


#: Undo guidance per object class (``receipt.undo.<category>``); only what the user can do themselves.
_UNDO_ORDER = ("drive", "message", "local", "schedule", "delegated", "external", "other", "unknown")


def _undo_hint(categories: set[str]) -> str:
    parts = [_t(f"receipt.undo.{category}") for category in _UNDO_ORDER if category in categories]
    if not parts:
        parts = [_t("receipt.undo.other")]
    return _t("receipt.undo_separator").join(parts) + _t("receipt.undo_tail")


_LEDGER: ContextVar[SideEffectLedger | None] = ContextVar("psi_side_effect_ledger", default=None)


def begin_turn() -> Token[SideEffectLedger | None]:
    """Bind a fresh ledger at the start of a turn; hand the returned token to :func:`end_turn` to reset."""
    return _LEDGER.set(SideEffectLedger())


def end_turn(token: Token[SideEffectLedger | None] | None) -> None:
    """Reset at the end of a turn.

    A failed reset logs at DEBUG only; it must never drag down a turn that is
    already finishing.
    """
    if token is None:
        return
    try:
        _LEDGER.reset(token)
    except (ValueError, RuntimeError) as exc:  # reset across Contexts (should not happen in theory)
        logger.debug(f"side-effect ledger reset skipped: {exc!r}")


@contextmanager
def side_effect_scope() -> Iterator[SideEffectLedger]:
    """Convenience scope for tests and future non-``run`` callers; equivalent to begin/end within a turn."""
    ledger = SideEffectLedger()
    token = _LEDGER.set(ledger)
    try:
        yield ledger
    finally:
        _LEDGER.reset(token)


def record_tool_result(tool: str, args: Mapping[str, Any] | None, result: object) -> None:
    """Record a tool call after it returns successfully.

    A no-op when there is no turn ledger, when the tool is a read, or when the
    recording itself raises.

    The only call site is ``SessionAgent``'s tool-execution point. Swallowing
    ``Exception`` here is deliberate: observability must not turn a successful
    tool call into a failed turn.
    """
    ledger = _LEDGER.get()
    if ledger is None:
        return
    try:
        ledger.record(tool, args, result)
    except Exception as exc:
        logger.debug(f"side-effect ledger skipped {tool!r}: {exc!r}")


def record_tool_failure(tool: str, args: Mapping[str, Any] | None, error: object) -> None:
    """Record a tool that raised, as an **uncertain** effect.

    Same no-op/no-raise contract as :func:`record_tool_result`: a recording
    failure must never replace the tool's own failure, and outside a turn there is
    no ledger to write to.
    """
    ledger = _LEDGER.get()
    if ledger is None:
        return
    try:
        ledger.record_failure(tool, args, error)
    except Exception as exc:
        logger.debug(f"side-effect ledger skipped failure of {tool!r}: {exc!r}")


def current_effect_payload() -> list[dict[str, Any]]:
    """The current turn's structured effects; empty when there is no ledger."""
    ledger = _LEDGER.get()
    if ledger is None:
        return []
    return ledger.effects_payload()


def payload_has_uncertain_effect(payload: list[dict[str, Any]]) -> bool:
    """Whether *payload* records an effect whose outcome is not known."""
    return any(isinstance(item, dict) and item.get("certainty") == "uncertain" for item in payload)


def current_receipt() -> str:
    """The current turn's receipt; the empty string when there is no ledger or no non-read call."""
    ledger = _LEDGER.get()
    if ledger is None:
        return ""
    text = ledger.receipt()
    if text:
        logger.warning(
            f"turn ended abnormally after side effects ({ledger.effects} call(s), tools={ledger.tools!r}); "
            "nothing was rolled back and the receipt is attached to the failure text"
        )
    return text


def attach_to_agent_error(exc: AgentError) -> None:
    """Append the receipt after ``AgentError.message``, which is serialized into the failure wording."""
    receipt = current_receipt()
    if not receipt:
        return
    exc.message = append(exc.message, receipt)
    exc.args = (exc.message,)


def attach_to_exception(exc: BaseException) -> None:
    """Attach the receipt to an ordinary exception, for ``ChannelAdapter`` to read when it writes the failure wording.

    ``CancelledError`` / ``GeneratorExit`` are not ``Exception``: either there is
    no deliverable exit left (the client is already gone) or this logic should not
    be touching them at all, so both are skipped.
    """
    if not isinstance(exc, Exception):
        return
    receipt = current_receipt()
    if not receipt:
        return
    try:
        setattr(exc, RECEIPT_ATTR, receipt)
    except Exception as set_error:  # a rare few exceptions forbid setting attributes
        logger.debug(f"side-effect receipt not attached to {type(exc).__name__}: {set_error!r}")


def receipt_of(exc: BaseException) -> str:
    """Read the receipt attached by :func:`attach_to_exception`; the empty string when absent."""
    value = getattr(exc, RECEIPT_ATTR, "")
    return value if isinstance(value, str) else ""


__all__ = [
    "MAX_RECEIPT_ITEMS",
    "RECEIPT_ATTR",
    "SIDE_EFFECTS_MANIFEST_NAME",
    "TOOL_KINDS",
    "SideEffectLedger",
    "ToolKind",
    "attach_to_agent_error",
    "attach_to_exception",
    "begin_turn",
    "classify_tool",
    "clear_tool_kinds",
    "current_effect_payload",
    "current_receipt",
    "end_turn",
    "is_write_tool",
    "parse_side_effects_text",
    "read_side_effects_manifest",
    "receipt_of",
    "record_tool_failure",
    "record_tool_result",
    "register_from_tools_dir",
    "register_tool_kinds",
    "side_effect_scope",
    "tool_kind_of",
]
