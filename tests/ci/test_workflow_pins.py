"""Every third-party action in every workflow is pinned to a full commit SHA."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
SHA_PIN = re.compile(r"@[0-9a-f]{40}$")


def _all_workflows() -> dict[str, dict[Any, Any]]:
    return {p.name: yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(WORKFLOWS.glob("*.yml"))}


def unpinned(workflows: dict[str, dict[Any, Any]]) -> list[str]:
    found: list[str] = []
    for name, workflow in workflows.items():
        for job_name, job in workflow["jobs"].items():
            refs = [job["uses"]] if "uses" in job else []
            refs += [step["uses"] for step in job.get("steps", []) if "uses" in step]
            found += [f"{name}:{job_name}: {ref}" for ref in refs if not ref.startswith("./")]
    assert found, "found no `uses:`; the walk is broken"
    return [ref for ref in found if not SHA_PIN.search(ref)]


def test_every_action_is_sha_pinned() -> None:
    assert unpinned(_all_workflows()) == []


@pytest.mark.parametrize(("workflow", "job"), [("ci.yml", "publish"), ("ci.yml", "antlr")])
def test_reverse_control_floating_tag_is_caught(workflow: str, job: str) -> None:
    workflows = copy.deepcopy(_all_workflows())
    step = next(s for s in workflows[workflow]["jobs"][job]["steps"] if "uses" in s)
    step["uses"] = "actions/checkout@v4"
    assert unpinned(workflows) == [f"{workflow}:{job}: actions/checkout@v4"]
