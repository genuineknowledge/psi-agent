"""Every test job uploads its junit record, and publish waits for and reports on all of them."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"

PUBLISH_NEEDS = {"lint", "sdist", "tests", "windows-tests", "macos-tests", "spa"}

JUNIT_ARTIFACTS = {
    "tests": "junit-${{ matrix.suite }}",
    "windows-tests": "junit-windows",
    "macos-tests": "junit-macos",
}


def load_ci() -> dict[Any, Any]:
    data = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _needs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job.get("steps", []))


def check_publish_needs(wf: dict[Any, Any]) -> None:
    missing = PUBLISH_NEEDS - _needs(wf["jobs"]["publish"])
    assert not missing, f"publish does not wait for: {sorted(missing)}"


def check_junit_uploads(wf: dict[Any, Any]) -> None:
    for job_name, artifact in JUNIT_ARTIFACTS.items():
        uploads = [
            s for s in _steps(wf["jobs"][job_name]) if str(s.get("uses", "")).startswith("actions/upload-artifact")
        ]
        names = [s.get("with", {}).get("name") for s in uploads]
        assert artifact in names, f"{job_name} does not upload artifact {artifact!r} (found {names})"
        (upload,) = [s for s in uploads if s.get("with", {}).get("name") == artifact]
        assert "junit-" in str(upload["with"].get("path", "")), f"{job_name} artifact has no junit file"
        assert upload.get("if") == "always()", f"{job_name} uploads junit only on success"


def check_publish_runs_coverage_report(wf: dict[Any, Any]) -> None:
    steps = _steps(wf["jobs"]["publish"])
    runs = [str(s.get("run", "")) for s in steps]
    report = [i for i, r in enumerate(runs) if "scripts/coverage_report.py" in r]
    assert report, "publish does not run scripts/coverage_report.py"
    downloads = [
        i
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("actions/download-artifact")
        and s.get("with", {}).get("pattern") == "junit-*"
    ]
    assert downloads and downloads[0] < report[0], "publish does not download junit-* before the report"
    build = [i for i, r in enumerate(runs) if r.strip().startswith("uv build")]
    assert build and report[0] < build[0], "coverage report must run before uv build"
    assert not steps[report[0]].get("continue-on-error"), "coverage report must be able to fail publish"


def test_publish_waits_for_every_gate() -> None:
    check_publish_needs(load_ci())


def test_junit_uploaded_by_every_test_job() -> None:
    check_junit_uploads(load_ci())


def test_publish_runs_coverage_report() -> None:
    check_publish_runs_coverage_report(load_ci())
    assert (ROOT / "scripts" / "coverage_report.py").is_file()


# --- Reverse controls: each check must fail on a broken copy. ---


def _broken(mutate: Any) -> dict[Any, Any]:
    wf = copy.deepcopy(load_ci())
    mutate(wf)
    return wf


def _drop_macos_need(wf: dict[Any, Any]) -> None:
    wf["jobs"]["publish"]["needs"] = [n for n in wf["jobs"]["publish"]["needs"] if n != "macos-tests"]


def _drop_windows_upload(wf: dict[Any, Any]) -> None:
    job = wf["jobs"]["windows-tests"]
    job["steps"] = [s for s in job["steps"] if not str(s.get("uses", "")).startswith("actions/upload-artifact")]


def _drop_report(wf: dict[Any, Any]) -> None:
    job = wf["jobs"]["publish"]
    job["steps"] = [s for s in job["steps"] if "coverage_report.py" not in str(s.get("run", ""))]


def _report_after_build(wf: dict[Any, Any]) -> None:
    steps = wf["jobs"]["publish"]["steps"]
    (idx,) = [i for i, s in enumerate(steps) if "coverage_report.py" in str(s.get("run", ""))]
    steps.append(steps.pop(idx))


@pytest.mark.parametrize(
    ("check", "mutate", "message"),
    [
        (check_publish_needs, _drop_macos_need, "macos-tests"),
        (check_junit_uploads, _drop_windows_upload, "junit-windows"),
        (check_publish_runs_coverage_report, _drop_report, "does not run"),
        (check_publish_runs_coverage_report, _report_after_build, "before uv build"),
    ],
    ids=["needs", "upload", "report", "order"],
)
def test_reverse_control(check: Any, mutate: Any, message: str) -> None:
    with pytest.raises(AssertionError, match=message):
        check(_broken(mutate))
