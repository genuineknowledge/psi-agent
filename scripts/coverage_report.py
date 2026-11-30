"""Per-OS test coverage record for a release, built from the CI junit files.

Reads ``junit-<leg>.xml`` and ``deselected-<leg>.json`` (written by ``tests/conftest.py``
when ``PSI_DESELECTED_REPORT`` is set) and prints passed / failed / skipped /
deselected counts per OS.

Fails when a claimed OS (``CLAIMED_OS``) has no junit, or when Windows passed zero
named-pipe round trips in ``tests/psi_agent/test_sockets.py``. Standard library only.

Usage::

    python3 scripts/coverage_report.py reports/ [--summary FILE] [--json FILE]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

CLAIMED_OS = ("windows", "macos")

# junit leg name -> OS. The `tests` job legs all run on ubuntu.
LEG_OS = {
    "core": "linux",
    "desktop": "linux",
    "core-py312": "linux",
    "linux": "linux",
    "windows": "windows",
    "macos": "macos",
}

OS_ORDER = ("windows", "macos", "linux")

SOCKETS_CLASSNAME = "tests.psi_agent.test_sockets"
# Only the Windows named-pipe round trip counts. A constructor check such as
# ``test_resolve_named_pipe_on_windows_ok`` mentions a pipe and ends in
# ``on_windows_ok``, but it never opens one, so a green constructor must not
# satisfy this gate. The ``..._off_windows_...`` cases only monkeypatch the
# platform. Pytest's ``[param]`` suffix (``[asyncio]`` for anyio) is optional.
NAMED_PIPE_CASE = re.compile(r"named_pipe_round_trip_on_windows(\[[^\]]*\])?$")


@dataclass
class OsRecord:
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    named_pipe_passed: int = 0
    deselected: set[str] = field(default_factory=set)
    junit_files: list[str] = field(default_factory=list)

    @property
    def deselected_files(self) -> list[str]:
        return sorted({nodeid.split("::", 1)[0] for nodeid in self.deselected})


def _leg(path: Path, prefix: str) -> str | None:
    stem = path.stem
    return stem[len(prefix) :] if stem.startswith(prefix) else None


def read_junit(path: Path, record: OsRecord) -> None:
    root = ET.parse(path).getroot()
    for case in root.iter("testcase"):
        tags = {child.tag for child in case}
        if tags & {"failure", "error"}:
            record.failed += 1
        elif "skipped" in tags:
            record.skipped += 1
        else:
            record.passed += 1
            if case.get("classname") == SOCKETS_CLASSNAME and NAMED_PIPE_CASE.search(case.get("name", "")):
                record.named_pipe_passed += 1
    record.junit_files.append(path.name)


def collect(reports: Path) -> dict[str, OsRecord]:
    records: dict[str, OsRecord] = {}
    for path in sorted(reports.rglob("junit-*.xml")):
        leg = _leg(path, "junit-")
        os_name = LEG_OS.get(leg or "")
        if os_name is None:
            continue
        read_junit(path, records.setdefault(os_name, OsRecord()))
    for path in sorted(reports.rglob("deselected-*.json")):
        leg = _leg(path, "deselected-")
        os_name = LEG_OS.get(leg or "")
        if os_name is None or os_name not in records:
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            records[os_name].deselected.update(str(item) for item in data)
    return records


def check(records: dict[str, OsRecord]) -> tuple[list[str], list[str]]:
    """Return (errors, notes)."""
    errors: list[str] = []
    notes: list[str] = []
    for os_name in CLAIMED_OS:
        if os_name not in records:
            errors.append(f"missing junit for claimed OS: {os_name}")
    if "linux" not in records:
        notes.append("no Linux junit (Linux is a dev/CI environment, not a claimed platform)")
    windows = records.get("windows")
    if windows is not None and windows.named_pipe_passed == 0:
        errors.append(f"windows: 0 passed named-pipe cases in {SOCKETS_CLASSNAME}")
    return errors, notes


def render(records: dict[str, OsRecord], errors: list[str], notes: list[str]) -> str:
    lines = [
        "### Test coverage by OS",
        "",
        f"Claimed platforms: {', '.join(CLAIMED_OS)}",
        "",
        "| OS | passed | failed | skipped | deselected | junit |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for os_name in OS_ORDER:
        r = records.get(os_name)
        if r is None:
            lines.append(f"| {os_name} | - | - | - | - | missing |")
            continue
        files = ", ".join(r.junit_files)
        lines.append(f"| {os_name} | {r.passed} | {r.failed} | {r.skipped} | {len(r.deselected)} | {files} |")
    if "windows" in records:
        lines += [
            "",
            f"Windows named-pipe cases passed (`{SOCKETS_CLASSNAME}`): {records['windows'].named_pipe_passed}",
        ]
    for os_name in OS_ORDER:
        r = records.get(os_name)
        if r is None or not r.deselected:
            continue
        lines += ["", f"Deselected files on {os_name}:", ""]
        lines += [f"- `{f}`" for f in r.deselected_files]
    for note in notes:
        lines += ["", f"Note: {note}"]
    for err in errors:
        lines += ["", f"ERROR: {err}"]
    return "\n".join(lines) + "\n"


def as_json(records: dict[str, OsRecord]) -> dict[str, object]:
    return {
        "claimed_os": list(CLAIMED_OS),
        "os": {
            name: {
                "passed": r.passed,
                "failed": r.failed,
                "skipped": r.skipped,
                "deselected": len(r.deselected),
                "deselected_files": r.deselected_files,
                "named_pipe_passed": r.named_pipe_passed,
                "junit_files": r.junit_files,
            }
            for name, r in sorted(records.items())
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("reports", type=Path, help="directory holding junit-*.xml / deselected-*.json")
    parser.add_argument("--summary", type=Path, help="append the markdown report here (e.g. $GITHUB_STEP_SUMMARY)")
    parser.add_argument("--json", type=Path, help="write the machine-readable record here")
    args = parser.parse_args(argv)

    records = collect(args.reports)
    errors, notes = check(records)
    text = render(records, errors, notes)
    sys.stdout.write(text)
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(text)
    if args.json is not None:
        args.json.write_text(json.dumps(as_json(records), indent=2) + "\n", encoding="utf-8")
    for err in errors:
        sys.stderr.write(f"coverage_report: {err}\n")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
