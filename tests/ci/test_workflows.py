"""CI workflow invariants: the frontend gate blocks, ci-ok covers every job, tokens stay read-only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SPA_ROOT = REPO_ROOT / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2"

SPA_WORKFLOW = "ci.yml"
SPA_JOB = "spa"
SECURITY_GATE_STEP = "vitest (security gate)"
FULL_VITEST_STEP = "vitest"
# The HTML allowlist tests. `vitest run a b` exits 0 when only some of the named
# files exist, so a renamed file would quietly drop out of the gate; existence is
# checked here instead of being left to vitest.
SPA_SECURITY_GATE = (
    "src/services/renderMd.sanitize.test.ts",
    "src/utils/renderBlobPreview.html.test.ts",
)


def _load(name: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{name} is not a mapping"
    return data


def _steps(workflow: dict[str, Any], job: str) -> list[dict[str, Any]]:
    steps = workflow["jobs"][job].get("steps", [])
    assert isinstance(steps, list)
    return steps


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for i, step in enumerate(steps):
        if step.get("name") == name:
            return i
    raise AssertionError(f"no step named {name!r}")


def assert_security_gate_blocks(workflow: dict[str, Any]) -> None:
    """The sanitizer step exists and a failure in it fails the job."""
    step = _steps(workflow, SPA_JOB)[_step_index(_steps(workflow, SPA_JOB), SECURITY_GATE_STEP)]
    assert step.get("continue-on-error", False) is False, (
        f"{SECURITY_GATE_STEP!r} must not set continue-on-error: it is the only blocking frontend test step"
    )
    assert workflow["jobs"][SPA_JOB].get("continue-on-error", False) is False


def assert_full_suite_blocks(workflow: dict[str, Any]) -> None:
    """The full vitest run fails the job (it was observe-only until the Node 26 fix)."""
    steps = _steps(workflow, SPA_JOB)
    step = steps[_step_index(steps, FULL_VITEST_STEP)]
    assert step.get("continue-on-error", False) is False, "the full vitest step must block"


def test_security_gate_step_blocks() -> None:
    assert_security_gate_blocks(_load(SPA_WORKFLOW))


def test_security_gate_runs_every_listed_file() -> None:
    steps = _steps(_load(SPA_WORKFLOW), SPA_JOB)
    command = steps[_step_index(steps, SECURITY_GATE_STEP)]["run"]
    for rel in SPA_SECURITY_GATE:
        assert rel in command, f"{rel} is missing from the security gate command"
        assert (SPA_ROOT / rel).is_file(), f"{rel} does not exist; the gate would silently skip it"


def test_security_gate_runs_before_full_suite() -> None:
    steps = _steps(_load(SPA_WORKFLOW), SPA_JOB)
    assert _step_index(steps, SECURITY_GATE_STEP) < _step_index(steps, FULL_VITEST_STEP)


def test_full_vitest_step_blocks() -> None:
    assert_full_suite_blocks(_load(SPA_WORKFLOW))


def test_full_suite_check_rejects_continue_on_error() -> None:
    # Reverse control for the check above.
    workflow = _load(SPA_WORKFLOW)
    steps = _steps(workflow, SPA_JOB)
    steps[_step_index(steps, FULL_VITEST_STEP)]["continue-on-error"] = True
    with pytest.raises(AssertionError):
        assert_full_suite_blocks(workflow)


def test_gate_check_rejects_continue_on_error() -> None:
    # Reverse control: the check above must fail on a gate that does not block.
    workflow = _load(SPA_WORKFLOW)
    steps = _steps(workflow, SPA_JOB)
    steps[_step_index(steps, SECURITY_GATE_STEP)]["continue-on-error"] = True
    with pytest.raises(AssertionError):
        assert_security_gate_blocks(workflow)


ALLOWED_WRITE = {("ci.yml", "publish"): {"id-token", "attestations"}}


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_workflow_token_is_read_only(path: Path) -> None:
    workflow = _load(path.name)
    assert workflow.get("permissions") == {"contents": "read"}, f"{path.name} top-level permissions"
    for name, job in workflow["jobs"].items():
        writes = {k for k, v in (job.get("permissions") or {}).items() if v == "write"}
        assert writes <= ALLOWED_WRITE.get((path.name, name), set()), f"{path.name}:{name} writes {sorted(writes)}"


def test_ci_ok_waits_for_every_job() -> None:
    jobs = _load("ci.yml")["jobs"]
    gate = jobs["ci-ok"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == set(jobs) - {"ci-ok", "publish"}, "ci-ok must need every job but publish"
