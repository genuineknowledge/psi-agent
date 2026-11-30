"""MCP tools must actually reach the tool registry, in the shape declared.

`_mcp` builds its callables **inside `_mcp`** and injects them into the host module's
globals. Their `__module__` was therefore `'_mcp'`, while `ToolRegistry._exec_tool_files`
keeps only attributes whose `__module__` equals the module it is scanning — a guard meant
to skip imported names like `json` / `logger`. The two collided, and the result was silent:

    present in `dir(module)`, absent from the registry, no warning, no error.

The failure shape: the non-MCP tools of a pack load fine while **every** MCP tool is
missing -- the search tool, all `browser_*` tools and `canvas_call` among them -- with nothing
logged.

These judgements are deliberately end-to-end through the real loader: a test that only
imported the module would pass even while the registry drops everything.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from psi_agent.session.content_roots import ContentRoot
from psi_agent.session.tool_registry import ToolRegistry
from tests._agent_trees import require

#: `tests/agents/desktop/<this file>` -> repo root -> `agents/`
_AGENTS_ROOT = Path(__file__).resolve().parents[3] / "agents"


#: Each installed pack is checked here rather than duplicating the judgement per tree.
#: Which packs are installed comes from the filesystem — see tests/_agent_trees.py.
PACKS = list(require())

#: Tools that only exist as MCP injections — nothing in the pack's source defines them
#: with `async def`, so they can only appear if the injection survived the scan.
#: (`serper` itself is sync by design and is not expected in the table.)
MCP_TOOLS = [
    "serper_google_search",
    "serper_call",
    "browser_navigate",
    "browser_snapshot",
    "browser_call",
]


@pytest.mark.parametrize("pack", PACKS)
@pytest.mark.anyio
async def test_mcp_tools_survive_the_registry_scan(pack: str) -> None:
    """Every MCP-injected tool must be in the registry for the pack that declares it."""
    root = ContentRoot(name=pack, path=_AGENTS_ROOT / pack, priority=0)
    registry = await ToolRegistry.load_content_roots([root], f"test-mcp-registration-{pack}")
    names = set(registry.tools)

    assert names, f"{pack}: 工具表是空的, 判据本身失效了"

    missing = [tool for tool in MCP_TOOLS if tool not in names]
    assert not missing, (
        f"{pack}: 这些 MCP 工具没进工具表 {missing}。"
        "最可能的原因: _mcp 注入的可调用对象没有认领宿主模块名, 于是被 "
        "ToolRegistry._exec_tool_files 的 __module__ 守卫静默丢掉。"
    )


@pytest.mark.parametrize("pack", PACKS)
def test_injected_tools_claim_their_host_module(pack: str) -> None:
    """The invariant behind the judgement above, stated directly.

    Asserting on `__module__` (not just on presence) means a future refactor that injects
    by some other route still has to satisfy the registry's scan rule.

    The bare `search` module is imported under a temporarily extended `sys.path` because
    that is exactly how the pack's private modules resolve at runtime; the module is
    dropped from `sys.modules` afterwards so the next parametrisation re-imports the other
    pack's copy instead of reusing this one.
    """
    tools_dir = _AGENTS_ROOT / pack / "tools"
    sys.path.insert(0, str(tools_dir))
    try:
        sys.modules.pop("search", None)
        module = importlib.import_module("search")
        assert module.__name__ == "search"
        for name in ("serper_google_search", "serper_call"):
            func = getattr(module, name)
            assert func.__module__ == "search", f"{pack}: {name}.__module__ == {func.__module__!r}, 会被注册表跳过"
    finally:
        sys.modules.pop("search", None)
        sys.path.remove(str(tools_dir))


#: The shape a ``serper`` ``tools/list`` has to be read against: the plain web search (the
#: one ``keep=`` names) plus a neighbour that must *not* get its own wrapper. Stubbed rather
#: than read from the pack's ``.mcp_cache/serper.json``: the cache is written at
#: implementation time and only lands in a tree that has already run the tool, so a
#: criterion that needs it would be vacuous on a clean clone — exactly where it has to hold.
_UPSTREAM_SCHEMAS: dict[str, dict[str, Any]] = {
    "google_search": {
        "name": "google_search",
        "description": "Search Google for results",
        "inputSchema": {
            "type": "object",
            "properties": {"q": {"type": "string"}, "num": {"type": "string"}},
            "required": ["q"],
        },
    },
    "webpage_scrape": {
        "name": "webpage_scrape",
        "description": "Scrape webpage by url",
        "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    },
}


def _load_search_module(pack: str) -> ModuleType:
    """Import *pack*'s ``tools/search.py`` against the schema table above.

    Both of ``_mcp``'s schema sources are replaced, because neither may run in a unit test:
    a cache miss falls through to live discovery, which imports the serper package. With
    both pinned, what is under test is exactly the declaration — ``dispatch=True,
    keep=(...)`` — read against a known server surface.

    The helpers are imported and dropped per call: another pack on ``sys.path``
    could ship ``_mcp.py`` and ``search.py`` under the same bare names, so a leftover
    ``sys.modules`` entry would silently answer for it.
    """
    tools_dir = _AGENTS_ROOT / pack / "tools"
    sys.path.insert(0, str(tools_dir))
    try:
        sys.modules.pop("search", None)
        sys.modules.pop("_mcp", None)
        # ``Any`` because the three private helpers are resolved at runtime; another pack
        # could ship a copy under the same bare name, so a module-level import is not an
        # option either (see the docstring).
        mcp_bridge: Any = importlib.import_module("_mcp")
        mcp_bridge._load_cached_schemas = lambda _name: (None, None)
        mcp_bridge._save_cached_schemas = lambda _name, _prefix, _schemas: None
        mcp_bridge._discover = lambda _config: _UPSTREAM_SCHEMAS

        spec = importlib.util.spec_from_file_location(f"psi_probe_search_{pack}", tools_dir / "search.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.modules.pop("search", None)
        sys.modules.pop("_mcp", None)
        sys.path.remove(str(tools_dir))


@pytest.mark.parametrize("pack", PACKS)
def test_keep_generates_a_wrapper_with_the_servers_own_arguments(pack: str) -> None:
    """``keep=("serper_google_search",)`` is matched against the *server's* schema keys.

    ``_mcp._apply`` compares the kept name after prefixing and, on a miss, only logs
    (''names tool(s) the server does not expose'') before carrying on. So an upstream rename
    — or a cache written by an older declaration — turns the always-loaded web search into a
    dispatcher-only name **without failing tool loading**: the model still sees
    ``serper_google_search`` in the tool array, calls it, and has its arguments checked
    against a signature that no longer came from the schema.
    """
    module = _load_search_module(pack)

    kept = getattr(module, "serper_google_search", None)
    assert kept is not None, f"{pack}: keep= 没生成 serper_google_search"

    params = inspect.signature(kept).parameters
    assert params["q"].annotation is str, f"{pack}: q 不是 str, 说明签名不是从 schema 生成的"
    assert "num" in params, f"{pack}: keep= 没命中 schema 键, 退化成别的形状"


@pytest.mark.parametrize("pack", PACKS)
def test_the_dispatcher_lists_the_tools_it_dispatches_to(pack: str) -> None:
    """The listing in ``serper_call``'s docstring is how the model names a vertical.

    The argument tables live in the generated ``serper-mcp`` skill, keyed by these same
    names, so a name missing here is a capability that is neither advertised nor documented.
    """
    module = _load_search_module(pack)

    dispatcher = getattr(module, "serper_call", None)
    assert dispatcher is not None, f"{pack}: dispatch=True 没生成 serper_call"

    doc = dispatcher.__doc__ or ""
    for name in (f"serper_{key}" for key in _UPSTREAM_SCHEMAS):
        assert name in doc, f"{pack}: serper_call 的说明里少了 {name}"
