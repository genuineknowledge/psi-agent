"""Discovery covers every registered desktop tool — including ``@mcp`` output.

The narrowing argument in ``tool_exposure`` rests on one property: a tool left
out of the request's ``tools`` array stays *discoverable* through
``tool_search`` / ``tool_describe``. That is not true if the index is narrower
than the registry, and the desktop pack has a whole class of tools where it
used to be: ``@mcp`` publishes ``browser_*`` / ``canvas_call`` / ``serper_*`` at
import time, so their names have no top-level ``async def`` for an AST scan to
find. They are read from ``.mcp_cache/<decl>.json`` instead.

The criterion is deliberately registry-shaped rather than a list of ten names:
add another ``@mcp`` declaration and the index must pick it up, or this goes
red before a narrowing can make the new tools unreachable.
"""

from __future__ import annotations

import builtins
import contextlib
import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio

from psi_agent.session.tool_exposure import MANIFEST_NAME, parse_manifest_text

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "agents" / "desktop" / "tools"

# File stems that are not callable tools. A filename-based list would advertise
# these as "call exactly as listed"; the discovery index must not include them.
_FILE_STEM_GHOSTS = {
    "browser",
    "canvas",
    "discord",
    "discord_admin",
    "github",
    "goal",
    "llm_wiki",
    "profile_tools",
    "search",
}

# The generated names the manifest and the tooling section depend on.
_GENERATED = {
    "browser_call",
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_tabs",
    "browser_take_screenshot",
    "browser_type",
    "canvas_call",
    "serper_call",
    "serper_google_search",
}


def _load(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _desktop_modules() -> Iterator[tuple[Any, Any]]:
    """Desktop ``_tool_index`` + ``tool_describe``, isolated from any other ``_tool_index``.

    The meta tools import ``_tool_index`` by its bare name; another module of
    that name already in ``sys.modules`` would shadow it, and without this swap
    ``tool_describe`` would search the wrong catalog.
    """
    saved = {name: sys.modules.get(name) for name in ("_tool_index", "tool_describe")}
    saved_path = list(sys.path)
    try:
        index = _load(_TOOLS_DIR / "_tool_index.py", "desktop_tool_index_coverage")
        sys.modules["_tool_index"] = index
        describe = _load(_TOOLS_DIR / "tool_describe.py", "desktop_tool_describe_coverage")
        sys.modules["tool_describe"] = describe
        yield index, describe
    finally:
        # ``tool_describe`` inserts its own dir at the front of ``sys.path``; left
        # behind, it shadows another pack's bare helper imports in a full run.
        sys.path[:] = saved_path
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


async def _metas(index: Any) -> list[Any]:
    return await index.index_tools(anyio.Path(str(_TOOLS_DIR)))


async def test_index_covers_every_registered_desktop_tool() -> None:
    with _desktop_modules() as (index, _describe):
        metas = await _metas(index)
    names = {meta.name for meta in metas}
    assert len(names) == 104, f"索引只覆盖 {len(names)} 个工具, 注册表是 104"
    assert names >= _GENERATED, f"索引缺生成工具: {sorted(_GENERATED - names)}"
    assert not (_FILE_STEM_GHOSTS & names), f"索引把文件名当工具: {sorted(_FILE_STEM_GHOSTS & names)}"


async def test_every_indexed_tool_can_be_described(monkeypatch: Any) -> None:
    """Criterion 1: every indexed tool is describable, no model involved.

    ``tool_describe`` rescans the directory on every call; the cached metas are
    injected so the loop measures coverage, not one scan per tool.
    """
    with _desktop_modules() as (index, describe):
        metas = await _metas(index)

        async def _cached(*_args: Any, **_kwargs: Any) -> list[Any]:
            return metas

        monkeypatch.setattr(index, "index_tools", _cached)
        for meta in metas:
            output = await describe.tool_describe(meta.name)
            # Activation (``session/tool_activation.described_tool_name``) keys on
            # this exact first line; a reformat here silently stops every
            # describe from adding its schema to the next round's array.
            assert output.startswith(f"Tool: {meta.name}\n"), f"{meta.name} 的 describe 首行不符合激活契约"
            assert "no tool named" not in output, f"{meta.name} 被当成未知工具"
            assert "Signature: async def" in output, f"{meta.name} 没有渲染签名"


async def test_generated_tools_carry_their_real_parameters() -> None:
    with _desktop_modules() as (index, describe):
        metas = await _metas(index)

        async def _cached(*_args: Any, **_kwargs: Any) -> list[Any]:
            return metas

        index.index_tools = _cached  # type: ignore[method-assign]
        checks = {
            "browser_navigate": "url: str",
            "serper_google_search": "q: str",
            "canvas_call": "tool: str",
            "browser_call": "tool: str",
        }
        for name, expected in checks.items():
            output = await describe.tool_describe(name)
            assert expected in output, f"{name} 的签名缺 {expected!r}:\n{output[:400]}"


async def test_every_delayed_tool_has_chinese_keywords() -> None:
    """A delayed tool with no Chinese vocabulary is unreachable from a Chinese
    query, which is how most users write. The keyword line is data on the
    tool, so this checks the tools, not a separate mapping that can drift."""
    declared = parse_manifest_text((_TOOLS_DIR / MANIFEST_NAME).read_text(encoding="utf-8"))
    with _desktop_modules() as (index, _describe):
        metas = await _metas(index)
    delayed = [meta for meta in metas if meta.name not in declared]
    missing = sorted(meta.name for meta in delayed if not meta.keywords_zh.strip())
    assert missing == [], f"延迟工具没有中文关键词: {missing}"
    assert len(delayed) == 82


async def test_index_does_not_import_tool_modules(monkeypatch: Any) -> None:
    """Indexing must stay pure AST + JSON.

    Importing ``_mcp`` would connect to a Playwright server at import time; a
    discovery-only path must never do that.
    """
    real_import = builtins.__import__

    def _boom(name: str, *args: Any, **kwargs: Any):
        if name == "_mcp":
            raise AssertionError("index_tools must not import tool modules")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _boom)
    with _desktop_modules() as (index, _describe):
        metas = await _metas(index)
    assert len(metas) == 104
