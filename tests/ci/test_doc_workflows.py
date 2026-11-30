"""The document reference check runs in CI and blocks."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[2]
_CI = _REPO / ".github" / "workflows" / "ci.yml"
_SCRIPT = "scripts/check_doc_references.py"


def _load() -> dict[str, Any]:
    return yaml.safe_load(_CI.read_text(encoding="utf-8"))


def _doc_reference_steps(workflow: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    found = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if _SCRIPT in str(step.get("run", "")):
                found.append((job, step))
    return found


def assert_doc_references_gate(workflow: dict[str, Any]) -> None:
    steps = _doc_reference_steps(workflow)
    assert steps, f"no ci.yml step runs {_SCRIPT}"
    for job, step in steps:
        assert step.get("continue-on-error", False) is False, "doc reference step must block"
        assert job.get("continue-on-error", False) is False, "doc reference job must block"


def test_doc_references_step_is_a_gate() -> None:
    assert_doc_references_gate(_load())


def test_doc_references_script_exists() -> None:
    assert (_REPO / _SCRIPT).is_file()


@pytest.mark.parametrize("where", ["step", "job"])
def test_reverse_control_continue_on_error_fails(where: str) -> None:
    workflow = copy.deepcopy(_load())
    job, step = _doc_reference_steps(workflow)[0]
    (step if where == "step" else job)["continue-on-error"] = True
    with pytest.raises(AssertionError):
        assert_doc_references_gate(workflow)


def test_reverse_control_missing_step_fails() -> None:
    workflow = copy.deepcopy(_load())
    for job, step in _doc_reference_steps(workflow):
        job["steps"].remove(step)
    with pytest.raises(AssertionError):
        assert_doc_references_gate(workflow)
