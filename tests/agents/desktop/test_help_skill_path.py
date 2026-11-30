"""The skill named by `HELP_SKILL_NAME` must be installed, or the ## Help section is never injected.

`system.py` adds `PSI_AGENT_HELP_GUIDANCE` only when `skills/<HELP_SKILL_NAME>/SKILL.md` exists, and
stays silent otherwise. `BOOTSTRAP.md` (Help Trigger) also tells the model to `read` the same path.
"""

from __future__ import annotations

import contextlib
import importlib.util
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import anyio

_REPO = Path(__file__).resolve().parents[3]
_AGENT = _REPO / "agents" / "desktop"
_SYSTEM = _AGENT / "systems" / "system.py"
_BOOTSTRAP = _AGENT / "BOOTSTRAP.md"

#: The fallback root must not point at the real ``~/.agent/skills``, or results depend on the machine.
_EMPTY_GLOBAL = Path(__file__).resolve().parent / "_no_such_global_skills_dir_"

sys.path.insert(0, str(_AGENT / "systems"))


def _system_source() -> str:
    return _SYSTEM.read_text(encoding="utf-8")


def _help_skill_name() -> str:
    """Read the ``HELP_SKILL_NAME`` literal from the source instead of duplicating it in the test."""
    match = re.search(r'^HELP_SKILL_NAME = "([^"]+)"', _system_source(), re.MULTILINE)
    assert match is not None, "system.py 里找不到 HELP_SKILL_NAME"
    return match.group(1)


def _resolve_skill_path(global_skills_dir: Path | None = None):
    """Extract ``_collect_skill_dirs`` and ``_resolve_skill_path`` from system.py without importing it.

    Only these two are exec'd, so the module-level names they use must be supplied here; a gap shows up
    as ``NameError``.
    """
    ns: dict[str, Any] = {
        "__name__": "help_skill_path_probe",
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


def test_the_help_skill_exists_where_the_injection_condition_looks_for_it() -> None:
    """The constant must point at an existing skill directory.

    Injection is guarded by ``await help_skill_md.exists()`` with no else branch.
    """
    skill_md = _AGENT / "skills" / _help_skill_name() / "SKILL.md"
    assert skill_md.is_file(), f"HELP_SKILL_NAME 指向的技能不存在: {skill_md}"


def test_the_help_skill_resolves_through_the_real_helper() -> None:
    """Resolve through the real ``_resolve_skill_path``, not just file existence.

    ``_collect_skill_dirs`` decides what counts as a skill (underscore directories, missing SKILL.md).
    """
    resolved = anyio.run(_resolve_skill_path(), anyio.Path(str(_AGENT)), _help_skill_name())
    assert resolved is not None, f"{_help_skill_name()} 没解析出来"
    assert Path(str(resolved)).is_absolute(), f"不是绝对路径: {resolved}"
    assert Path(str(resolved)).is_file(), f"解析出来的路径不存在: {resolved}"


def test_bootstrap_help_trigger_points_at_a_file_that_exists() -> None:
    """The path that BOOTSTRAP's Help Trigger tells the model to read must exist."""
    text = _BOOTSTRAP.read_text(encoding="utf-8")
    referenced = re.findall(r"`(skills/[^`]+/SKILL\.md)`", text)
    assert referenced, "BOOTSTRAP.md 的 Help Trigger 没有指向任何 SKILL.md"
    for relative in referenced:
        assert (_AGENT / relative).is_file(), f"BOOTSTRAP.md 指示读取一个不存在的文件: {relative}"


def _system_module():
    # Importing ``system.py`` adds its own directory and the tools directory to ``sys.path``; restore it
    # afterwards so later bare imports are not shadowed.
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("desktop_systems_system_help_test", _SYSTEM)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path


async def _built_prompt(agent_root: Path) -> str:
    return await _system_module().System(anyio.Path(str(agent_root))).build_system_prompt()


async def test_the_help_guidance_reaches_the_built_prompt_with_the_skill_path() -> None:
    """The assembled prompt must contain the ## Help section with the skill path."""
    text = await _built_prompt(_AGENT)
    expected_path = str(anyio.Path(str(_AGENT)) / "skills" / _help_skill_name() / "SKILL.md")
    assert "## Help" in text, "## Help 段没有进提示词"
    help_block = text[text.index("## Help") :].split("\n## ", 1)[0]
    assert expected_path in help_block, "## Help 段没带上 HELP_SKILL_NAME 指向的路径"


async def test_the_help_guidance_is_absent_when_the_skill_is_missing(tmp_path: Path) -> None:
    """Control: removing the skill directory removes the section, so the injection condition is what is tested."""
    dest = tmp_path / "desktop"
    shutil.copytree(_AGENT, dest)
    shutil.rmtree(dest / "skills" / _help_skill_name())
    text = await _built_prompt(dest)
    assert "## Help\n" not in text


def test_the_help_skill_declares_the_frontmatter_the_index_reads() -> None:
    """The skill must be listable in the index: it needs ``name`` and ``description`` fields."""
    name = _help_skill_name()
    text = (_AGENT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\n"), "SKILL.md 没有 frontmatter"
    frontmatter = text.split("---", 2)[1]
    assert re.search(rf"^name: {re.escape(name)}$", frontmatter, re.MULTILINE), (
        f"frontmatter 的 name 与目录名/常量不一致, 应为 {name}"
    )
    description = re.search(r"^description: (.+)$", frontmatter, re.MULTILINE)
    assert description is not None, "frontmatter 缺 description"
    assert description.group(1).strip(), "description 是空的"
