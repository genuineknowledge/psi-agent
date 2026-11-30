"""``desktop`` renders its teaching blocks on every turn, business turns included.

The per-turn block (``## 当前知识点学习画像`` + ``## 强制监督规则``) is deliberately not gated on
whether the message looks like a learning question. The saving scenario
(``skills/saving-decision/SKILL.md``) has the model annotate factual statements with
``[Confirmed]`` / ``[Inferred]`` / ``[Pending Verification]``, and its eval reads them. A gate
would take that vocabulary away from a recommendation turn, which does not read as a learning
question either. This test fails if the blocks or the tags disappear from a business turn.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[2]

PROFILE_HEADING = "## 当前知识点学习画像"
POLICY_HEADING = "## 强制监督规则"
ANNOTATION_TAGS = ("[Confirmed]", "[Inferred]", "[Pending Verification]")

# Contains none of ``supervisor.is_learning_question``'s signals and no question mark.
BUSINESS_MESSAGE = "帮我看下上周的报销单"


def _load_pack_system(pack: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    workspace = REPO_ROOT / "agents" / pack
    monkeypatch.syspath_prepend(str(workspace / "systems"))
    monkeypatch.syspath_prepend(str(workspace / "tools"))
    spec = importlib.util.spec_from_file_location(f"learning_gate_{pack}_system", workspace / "systems" / "system.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _message(content: str) -> dict[str, Any]:
    return {"role": "user", "content": content, "user_id": "learning-gate-probe"}


@pytest.mark.anyio
async def test_desktop_keeps_its_blocks_on_a_business_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain business turn still carries the profile, the policy, and the annotation tags."""
    module = _load_pack_system("desktop", monkeypatch)

    block = await module.turn_context_builder(_message(BUSINESS_MESSAGE), workspace_raw=str(tmp_path))

    assert PROFILE_HEADING in block
    assert POLICY_HEADING in block
    for tag in ANNOTATION_TAGS:
        assert tag in block
