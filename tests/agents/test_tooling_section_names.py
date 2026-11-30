"""The prompt's ## Tooling section names every registered tool, and only those.

This is the third leg of progressive disclosure: the *names* of delayed tools
stay in the prompt even when their schemas do not. It cannot be built from
``tools/*.py`` filenames, which disagree with registration in both
directions — ``discord.py`` declares six tools, ``search.py`` declares a
dispatcher plus its kept tool, and ``@mcp`` generated tools have no file of
their own. On the desktop pack, some stems are not callable and many registered
names would be missing.

The section is rebuilt from the same static index as ``tool_search`` /
``tool_describe``, so this criterion also catches the two drifting apart.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import anyio

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"
_TOOLS_DIR = _AGENT_ROOT / "tools"

_GHOSTS = {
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


def _load(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _system_module():
    # ``system.py`` adds its own dir and the tools dir to ``sys.path`` at import.
    # Left behind, the desktop tools shadow another pack's bare helper imports
    # in a full test run.
    saved_path = list(sys.path)
    try:
        return _load(_AGENT_ROOT / "systems" / "system.py", "desktop_systems_system_tooling_test")
    finally:
        sys.path[:] = saved_path


async def _registered_names() -> set[str]:
    index = _load(_TOOLS_DIR / "_tool_index.py", "desktop_tool_index_tooling_test")
    metas = await index.index_tools(anyio.Path(str(_TOOLS_DIR)))
    return {meta.name for meta in metas}


async def test_scan_returns_registered_names_not_filenames() -> None:
    system = _system_module()
    names = await system._scan_tool_names(anyio.Path(str(_AGENT_ROOT)))
    registered = await _registered_names()

    assert set(names) == registered, (
        f"提示词工具名与注册表不一致: 缺 {sorted(registered - set(names))}, 多 {sorted(set(names) - registered)}"
    )
    assert len(names) == 104
    assert not (_GHOSTS & set(names)), f"提示词仍在宣告调不通的文件名: {sorted(_GHOSTS & set(names))}"


async def test_tooling_section_lists_every_registered_name() -> None:
    system = _system_module()
    names = await system._scan_tool_names(anyio.Path(str(_AGENT_ROOT)))
    section = system.build_tooling_section(names)

    missing = [name for name in names if f"- {name}" not in section]
    assert missing == [], f"tooling section 漏了: {missing}"
    assert section.count("\n- ") == 104
    assert not any(f"- {ghost}\n" in section or f"- {ghost}:" in section for ghost in _GHOSTS)


async def test_scan_does_not_pollute_sys_path() -> None:
    """Loading the index must not leave the desktop tools dir on ``sys.path``.

    A bare ``import _tool_index`` does; in a process that also hosts another
    pack (or in a full pytest run) the leftover entry shadows the other pack's
    bare helper imports. The loader uses ``spec_from_file_location`` instead.
    """
    system = _system_module()
    before = list(sys.path)
    await system._scan_tool_names(anyio.Path(str(_AGENT_ROOT)))
    assert sys.path == before


async def test_the_section_did_not_balloon() -> None:
    """The fix adds names, not prose: 104 registered names render to ~3.2 KB.

    A runaway growth here would silently spend the token budget the narrowing
    just bought; the bound is loose enough for tool additions but tight enough
    to catch a summaries-for-everything change.
    """
    system = _system_module()
    names = await system._scan_tool_names(anyio.Path(str(_AGENT_ROOT)))
    section = system.build_tooling_section(names)
    assert 2_800 <= len(section) <= 4_000, f"tooling section 长度异常: {len(section)}"


async def test_scan_is_also_what_the_prompt_builder_uses() -> None:
    """Wire-level check: the section that reaches the prompt carries the names.

    ``System.build_system_prompt`` is the production path; asserting on its
    output (rather than only on the helper) is what catches a future caller
    passing filenames back in.
    """
    system_module = _system_module()
    system = system_module.System(anyio.Path(str(_AGENT_ROOT)))
    prompt = await system.build_system_prompt()
    for name in sorted(await _registered_names()):
        assert f"- {name}" in prompt, f"构建出的提示词里没有 {name}"
