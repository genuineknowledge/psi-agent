"""Skill paths the prompt tells the model to read must be readable.

`read` and other file tools resolve relative paths against the user workspace, but skills live in the agent
package. In the installed layout the two roots differ (`--default-agent` vs `--default-workspace`), so a
hard-coded `skills/<name>/SKILL.md` in the prompt points nowhere and the rules are silently skipped,
including the `voucher_rules` call.
"""

from __future__ import annotations

import contextlib
import re
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

_REPO = Path(__file__).resolve().parents[3]
_AGENT = _REPO / "agents" / "desktop"
_SYSTEM = _AGENT / "systems" / "system.py"

#: The fallback root must not point at the real ``~/.agent/skills``, or results depend on the machine.
_EMPTY_GLOBAL = Path(__file__).resolve().parent / "_no_such_global_skills_dir_"

sys.path.insert(0, str(_AGENT / "systems"))


def _system_source() -> str:
    return _SYSTEM.read_text(encoding="utf-8")


def _load_helper(global_skills_dir: Path | None = None):
    """Extract ``_collect_skill_dirs`` and ``_resolve_skill_path`` from system.py without importing it.

    Only these two are exec'd, so the module-level names they use (``contextlib``,
    ``_GLOBAL_AGENT_SKILLS_DIR``) must be supplied here; a gap shows up as ``NameError``.
    """
    ns: dict[str, Any] = {
        "__name__": "saving_skill_path_probe",
        "contextlib": contextlib,
        "anyio": anyio,
        "_GLOBAL_AGENT_SKILLS_DIR": anyio.Path(str(global_skills_dir or _EMPTY_GLOBAL)),
    }
    src = _system_source()
    start = src.index("async def _collect_skill_dirs(")
    end = src.index("async def _build_skills_index(", start)
    # exec over this repo's own controlled source: the point is to exercise the real helper.
    exec(compile(src[start:end], str(_SYSTEM), "exec"), ns)
    return ns["_resolve_skill_path"]


async def _resolve_skill_path(agent_dir: anyio.Path, skill: str) -> anyio.Path | None:
    return await _load_helper()(agent_dir, skill)


def test_the_saving_rule_set_exists_where_the_prompt_looks_for_it() -> None:
    """The repo must ship the saving-decision rule set, or the checks below have nothing to judge."""
    assert (_AGENT / "skills" / "saving-decision" / "SKILL.md").is_file()


def test_resolve_skill_path_returns_an_absolute_path() -> None:
    """The resolved path must be absolute: a relative one resolves back to the workspace."""
    resolved = anyio.run(_resolve_skill_path, anyio.Path(str(_AGENT)), "saving-decision")
    assert resolved is not None, "_resolve_skill_path 没解析出 saving-decision"
    assert Path(str(resolved)).is_absolute(), f"不是绝对路径: {resolved}"
    assert Path(str(resolved)).is_file(), f"解析出来的路径不存在: {resolved}"


def test_resolve_skill_path_returns_none_for_a_missing_skill() -> None:
    """Return None when not found, so the caller switches to the "rules not installed" section."""
    resolved = anyio.run(_resolve_skill_path, anyio.Path(str(_AGENT)), "no-such-skill-xyz")
    assert resolved is None


def test_prompt_injects_a_resolved_path_not_a_bare_relative_one() -> None:
    """Pin the injection point: the format call must pass path= and the template must not hard-code a path.

    Testing only the helper is not enough; the bug persists if the injection still uses the no-argument
    `_SAVING_GATE_SECTION`.
    """
    src = _system_source()
    # Pins that the resolved path is passed, not one particular spelling. The injection point goes through the
    # section registry and the path arrives via ``AssemblyContext.skill_paths`` (already a str), so no ``str()``
    # wrapper. The real risk is a regression to the no-argument ``_SAVING_GATE_SECTION``, which writes a
    # relative path back into the prompt.
    injection = re.search(r"_SAVING_GATE_SECTION\.format\(\s*path=([^)]+)", src)
    assert injection is not None, "注入点没有传解析后的路径: 又把相对路径写回提示词了"
    assert "saving-decision" in injection.group(1), f"传进去的不是解析后的 saving-decision 路径: {injection.group(1)}"
    assert "{path}" in src, "模板里没有 {path} 占位符"

    section = src[src.index("_SAVING_GATE_SECTION = ") : src.index("_SAVING_GATE_SECTION_MISSING = ")]
    assert not re.search(r"`skills/saving-decision/SKILL\.md`", section), "核心规则段里仍有写死的相对路径"


def test_missing_rule_set_does_not_instruct_reading_a_nonexistent_file() -> None:
    """When the rule set is missing, the injected section must not tell the model to read a file."""
    src = _system_source()
    missing = src[src.index("_SAVING_GATE_SECTION_MISSING = ") :]
    assert "skills/saving-decision/SKILL.md" not in missing, "缺失分支仍指示读取不存在的文件"
    assert "{path}" not in missing, "缺失分支不该再带路径占位符"


@pytest.mark.parametrize("skill", ["saving-decision", "method"])
def test_known_skills_resolve(skill: str) -> None:
    resolved = anyio.run(_resolve_skill_path, anyio.Path(str(_AGENT)), skill)
    assert resolved is not None, f"{skill} 没解析出来"


def test_agent_package_wins_over_the_global_fallback_root(tmp_path: Path) -> None:
    """The agent package root wins over the fallback root, matching "nearest wins" in ``_build_skills_index``."""
    global_root = tmp_path / "global"
    (global_root / "skills" / "saving-decision").mkdir(parents=True)
    (global_root / "skills" / "saving-decision" / "SKILL.md").write_text("global", encoding="utf-8")

    resolved = anyio.run(_load_helper(global_root), anyio.Path(str(_AGENT)), "saving-decision")
    assert resolved is not None
    assert Path(str(resolved)).is_relative_to(_AGENT), f"取到了非 agent 包那份: {resolved}"


def test_a_skill_present_only_in_the_global_root_still_resolves(tmp_path: Path) -> None:
    """A skill present only in the fallback root must also resolve.

    ``_build_skills_index`` lists it, so the prompt may point at it; both lookups must agree on where skills live.
    """
    global_root = tmp_path / "global"
    (global_root / "skills" / "only-in-global").mkdir(parents=True)
    (global_root / "skills" / "only-in-global" / "SKILL.md").write_text("x", encoding="utf-8")

    resolved = anyio.run(_load_helper(global_root), anyio.Path(str(_AGENT)), "only-in-global")
    assert resolved is not None, "只在兜底根的 skill 没解析出来"
    assert Path(str(resolved)).is_file()


def test_helper_reuses_collect_skill_dirs_so_the_two_lookups_agree() -> None:
    """The helper must reuse ``_collect_skill_dirs`` instead of re-implementing the path rules."""
    src = _system_source()
    helper = src[src.index("async def _resolve_skill_path(") : src.index("async def _build_skills_index(")]
    assert "_collect_skill_dirs(" in helper, "helper 没有复用 _collect_skill_dirs"
    assert '/ "SKILL.md"' not in helper, "helper 又自己拼了 SKILL.md 路径"


def test_the_voucher_rules_gate_lives_in_the_system_prompt_not_only_the_rule_set() -> None:
    """The voucher-rule gate must also be in the system prompt, not only in SKILL.md.

    SKILL.md is loaded only if the model follows the prompt's step 4 and calls `read`, and that read can be
    skipped (a run with no read had zero `voucher_rules` calls). With the minimal gate in the prompt, the same
    question called `voucher_rules` correctly without reading SKILL.md.
    """
    section = _system_source()
    section = section[section.index("_SAVING_GATE_SECTION = ") : section.index("_SAVING_GATE_SECTION_MISSING = ")]
    assert "voucher_rules" in section, "系统提示词里没有 voucher_rules 门控"
    assert "地方消费券" in section, "门控没点明适用于地方消费券"
    # The trigger must say "clauses obtained in any way", or the rule applies only when a page is opened.
    assert "any means" in section, "没写清触发条件是'以任何方式'"
