"""The per-turn skill index omits directories whose names start with an underscore.

Such directories stay on disk, but neither the index nor `skill_manage(list)` lists them.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import re
from pathlib import Path
from typing import Any

import anyio

from psi_agent.session.runtime_context import runtime_scope

_REPO = Path(__file__).resolve().parents[3]
_AGENT = _REPO / "agents" / "desktop"
_SYSTEM = _AGENT / "systems" / "system.py"


def _index_builder():
    """Run the real index function without importing the whole system module."""
    src = _SYSTEM.read_text(encoding="utf-8")
    start = src.index("def _strip_frontmatter(")
    end = src.index("async def _build_methods_index(")
    ns: dict[str, Any] = {
        "__name__": "skill_index_names_probe",
        "contextlib": contextlib,
        "hashlib": hashlib,
        "json": json,
        "re": re,
        "anyio": anyio,
        "_SKILLS_SNAPSHOT_FILE": ".skills_prompt_snapshot.json",
        "_GLOBAL_AGENT_SKILLS_DIR": anyio.Path(str(_REPO / "no-such-global-skills")),
    }
    constants = src[src.index("_SKILL_DESCRIPTION_MAX_CHARS = ") : src.index("_SKILLS_SNAPSHOT_FILE = ")]
    # exec over this repo's own controlled source: the point is to exercise the real filter.
    exec(compile(constants + src[start:end], str(_SYSTEM), "exec"), ns)
    return ns["_build_skills_index"]


def _frontmatter_name(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("name:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no name in {path}")


def test_shipped_method_skill_display_name() -> None:
    assert _frontmatter_name(_AGENT / "skills" / "method" / "SKILL.md") == "method"


async def test_skill_manage_list_skips_underscore_directories(tmp_path: Path) -> None:
    """Run the real ``skill_manage(list)``: underscore directories are hidden, normal ones listed."""
    skill_manage = importlib.import_module("skill_manage").skill_manage
    for folder in ("visible-skill", "_hidden"):
        directory = tmp_path / "skills" / folder
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(f"---\nname: {folder}\ndescription: d\n---\n", encoding="utf-8")

    with runtime_scope(session_id="skill-index-names", workspace=str(tmp_path), agent=str(tmp_path)):
        listing = await skill_manage(action="list")

    assert "visible-skill" in listing, "反向对照: 普通目录必须列出, 否则下面那条什么也证明不了"
    assert "_hidden" not in listing


def test_index_omits_underscore_skills_and_lists_method_names_once(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    for folder, body in (
        ("method", "---\nname: method\ndescription: g4\n---\n"),
        ("method-notes", "---\nname: method-notes\ndescription: notes\n---\n"),
        ("_hidden", "---\nname: _hidden\ndescription: not a product skill\n---\n"),
    ):
        directory = skills / folder
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(body, encoding="utf-8")

    xml = anyio.run(_index_builder(), anyio.Path(str(tmp_path)))
    listed = [
        line.split(":", 1)[0].replace("-", "", 1).strip() for line in xml.splitlines() if line.strip().startswith("-")
    ]
    assert listed == ["method", "method-notes"]
    assert "_hidden" not in xml
