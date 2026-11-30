"""Guard against ghost tool names in the runtime-facing desktop docs.

A ghost tool is a name written as if it were a real, callable tool that has no
matching top-level ``async def`` in ``tools/*.py``. The failure shape this test
pins: a doc (or a skill copied in from elsewhere) teaches the model
a tool that does not exist in this pack. Calling it fails with "tool does not
exist", and the model burns rounds on "not found" retries until the turn hits
``max_tool_rounds``.

Rule applied to every runtime-facing doc (AGENTS.md, TOOLS.md, and every
skill document under ``skills/``): every identifier with a tool-family prefix in
``_TOOL_PREFIXES`` must resolve against the real tool surface of this pack
(``tools/*.py``), or be a documented non-tool (``DOC_ONLY``), or read as a
family reference (globs ending in ``_``, labels that prefix a real tool, or
tool-table row headers of the form `` `name` (``name.py`` ...) ``).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = WORKSPACE_ROOT / "tools"

#: Prefixes of tool families this pack ships; identifiers with one of these
#: prefixes in a runtime doc are treated as tool references.
_TOOL_PREFIXES = ("wiki_",)

# Prefixed identifiers the docs deliberately name as *non-tools*
# (event tags, routing/context hints, "there is no X" statements, block markers).
# Each entry needs a reason.
DOC_ONLY: dict[str, str] = {}

# Directories whose *.md files are skill internals (generated code,
# vendored bundles, schemas of sub-packages), not runtime-loaded guidance.
_SKIP_DIRS = {
    "examples",
    "method",
    "generated",
    "grammar",
    "node_modules",
    "__pycache__",
    "runtime",
}

_TOKEN_RE = re.compile(r"\b((?:" + "|".join(map(re.escape, _TOOL_PREFIXES)) + r")[a-z_]+)\b")


def _tool_names(tools_dir: Path) -> set[str]:
    """Public async tool function names with a ``_TOOL_PREFIXES`` prefix, from tools/*.py via AST."""
    names: set[str] = set()
    for py in tools_dir.glob("*.py"):
        if py.name.startswith("_"):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith(_TOOL_PREFIXES):
                names.add(node.name)
    return names


def _runtime_docs() -> list[Path]:
    """AGENTS.md, TOOLS.md, and every skill document a model may be shown."""
    docs = [WORKSPACE_ROOT / name for name in ("AGENTS.md", "TOOLS.md")]
    for p in (WORKSPACE_ROOT / "skills").rglob("*.md"):
        if not any(part in _SKIP_DIRS for part in p.relative_to(WORKSPACE_ROOT).parts):
            docs.append(p)
    return docs


def _tool_mentions(text: str) -> set[str]:
    """Extract prefixed tool-like identifiers referenced from prose."""
    return set(_TOKEN_RE.findall(text))


def _is_family_glob(token: str) -> bool:
    """Glob-style family reference: ``wiki_`` style tokens."""
    return token.endswith("_")


def _prefixes_a_real_tool(token: str, real: set[str]) -> bool:
    """Category/module label naming a family of real tools (``wiki`` -> ``wiki_*``)."""
    return any(name.startswith(token) and name != token for name in real)


def _is_module_header(token: str, text: str) -> bool:
    """Row header `` `name` (``name.py`` ...) `` of the AGENTS.md tool table."""
    return re.search(rf"`{re.escape(token)}`\s*\(`{re.escape(token)}\.py`", text) is not None


def _unresolved_mentions(text: str, real: set[str]) -> dict[str, str]:
    """Map each doc mention that fails every allowance rule to its reason."""
    unresolved: dict[str, str] = {}
    for token in sorted(_tool_mentions(text)):
        if (
            token in real
            or token in DOC_ONLY
            or _is_family_glob(token)
            or _prefixes_a_real_tool(token, real)
            or _is_module_header(token, text)
        ):
            continue
        else:
            unresolved[token] = "no matching tool definition"
    return unresolved


def test_all_runtime_docs_only_reference_real_tools() -> None:
    """Every prefixed name any desktop doc treats as a tool must exist."""
    real = _tool_names(TOOLS_DIR)
    for doc in _runtime_docs():
        unresolved = _unresolved_mentions(doc.read_text(encoding="utf-8"), real)
        assert not unresolved, f"{doc.relative_to(WORKSPACE_ROOT)} names tool(s) with no definition: {unresolved}"


def test_a_ghost_name_is_reported() -> None:
    """Reverse control: a made-up tool name in prose is flagged, a real one is not."""
    real = _tool_names(TOOLS_DIR)
    assert real, "the pack must expose at least one prefixed tool for this guard to mean anything"
    some_real = sorted(real)[0]
    assert _unresolved_mentions(f"call `{some_real}` first", real) == {}
    assert _unresolved_mentions("call `wiki_made_up_tool` first", real) == {
        "wiki_made_up_tool": "no matching tool definition"
    }
