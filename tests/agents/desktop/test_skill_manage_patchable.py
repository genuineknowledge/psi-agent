"""Bundled base skills that users patch must stay patchable through ``skill_manage``.

``skill_manage(patch)`` only edits a skill whose frontmatter carries ``created_by: agent``
or ``agent_editable: true``. A bundled skill that is meant to absorb user rules (here
``user-preferences-and-language``) has to keep one of the two, otherwise the first
``patch`` fails with "not agent-editable" and the agent starts creating a parallel skill
instead. Dropping the frontmatter line to tidy the file is the failure shape this test pins.

The shipped file also carries no timestamps: ``skill_manage`` stamps ``updated_at`` itself
when it patches, so a baked-in date is only noise that looks like history.
"""

from __future__ import annotations

import importlib
import shutil
from pathlib import Path
from typing import Any

import pytest

from psi_agent.session.runtime_context import runtime_scope

_AGENT = Path(__file__).resolve().parents[3] / "agents" / "desktop"
_SKILL = "user-preferences-and-language"
_skill_manage: Any = importlib.import_module("skill_manage").skill_manage


def _frontmatter(text: str) -> dict[str, str]:
    assert text.startswith("---\n"), "skill file must start with frontmatter"
    end = text.index("\n---", 4)
    pairs = (line.split(":", 1) for line in text[4:end].splitlines() if ":" in line)
    return {key.strip(): value.strip() for key, value in pairs}


@pytest.fixture
def agent_root(tmp_path: Path) -> Path:
    """A throwaway agent package holding a copy of the shipped skill."""
    target = tmp_path / "skills" / _SKILL
    target.mkdir(parents=True)
    shutil.copy2(_AGENT / "skills" / _SKILL / "SKILL.md", target / "SKILL.md")
    return tmp_path


def test_shipped_skill_declares_how_it_is_editable_and_has_no_timestamps() -> None:
    frontmatter = _frontmatter((_AGENT / "skills" / _SKILL / "SKILL.md").read_text(encoding="utf-8"))
    assert frontmatter.get("agent_editable") == "true"
    assert "created_by" not in frontmatter
    assert not {key for key in frontmatter if key.endswith("_at")}, frontmatter


async def test_shipped_skill_can_be_patched(agent_root: Path) -> None:
    with runtime_scope(session_id="patchable", workspace=str(agent_root), agent=str(agent_root)):
        result = await _skill_manage(action="patch", skill_name=_SKILL, content="# New body\n\n- rule one")
    assert result == f"Skill patched: {_SKILL!r}"
    patched = (agent_root / "skills" / _SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert patched.rstrip().endswith("- rule one")
    # frontmatter survives the patch, so the skill stays patchable the second time
    assert _frontmatter(patched).get("agent_editable") == "true"


async def test_skill_without_either_marker_is_refused(agent_root: Path) -> None:
    """Reverse control: the gate really depends on the frontmatter, so the tests above prove something."""
    skill_md = agent_root / "skills" / _SKILL / "SKILL.md"
    stripped = "\n".join(
        line for line in skill_md.read_text(encoding="utf-8").splitlines() if not line.startswith("agent_editable")
    )
    skill_md.write_text(stripped + "\n", encoding="utf-8")
    with runtime_scope(session_id="patchable", workspace=str(agent_root), agent=str(agent_root)):
        result = await _skill_manage(action="patch", skill_name=_SKILL, content="# New body")
    assert "not agent-editable" in result


async def _list_lines(agent_root: Path) -> list[str]:
    with runtime_scope(session_id="patchable", workspace=str(agent_root), agent=str(agent_root)):
        listing = await _skill_manage(action="list")
    return [line for line in listing.splitlines() if line.startswith("- ")]


async def test_list_tags_a_patchable_skill_with_agent(agent_root: Path) -> None:
    """The model reads the `[agent]` tag in `list` to know which skills it may patch."""
    (line,) = await _list_lines(agent_root)
    assert line.startswith(f"- {_SKILL} ")
    assert " [agent]:" in line


async def test_list_does_not_tag_a_skill_that_is_not_patchable(agent_root: Path) -> None:
    """Reverse control: the tag follows the frontmatter, it is not printed for every skill."""
    skill_md = agent_root / "skills" / _SKILL / "SKILL.md"
    kept = [line for line in skill_md.read_text(encoding="utf-8").splitlines() if not line.startswith("agent_editable")]
    skill_md.write_text("\n".join(kept) + "\n", encoding="utf-8")
    (line,) = await _list_lines(agent_root)
    assert "[agent]" not in line
