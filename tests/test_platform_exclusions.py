"""tests/platform_exclusions.toml: every entry is well formed and still exists.

Entries are test ids, not files, so the exclusion covers only the cases that
actually fail, and these checks keep the list honest:
a renamed or fixed test must leave the list rather than linger in it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from tests.conftest import PLATFORM_EXCLUSIONS, platform_exclusions

REPO_ROOT = Path(__file__).resolve().parents[1]
REASONS = {"open-file-rename", "symlink-privilege", "unix-socket"}
PLATFORMS = {"windows", "macos", "linux"}


def _entries(path: Path = PLATFORM_EXCLUSIONS) -> list[dict[str, str]]:
    return tomllib.loads(path.read_text(encoding="utf-8")).get("exclusion", [])


def validate(entries: list[dict[str, str]]) -> list[str]:
    problems = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        ident = entry.get("id", "")
        if "::" not in ident:
            problems.append(f"{ident!r}: id must be a full node id, not a file")
        if entry.get("platform") not in PLATFORMS:
            problems.append(f"{ident}: unknown platform {entry.get('platform')!r}")
        if entry.get("reason") not in REASONS:
            problems.append(f"{ident}: reason must be one of {sorted(REASONS)}")
        if not entry.get("detail"):
            problems.append(f"{ident}: detail is empty")
        key = (ident, entry.get("platform", ""))
        if key in seen:
            problems.append(f"{ident}: listed twice for {key[1]}")
        seen.add(key)
    return problems


def test_entries_are_well_formed() -> None:
    assert validate(_entries()) == []


def test_validation_rejects_bad_entries() -> None:
    # Reverse control for the check above.
    bad = [
        {"id": "tests/x.py", "platform": "windows", "reason": "open-file-rename", "detail": "d"},
        {"id": "tests/x.py::t", "platform": "beos", "reason": "open-file-rename", "detail": "d"},
        {"id": "tests/x.py::t", "platform": "windows", "reason": "flaky", "detail": "d"},
        {"id": "tests/x.py::u", "platform": "windows", "reason": "unix-socket", "detail": ""},
    ]
    assert len(validate(bad)) == 4


def _collected_ids(paths: list[str]) -> set[str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "testpaths=",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            "--collect-only",
            "-q",
            *paths,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PSI_INCLUDE_PLATFORM_EXCLUSIONS": "1"},
        check=False,
    )
    return {line.strip() for line in proc.stdout.splitlines() if "::" in line}


def test_every_excluded_id_still_exists() -> None:
    ids = {entry["id"] for entry in _entries()}
    files = sorted({ident.split("::", 1)[0] for ident in ids})
    collected = _collected_ids(files)
    missing = sorted(ids - collected)
    assert not missing, f"excluded ids that pytest no longer collects (remove them): {missing}"


def test_exclusions_are_filtered_by_platform(tmp_path: Path) -> None:
    path = tmp_path / "x.toml"
    path.write_text(
        "schema = 1\n"
        '[[exclusion]]\nid = "a.py::w"\nplatform = "windows"\nreason = "unix-socket"\ndetail = "d"\n'
        '[[exclusion]]\nid = "a.py::m"\nplatform = "macos"\nreason = "unix-socket"\ndetail = "d"\n',
        encoding="utf-8",
    )
    assert platform_exclusions("windows", path) == {"a.py::w"}
    assert platform_exclusions("macos", path) == {"a.py::m"}
    assert platform_exclusions("linux", path) == set()


@pytest.mark.parametrize("workflow_job", ["windows-tests", "macos-tests"])
def test_ci_jobs_no_longer_carry_their_own_deselects(workflow_job: str) -> None:
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    commands = "\n".join(step.get("run", "") for step in ci["jobs"][workflow_job]["steps"])
    assert "--deselect" not in commands, f"{workflow_job} still lists --deselect; put ids in platform_exclusions.toml"
