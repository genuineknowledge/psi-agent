"""The release checks in the publish job run, block, and come before the upload.

Each check takes the parsed workflow so a reverse control can feed it a broken copy.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"

Workflow = dict[str, Any]


def load(name: str) -> Workflow:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict), name
    return data


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    out = job.get("steps")
    assert isinstance(out, list), "job has no steps"
    return out


def run_index(job_steps: list[dict[str, Any]], needle: str) -> int:
    """Index of the first step whose `run` contains `needle`."""
    hits = [i for i, step in enumerate(job_steps) if needle in str(step.get("run", ""))]
    assert hits, f"no step runs {needle!r}"
    return hits[0]


# --- bundle contents check ------------------------------------------------------------------

_BUNDLE_CHECK = "scripts/check_bundle_contents.py"


def check_bundle_contents_step(workflow: Workflow) -> None:
    job_steps = steps(workflow["jobs"]["pyinstaller"])
    build = run_index(job_steps, "pyinstaller --log-level DEBUG")
    check = run_index(job_steps, _BUNDLE_CHECK)
    assert check > build, "check_bundle_contents.py runs before the PyInstaller build"
    step = job_steps[check]
    command = str(step["run"])
    assert "pyinstaller-dist" in command, "check does not look at the PyInstaller output directory"
    assert "--group kernel" in command, "check is not limited to the kernel group"
    assert not step.get("continue-on-error"), "check_bundle_contents.py step must block"
    assert "if" not in step, "check_bundle_contents.py step must run on every matrix OS"


def test_pyinstaller_runs_bundle_contents_check_after_build() -> None:
    check_bundle_contents_step(load("pyinstaller.yml"))
    assert (REPO / "scripts" / "check_bundle_contents.py").is_file()
    assert (REPO / "packaging" / "expected-contents.toml").is_file()


def _edit_check_step(**changes: Any) -> Callable[[Workflow], Workflow]:
    def mutate(workflow: Workflow) -> Workflow:
        broken = copy.deepcopy(workflow)
        for step in broken["jobs"]["pyinstaller"]["steps"]:
            if _BUNDLE_CHECK in str(step.get("run", "")):
                step.update(changes)
        return broken

    return mutate


def _move_check_first(workflow: Workflow) -> Workflow:
    broken = copy.deepcopy(workflow)
    job = broken["jobs"]["pyinstaller"]
    job["steps"] = sorted(job["steps"], key=lambda s: _BUNDLE_CHECK not in str(s.get("run", "")))
    return broken


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_edit_check_step(**{"continue-on-error": True}), id="continue-on-error"),
        pytest.param(_edit_check_step(run=f"uv run python {_BUNDLE_CHECK} pyinstaller-dist"), id="no-group"),
        pytest.param(_edit_check_step(**{"if": "matrix.os == 'ubuntu-latest'"}), id="one-os"),
        pytest.param(_edit_check_step(run="echo skipped"), id="step-removed"),
        pytest.param(_move_check_first, id="before-build"),
    ],
)
def test_bundle_check_reverse_control(mutate: Callable[[Workflow], Workflow]) -> None:
    with pytest.raises(AssertionError):
        check_bundle_contents_step(mutate(load("pyinstaller.yml")))


# --- publish job -----------------------------------------------------------------

_PUBLISH_PERMISSIONS = {"contents": "read", "id-token": "write", "attestations": "write"}
_PYPI_ACTION = "pypa/gh-action-pypi-publish@"


def _upload(job_steps: list[dict[str, Any]]) -> int:
    return next(i for i, s in enumerate(job_steps) if str(s.get("uses", "")).startswith(_PYPI_ACTION))


def publish_permissions_are_exact(workflow: Workflow) -> None:
    assert workflow["jobs"]["publish"].get("permissions") == _PUBLISH_PERMISSIONS


def publish_checks_before_upload(workflow: Workflow) -> None:
    job_steps = steps(workflow["jobs"]["publish"])
    build = run_index(job_steps, "uv build")
    upload = _upload(job_steps)
    wheel = run_index(job_steps, "scripts/check_wheel_matches_source.py")
    manifest = run_index(job_steps, "scripts/build_release_manifest.py")
    assert build < wheel < manifest < upload, "publish order must be build, wheel check, manifest, upload"
    blocking = [
        wheel,
        manifest,
        run_index(job_steps, "spa-v2/dist/index.html"),
        run_index(job_steps, "check_license_exceptions.py"),
        run_index(job_steps, "check_sensitive_content.py"),
    ]
    for i in blocking:
        assert build < i < upload, f"step {i} must run between the build and the upload"
        assert not job_steps[i].get("continue-on-error"), "release checks must block"
        assert "|| [" not in str(job_steps[i]["run"]), "release checks must not tolerate a pending exit"


def publish_checkout_has_tags(workflow: Workflow) -> None:
    """hatch-vcs needs the tag in the clone, or the version falls back to 0.1.0."""
    checkout = steps(workflow["jobs"]["publish"])[0]
    assert str(checkout["uses"]).startswith("actions/checkout@")
    assert (checkout.get("with") or {}).get("fetch-depth") == 0


def publish_verifies_the_sdist_inventory(workflow: Workflow) -> None:
    """The sdist that is uploaded is checked strictly against its inventory, before the upload."""
    job_steps = steps(workflow["jobs"]["publish"])
    build = run_index(job_steps, "uv build")
    check = run_index(job_steps, "scripts/_inventory.py verify-sdist")
    upload = _upload(job_steps)
    assert build < check < upload, "the sdist inventory check must run after the build and before the upload"
    assert not job_steps[check].get("continue-on-error"), "the sdist inventory check must block"
    assert "dist/*.tar.gz" in str(job_steps[check]["run"]), "the check does not look at the built sdist"
    assert "if" not in job_steps[check], "the sdist inventory check must always run"


def slow_sdist_test_has_one_home(workflow: Workflow) -> None:
    """The `sdist` job runs the `sdist` marker; the suite jobs skip it."""
    gates = steps(workflow["jobs"]["sdist"])
    step = gates[run_index(gates, "tests/test_sdist_contents.py")]
    assert "-m sdist" in str(step["run"])
    assert not step.get("continue-on-error"), "the sdist step must block"
    for job, needle in (
        ("tests", "pytest"),
        ("windows-tests", "tests agents/desktop/tests"),
        ("macos-tests", "tests agents/desktop/tests"),
    ):
        job_steps = steps(workflow["jobs"][job])
        command = str(job_steps[run_index(job_steps, needle)]["run"])
        assert '-m "not sdist"' in command, f"{job} would run the slow sdist test"


def publish_manifest_embeds_test_record(workflow: Workflow) -> None:
    """The manifest carries the per-OS test record written earlier in the job."""
    job_steps = steps(workflow["jobs"]["publish"])
    coverage = run_index(job_steps, "scripts/coverage_report.py")
    manifest = run_index(job_steps, "scripts/build_release_manifest.py")
    assert coverage < manifest, "coverage_report.py must run before the manifest is built"
    assert "--json coverage-record.json" in str(job_steps[coverage]["run"])
    assert "--tests coverage-record.json" in str(job_steps[manifest]["run"])


def publish_build_is_constrained(workflow: Workflow) -> None:
    job_steps = steps(workflow["jobs"]["publish"])
    command = str(job_steps[run_index(job_steps, "uv build")]["run"])
    assert "--build-constraint packaging/build-constraints.txt" in command


def pypi_attestations_stay_on(workflow: Workflow) -> None:
    upload = next(s for s in steps(workflow["jobs"]["publish"]) if str(s.get("uses", "")).startswith(_PYPI_ACTION))
    assert (upload.get("with") or {}).get("attestations", True) is not False


def _publish_runs(workflow: Workflow, event: str, ref: str, publish: bool) -> bool:
    """Evaluate the publish job's ``if`` for one trigger.

    Only the three operands the condition is allowed to use are understood; any other
    text makes the evaluation fail, so a rewritten condition is checked, not skipped.
    """
    cond = str(workflow["jobs"]["publish"].get("if", "true"))
    values = {
        "github.event_name == 'workflow_dispatch'": event == "workflow_dispatch",
        "inputs.publish": publish,
        "startsWith(github.ref, 'refs/tags/v')": ref.startswith("refs/tags/v"),
        "startsWith(github.ref, 'refs/tags/')": ref.startswith("refs/tags/"),
        "true": True,
        "false": False,
    }
    terms = [term.strip() for term in cond.split("&&")]
    unknown = [term for term in terms if term not in values]
    assert not unknown, f"publish condition has terms this check cannot evaluate: {unknown}"
    return all(values[term] for term in terms)


def publish_needs_a_manual_dispatch(workflow: Workflow) -> None:
    """A pushed tag must not reach PyPI; only a dispatch on a tag with publish ticked does."""
    dispatch = (workflow.get(True) or workflow.get("on") or {}).get("workflow_dispatch") or {}
    flag = (dispatch.get("inputs") or {}).get("publish") or {}
    assert flag.get("type") == "boolean", "workflow_dispatch has no boolean publish input"
    assert flag.get("default") is False, "publish must default to off"
    assert not _publish_runs(workflow, "push", "refs/tags/v0.2.0", publish=False), "a pushed tag publishes"
    assert not _publish_runs(workflow, "workflow_dispatch", "refs/tags/v0.2.0", publish=False), (
        "a dispatch without publish ticked publishes"
    )
    assert not _publish_runs(workflow, "workflow_dispatch", "refs/heads/main", publish=True), (
        "a dispatch on a branch publishes"
    )
    assert _publish_runs(workflow, "workflow_dispatch", "refs/tags/v0.2.0", publish=True), (
        "a dispatch on a tag with publish ticked does not publish"
    )


_PUBLISH_CHECKS = [
    publish_needs_a_manual_dispatch,
    publish_permissions_are_exact,
    publish_checkout_has_tags,
    publish_checks_before_upload,
    publish_build_is_constrained,
    pypi_attestations_stay_on,
    publish_manifest_embeds_test_record,
    publish_verifies_the_sdist_inventory,
    slow_sdist_test_has_one_home,
]


@pytest.mark.parametrize("check", _PUBLISH_CHECKS, ids=lambda f: f.__name__)
def test_publish_job(check: Callable[[Workflow], None]) -> None:
    check(load("ci.yml"))


def test_build_constraints_are_exact_pins() -> None:
    lines = (REPO / "packaging" / "build-constraints.txt").read_text(encoding="utf-8").splitlines()
    pins = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert pins, "packaging/build-constraints.txt pins nothing"
    assert all(re.fullmatch(r"[A-Za-z0-9_.\-]+==[A-Za-z0-9_.+\-]+", p) for p in pins), pins
    names = {p.split("==")[0].lower() for p in pins}
    assert {"hatchling", "hatch-vcs"} <= names


def _publish_step(predicate: Callable[[dict[str, Any]], bool], **changes: Any) -> Callable[[Workflow], Workflow]:
    def mutate(workflow: Workflow) -> Workflow:
        broken = copy.deepcopy(workflow)
        for step in broken["jobs"]["publish"]["steps"]:
            if predicate(step):
                step.update(changes)
        return broken

    return mutate


def _is(needle: str) -> Callable[[dict[str, Any]], bool]:
    return lambda s: needle in str(s.get("run", "")) or str(s.get("uses", "")).startswith(needle)


def _strip_marker_filter(workflow: Workflow, job: str) -> Workflow:
    broken = copy.deepcopy(workflow)
    for step in broken["jobs"][job]["steps"]:
        if '-m "not sdist"' in str(step.get("run", "")):
            step["run"] = str(step["run"]).replace(' -m "not sdist"', "")
    return broken


def _publish_if(cond: str) -> Callable[[Workflow], Workflow]:
    def mutate(workflow: Workflow) -> Workflow:
        broken = copy.deepcopy(workflow)
        broken["jobs"]["publish"]["if"] = cond
        return broken

    return mutate


def _extra_permission(workflow: Workflow) -> Workflow:
    broken = copy.deepcopy(workflow)
    broken["jobs"]["publish"]["permissions"]["contents"] = "write"
    return broken


def _manifest_after_upload(workflow: Workflow) -> Workflow:
    broken = copy.deepcopy(workflow)
    job = broken["jobs"]["publish"]
    job["steps"] = sorted(job["steps"], key=lambda s: "build_release_manifest.py" in str(s.get("run", "")))
    return broken


@pytest.mark.parametrize(
    ("check", "mutate"),
    [
        pytest.param(
            publish_checkout_has_tags,
            _publish_step(_is("actions/checkout@"), **{"with": {}}),
            id="shallow-checkout",
        ),
        pytest.param(
            publish_checks_before_upload,
            _publish_step(_is("spa-v2/dist/index.html"), run="echo skip"),
            id="no-spa-check",
        ),
        pytest.param(
            publish_checks_before_upload,
            _publish_step(
                _is("check_license_exceptions.py"),
                run="python3 scripts/check_license_exceptions.py || [ $? -eq 3 ]",
            ),
            id="pending-license-tolerated",
        ),
        pytest.param(publish_permissions_are_exact, _extra_permission, id="contents-write"),
        pytest.param(
            publish_needs_a_manual_dispatch,
            _publish_if("startsWith(github.ref, 'refs/tags/')"),
            id="tag-push-publishes",
        ),
        pytest.param(
            publish_needs_a_manual_dispatch,
            _publish_if("github.event_name == 'workflow_dispatch' && startsWith(github.ref, 'refs/tags/v')"),
            id="dispatch-without-publish-flag",
        ),
        pytest.param(
            publish_needs_a_manual_dispatch,
            _publish_if("github.event_name == 'workflow_dispatch' && inputs.publish"),
            id="dispatch-on-a-branch",
        ),
        pytest.param(
            publish_checks_before_upload,
            _publish_step(_is("check_wheel_matches_source.py"), run="echo skip"),
            id="no-wheel-check",
        ),
        pytest.param(publish_checks_before_upload, _manifest_after_upload, id="manifest-after-upload"),
        pytest.param(
            publish_checks_before_upload,
            _publish_step(_is("check_wheel_matches_source.py"), **{"continue-on-error": True}),
            id="observe-only",
        ),
        pytest.param(publish_build_is_constrained, _publish_step(_is("uv build"), run="uv build"), id="unconstrained"),
        pytest.param(
            pypi_attestations_stay_on,
            _publish_step(_is(_PYPI_ACTION), **{"with": {"attestations": False}}),
            id="attestations-off",
        ),
        pytest.param(
            publish_verifies_the_sdist_inventory,
            _publish_step(_is("scripts/_inventory.py"), run="echo skip"),
            id="sdist-inventory-check-removed",
        ),
        pytest.param(
            publish_verifies_the_sdist_inventory,
            _publish_step(_is("scripts/_inventory.py"), **{"continue-on-error": True}),
            id="sdist-inventory-check-observe-only",
        ),
        pytest.param(
            publish_verifies_the_sdist_inventory,
            _publish_step(_is("scripts/_inventory.py"), **{"if": "false"}),
            id="sdist-inventory-check-conditional",
        ),
        pytest.param(
            slow_sdist_test_has_one_home,
            lambda w: _strip_marker_filter(w, "windows-tests"),
            id="windows-runs-the-slow-sdist-test",
        ),
        pytest.param(
            publish_manifest_embeds_test_record,
            _publish_step(
                _is("build_release_manifest.py"), run="python3 scripts/build_release_manifest.py --dist dist"
            ),
            id="manifest-without-tests",
        ),
    ],
)
def test_publish_reverse_control(check: Callable[[Workflow], None], mutate: Callable[[Workflow], Workflow]) -> None:
    with pytest.raises(AssertionError):
        check(mutate(load("ci.yml")))
