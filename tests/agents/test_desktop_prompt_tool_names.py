"""Every tool name the desktop prompt backticks is a tool the registry dispatches.

Failure shape: the prompt tells the model to use a tool name that another
pack registers and this pack does not, sent unconditionally on every turn. The
reverse of the same drift exists in the ``## Tooling`` section (see
``test_tooling_section_names.py``); this is the prose half of it.

Two things decide whether this criterion works at all:

* **Names come from ``ToolRegistry``, not from ``tools/*.py`` filenames.**
  Some names are ``@mcp`` generated and have no file of their own, so a
  filename check clears them and the drift survives. ``EXPOSED.txt`` warns about exactly this.
* **The whitelist may shrink, never grow.** Every entry is a backticked
  snake_case token that is deliberately *not* a tool: shell commands, parameter
  names, status values, tool sub-commands. Adding one hides a real drift, so a
  new entry needs its reason stated in the PR that adds it.

This test is about prompt/registry agreement, not prompt size — it stays
useful after any slimming is finished.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import anyio

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"

sys.path.insert(0, str(_REPO_ROOT / "src"))

from psi_agent.session.tool_registry import ToolRegistry  # noqa: E402

# Backticked snake_case tokens that are deliberately not desktop tools:
# every such token measured in the base prompt. Shrink only.
#
# ``saving_calc`` / ``secret_scrub`` / ``voucher_rules`` are NOT here on
# purpose: they were proposed as non-tools, but each has its own
# ``tools/*.py`` and the registry dispatches all three, so the general
# criterion covers them and ``test_whitelist_has_no_dead_entries`` keeps
# them out.
_NOT_TOOL_NAMES = frozenset(
    {
        # external commands the prompt tells the agent to run, by bare name,
        # via bash/powershell -- not tools and deliberately not registered
        "aws",
        "docker",
        "gh",
        "git",
        "gog",
        "hf",
        "himalaya",
        "imsg",
        "ls",
        "memo",
        "ntn",
        "npm",
        "tmux",
        # parameter / field names quoted from a tool's own signature
        "content",
        "rules_json",
        "path",
        "fill_candidates_json",
        "reuse_parent_ai",
        # status values
        "completed",
        "in_progress",
        # sub-commands of a tool, not tools themselves
        "list",
        "patch",
        # ``view`` was here as a ``skill_manage`` sub-command. Its only citation
        # was in ``## Skill authoring``, which is now gated on ``skill_manage``
        # being exposed — it is not on the desktop manifest, so the section and
        # the citation both left the prompt. Dropped per the collect-only rule:
        # removing a no-longer-cited entry is a collection, not a release. If
        # ``skill_manage`` is ever exposed the citation returns, and so must the
        # entry.
        "card",
        "credentials",
        "tools",
        # ``## Method`` is only a pointer. The names below are referenced only outside the prompt, so they are
        # withdrawn under the collect-only rule: ``inputs_json`` / ``method_path`` / ``run_id`` /
        # ``resource_capacities_json`` are ``run_method`` parameters documented in SKILL.md. If they return to
        # the prompt, the entries must return too.
        #
        # ``onboarding`` must stay: it is still in the prompt, in the first-turn trigger-word list under
        # "Help Trigger" in agents/desktop/BOOTSTRAP.md, backticked, so ``_BACKTICKED`` matches it.
        "onboarding",
        # ``request_id`` is not listed: it appears only in the method skill docs, not in the prompt, and
        # ``test_whitelist_has_no_dead_entries`` treats entries absent from the prompt as dead.
    }
)

# A backticked token that looks like an identifier: lowercase, digits,
# underscores. Excludes paths, flags, CamelCase and anything with a space.
_BACKTICKED = re.compile(r"`([a-z][a-z0-9_]*)`")


def _load(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _system_module():
    # ``system.py`` puts its own dir and the tools dir on ``sys.path`` at import
    # time; left there, the desktop tools shadow other tests' bare helper
    # imports for the rest of a full test run.
    saved_path = list(sys.path)
    try:
        return _load(_AGENT_ROOT / "systems" / "system.py", "desktop_systems_system_prompt_names_test")
    finally:
        sys.path[:] = saved_path


async def _base_prompt() -> str:
    system_module = _system_module()
    system = system_module.System(anyio.Path(str(_AGENT_ROOT)))
    return await system.build_system_prompt()


async def _registered_names() -> set[str]:
    registry = await ToolRegistry.load(_AGENT_ROOT / "tools")
    return {str(name) for name in registry.tools}


async def test_every_backticked_tool_name_is_registered() -> None:
    prompt = await _base_prompt()
    registered = await _registered_names()

    cited = set(_BACKTICKED.findall(prompt))
    unknown = sorted(cited - registered - _NOT_TOOL_NAMES)

    assert unknown == [], (
        f"提示词里的工具名不在注册表里: {unknown}. "
        "要么是漂移(删掉这个名字), 要么它根本不是工具名(加进 _NOT_TOOL_NAMES 并在 PR 里写明理由)."
    )


async def test_whitelist_has_no_dead_entries() -> None:
    """A whitelist entry that is now a real tool, or no longer cited, must go.

    This is the pressure that keeps the list shrinking: entries only stay while
    they are still both cited and still not tools.
    """
    prompt = await _base_prompt()
    registered = await _registered_names()
    cited = set(_BACKTICKED.findall(prompt))

    now_real = sorted(_NOT_TOOL_NAMES & registered)
    assert now_real == [], f"这些已是真实注册工具, 应从 _NOT_TOOL_NAMES 删除: {now_real}"

    uncited = sorted(_NOT_TOOL_NAMES - cited)
    assert uncited == [], f"这些名字提示词里已不再出现, 应从 _NOT_TOOL_NAMES 删除: {uncited}"
