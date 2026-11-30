"""Every tool that can act outside the machine is classified for the default evaluation.

``side_effects.TOOL_KINDS`` is the Session's own classification: ``external`` mixes browser
snapshots and canvas drawing with desktop automation, so it cannot be switched to
record-only wholesale. This file is the evaluation's own ledger on top of it. A tool that
can put something in front of another party is listed in ``DELIVERY_TOOLS`` (record-only
under ``HAITUN_EVAL_RECORD_SEND=1``). A tool that cannot is listed below with the reason.
A new ``external`` or remote-``write`` tool that is in neither list turns the test red.
"""

from __future__ import annotations

import ast
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from psi_agent.session.side_effects import ToolKind, tool_kind_of

TOOLS = Path(__file__).resolve().parents[3] / "agents" / "desktop" / "tools"


@pytest.fixture(scope="module")
def paths() -> Any:
    return importlib.import_module("_delivery_paths")


#: ``external`` tools that are not delivery, with the reason each one is safe to run.
NOT_DELIVERY_EXTERNAL = {
    "browser_call": "dispatcher: each sub-tool is classified individually (see NOT_DELIVERY_BROWSER)",
    "canvas_call": "dispatcher: each sub-tool is classified individually (see NOT_DELIVERY_CANVAS)",
    "browser_navigate": "opens a page with a GET; no body leaves, nothing is submitted",
    "browser_snapshot": "reads the accessibility tree of the open page",
    "browser_tabs": "lists, opens and switches tabs; no request body",
    "browser_take_screenshot": "captures the open page to a local file",
}

#: Remote-``write`` tools that are not delivery.
NOT_DELIVERY_WRITE = {
    "memory_add": "promotes existing evidence ids inside the workspace's local Fusion Memory store",
    "sessions_create": "starts a session on the local Gateway; no external party is involved",
}

#: Browser MCP sub-tools (``.mcp_cache/browser.json``) that are not delivery.
_OBSERVE = "observes or navigates the open page; sends no form, keystroke or body"
NOT_DELIVERY_BROWSER = dict.fromkeys(
    (
        "browser_annotate",
        "browser_close",
        "browser_console_messages",
        "browser_find",
        "browser_hide_highlight",
        "browser_highlight",
        "browser_hover",
        "browser_mouse_move_xy",
        "browser_mouse_wheel",
        "browser_navigate",
        "browser_navigate_back",
        "browser_network_request",
        "browser_network_requests",
        "browser_resize",
        "browser_resume",
        "browser_snapshot",
        "browser_start_tracing",
        "browser_start_video",
        "browser_stop_tracing",
        "browser_stop_video",
        "browser_tabs",
        "browser_take_screenshot",
        "browser_video_chapter",
        "browser_video_hide_actions",
        "browser_video_show_actions",
        "browser_wait_for",
    ),
    _OBSERVE,
)

#: Canvas MCP sub-tools (``.mcp_cache/canvas.json``) that are not delivery. They all act on the
#: canvas server on 127.0.0.1. The one that uploads to a public host is in
#: ``OFFLINE_UNAVAILABLE_MCP_TOOLS`` instead and is not loaded under ``HAITUN_EVAL_OFFLINE=1``.
NOT_DELIVERY_CANVAS = frozenset(
    {
        "align_elements",
        "batch_create_elements",
        "clear_canvas",
        "create_element",
        "create_from_mermaid",
        "delete_element",
        "describe_scene",
        "distribute_elements",
        "duplicate_elements",
        "export_scene",
        "export_to_image",
        "get_canvas_screenshot",
        "get_element",
        "get_resource",
        "group_elements",
        "import_scene",
        "lock_elements",
        "query_elements",
        "read_diagram_guide",
        "restore_snapshot",
        "set_viewport",
        "snapshot_scene",
        "ungroup_elements",
        "unlock_elements",
        "update_element",
    }
)


def _async_tool_names() -> set[str]:
    names: set[str] = set()
    for path in sorted(TOOLS.glob("*.py")):
        if path.name.startswith("_"):
            continue
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.AsyncFunctionDef) and not node.name.startswith("_"):
                names.add(node.name)
    return names


def _dispatch_generated_names() -> set[str]:
    """``<decl>_call`` plus the ``keep=`` names of every ``@mcp(dispatch=True)`` declaration."""
    names: set[str] = set()
    for path in sorted(TOOLS.glob("*.py")):
        if path.name.startswith("_"):
            continue
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(node, ast.FunctionDef):
                continue
            for deco in node.decorator_list:
                if not (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Name) and deco.func.id == "mcp"):
                    continue
                kwargs = {kw.arg: kw.value for kw in deco.keywords}
                dispatch = kwargs.get("dispatch")
                if not (isinstance(dispatch, ast.Constant) and dispatch.value is True):
                    continue
                names.add(f"{node.name}_call")
                keep = kwargs.get("keep")
                if isinstance(keep, ast.Tuple):
                    names.update(e.value for e in keep.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
    return names


def _cached_schemas(declaration: str) -> dict[str, Any]:
    data = json.loads((TOOLS / ".mcp_cache" / f"{declaration}.json").read_text(encoding="utf-8"))
    return data["schemas"]


def test_every_external_tool_is_classified_for_eval(paths: Any) -> None:
    names = _async_tool_names() | _dispatch_generated_names()
    external = {name for name in names if tool_kind_of(name) is ToolKind.EXTERNAL}
    assert external, "no external tool found: the enumeration itself is broken"
    unclassified = sorted(n for n in external if n not in paths.DELIVERY_TOOLS and n not in NOT_DELIVERY_EXTERNAL)
    assert not unclassified, (
        f"external tools neither in DELIVERY_TOOLS nor in NOT_DELIVERY_EXTERNAL: {unclassified}. "
        "Read the tool and decide whether it can put something in front of another party."
    )
    both = sorted(set(NOT_DELIVERY_EXTERNAL) & paths.DELIVERY_TOOLS)
    assert not both, f"classified both ways: {both}"


def test_every_remote_write_tool_is_classified_for_eval(paths: Any) -> None:
    names = _async_tool_names()
    remote_writes = {name for name in names if tool_kind_of(name) is ToolKind.WRITE}
    assert "send_message" in remote_writes, "the enumeration lost the Discord tools"
    unclassified = sorted(n for n in remote_writes if n not in paths.DELIVERY_TOOLS and n not in NOT_DELIVERY_WRITE)
    assert not unclassified, f"remote-write tools not classified for the evaluation: {unclassified}"


def test_every_browser_sub_tool_is_classified(paths: Any) -> None:
    cached = set(_cached_schemas("browser"))
    delivery = {n for n in paths.DELIVERY_TOOLS if n in cached}
    unclassified = sorted(cached - delivery - set(NOT_DELIVERY_BROWSER))
    assert not unclassified, f"browser sub-tools not classified for the evaluation: {unclassified}"
    both = sorted(delivery & set(NOT_DELIVERY_BROWSER))
    assert not both, f"classified both ways: {both}"
    assert {"browser_click", "browser_type", "browser_fill_form", "browser_press_key"} <= delivery


def test_every_canvas_sub_tool_is_classified(paths: Any) -> None:
    cached = {f"canvas_{name}" for name in _cached_schemas("canvas")}
    local = {f"canvas_{name}" for name in NOT_DELIVERY_CANVAS}
    unclassified = sorted(cached - local - paths.OFFLINE_UNAVAILABLE_MCP_TOOLS)
    assert not unclassified, f"canvas sub-tools not classified for the evaluation: {unclassified}"
    assert "canvas_export_to_excalidraw_url" in paths.OFFLINE_UNAVAILABLE_MCP_TOOLS


def test_delivery_tools_are_real_tools(paths: Any) -> None:
    """No ghost entries: a renamed tool must not leave a gate that guards nothing."""
    real = _async_tool_names() | set(_cached_schemas("browser"))
    ghosts = sorted(paths.DELIVERY_TOOLS - real)
    assert not ghosts, f"DELIVERY_TOOLS names that are not tools: {ghosts}"
    ghosts = sorted(paths.OFFLINE_UNAVAILABLE_MCP_TOOLS - {f"canvas_{n}" for n in _cached_schemas("canvas")})
    assert not ghosts, f"OFFLINE_UNAVAILABLE_MCP_TOOLS names that are not canvas tools: {ghosts}"


def test_discord_and_desktop_automation_are_delivery(paths: Any) -> None:
    discord = {
        "send_message",
        "react",
        "create_channel",
        "edit_channel",
        "delete_channel",
        "grant_role",
        "revoke_role",
        "timeout_member",
        "kick_member",
        "ban_member",
        "unban_member",
    }
    assert discord <= paths.DELIVERY_TOOLS
    assert "computer_use" in paths.DELIVERY_TOOLS


def test_share_brief_guard_does_not_send(paths: Any) -> None:
    """Read the tool, not the name: it validates and renders, and says it never sends."""
    text = (TOOLS / "share_brief_guard.py").read_text(encoding="utf-8")
    assert "never reads external documents, changes permissions, sends messages, or publishes" in text.replace(
        "\n    ", " "
    )
    assert "share_brief_guard" not in paths.DELIVERY_TOOLS


def test_shell_markers_live_here_and_record_send_reads_them(paths: Any) -> None:
    record_send = importlib.import_module("_record_send")
    assert not hasattr(record_send, "_MARKERS")
    assert record_send.is_delivery_command is paths.is_delivery_command
    assert paths.is_delivery_command("imsg send --to x") and not paths.is_delivery_command("imsg chats")


def test_eval_mcp_allowlists_cover_every_cached_tool_or_hide_it_on_purpose(paths: Any) -> None:
    """Under the evaluation a cached browser/canvas tool is either allowlisted or not loaded. Both are
    decisions: a tool in neither list is a tool nobody read, and it is hidden, not run."""
    browser = set(_cached_schemas("browser"))
    allowed = paths.EVAL_MCP_ALLOWED["browser"]
    hidden = browser - allowed
    undecided = sorted(hidden ^ paths.BROWSER_EVAL_UNAVAILABLE)
    assert not undecided, f"browser tools neither allowlisted nor listed as unavailable: {undecided}"
    canvas = {f"canvas_{n}" for n in _cached_schemas("canvas")}
    assert canvas - paths.EVAL_MCP_ALLOWED["canvas"] == paths.OFFLINE_UNAVAILABLE_MCP_TOOLS
    assert not (allowed & paths.BROWSER_EVAL_UNAVAILABLE)


def test_the_shell_allowlist_names_no_program_that_starts_programs_or_writes(paths: Any) -> None:
    never = {
        "sh",
        "bash",
        "zsh",
        "env",
        "xargs",
        "sed",
        "awk",
        "perl",
        "python",
        "python3",
        "node",
        "curl",
        "wget",
        "git",
        "gh",
        "ssh",
        "tee",
        "dd",
        "cp",
        "mv",
        "rm",
        "touch",
        "mkdir",
        "chmod",
        "open",
        "osascript",
        "sort",
    }
    assert not (never & paths.POSIX_READ_ONLY_COMMANDS)
    assert not hasattr(paths, "POWERSHELL_READ_ONLY_COMMANDS"), "PowerShell has no allowlist: it never runs"


def test_unknown_mcp_declarations_fail_closed_under_eval(paths: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A declaration with neither an allowlist nor a place in the read-only list loads no action."""
    monkeypatch.setenv("HAITUN_EVAL_RECORD_SEND", "1")
    assert not paths.eval_mcp_allows("some_new_server", "some_new_server_send")
    assert not paths.eval_mcp_allows("some_new_server", "anything")
    assert paths.eval_mcp_allows("serper", "serper_google_search")
    assert "serper" in paths.EVAL_MCP_READ_ONLY_DECLARATIONS
    monkeypatch.delenv("HAITUN_EVAL_RECORD_SEND")
    assert paths.eval_mcp_allows("some_new_server", "some_new_server_send"), "outside the evaluation nothing is hidden"


def _is_mcp_decorator(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return isinstance(target, ast.Name) and target.id == "mcp"


def test_every_mcp_declaration_in_the_pack_is_decided(paths: Any) -> None:
    """Every ``@mcp`` declaration under ``tools/`` is allowlisted, listed read-only, or knowingly closed."""
    declared: set[str] = set()
    for path in sorted(TOOLS.glob("*.py")):
        if path.name.startswith("_"):
            continue
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef) and any(_is_mcp_decorator(d) for d in node.decorator_list):
                declared.add(node.name)
    assert declared, "the enumeration found no @mcp declaration"
    decided = set(paths.EVAL_MCP_ALLOWED) | set(paths.EVAL_MCP_READ_ONLY_DECLARATIONS)
    assert declared <= decided, (
        f"MCP declarations nobody decided about (they load no action under eval): {sorted(declared - decided)}"
    )
