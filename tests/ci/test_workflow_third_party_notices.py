"""The `lint` job in ci.yml runs `gen_third_party_notices.py --check` and blocks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
COMMAND = "scripts/gen_third_party_notices.py --check"


def _ci() -> dict[str, Any]:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def assert_lint_runs_notices_check(workflow: dict[str, Any]) -> None:
    job = workflow["jobs"]["lint"]
    assert not job.get("continue-on-error"), "lint job is observe-only"
    steps = [s for s in job["steps"] if COMMAND in str(s.get("run", ""))]
    assert len(steps) == 1, f"lint job has {len(steps)} steps running {COMMAND!r}"
    assert not steps[0].get("continue-on-error"), "the notices check is observe-only"
    sync = next(i for i, s in enumerate(job["steps"]) if str(s.get("run", "")).strip() == "uv sync")
    assert job["steps"].index(steps[0]) > sync, "the check runs before uv sync"


def test_lint_runs_third_party_notices_check() -> None:
    assert_lint_runs_notices_check(_ci())
    assert (REPO_ROOT / "scripts" / "gen_third_party_notices.py").is_file()


def test_reverse_control_observe_only_step_is_rejected() -> None:
    workflow = _ci()
    step = next(s for s in workflow["jobs"]["lint"]["steps"] if COMMAND in str(s.get("run", "")))
    step["continue-on-error"] = True
    with pytest.raises(AssertionError, match="observe-only"):
        assert_lint_runs_notices_check(workflow)


def test_reverse_control_missing_step_is_rejected() -> None:
    workflow = _ci()
    workflow["jobs"]["lint"]["steps"] = [
        s for s in workflow["jobs"]["lint"]["steps"] if COMMAND not in str(s.get("run", ""))
    ]
    with pytest.raises(AssertionError, match="0 steps"):
        assert_lint_runs_notices_check(workflow)
