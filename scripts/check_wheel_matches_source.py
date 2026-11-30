#!/usr/bin/env python3
"""Check that a built wheel holds exactly the kernel source at a git ref.

Every ``psi_agent/`` file in the wheel must equal ``git show <ref>:src/<path>`` byte
for byte, unless it is listed in ``GENERATED``. Every tracked ``src/psi_agent/**``
file the wheel target includes must be in the wheel. Comparison is against committed
bytes, so a wheel built from a CRLF checkout fails.

Usage::

    check_wheel_matches_source.py <wheel> --ref <tag-or-commit> [--repo <dir>]

Exit status: 0 when the wheel matches, 1 otherwise.
"""

# ruff: noqa: T201  This is a CLI script; stdout is its output channel.

from __future__ import annotations

import argparse
import fnmatch
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "psi_agent/"

# Files that are in the wheel but not in git, and what writes them. Anything else
# that is not byte-identical to the ref fails the check.
GENERATED: dict[str, str] = {
    "psi_agent/_official_defaults.json": "scripts/gen_official_defaults.py",
    "psi_agent/gateway/desktop/spa-v2/dist/": "npm run build (in src/psi_agent/gateway/desktop/spa-v2)",
}


def is_generated(path: str) -> bool:
    return any(path == g or (g.endswith("/") and path.startswith(g)) for g in GENERATED)


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=repo, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def tracked_package_files(repo: Path, ref: str) -> list[str]:
    """Tracked files under src/psi_agent at *ref*, as wheel paths (psi_agent/...)."""
    out = _git(repo, "ls-tree", "-r", "-z", "--name-only", ref, "--", "src/psi_agent")
    return [name.removeprefix("src/") for name in out.decode("utf-8").split("\0") if name]


def parse_wheel_excludes(pyproject_text: str) -> list[str]:
    """The wheel target's ``exclude`` patterns in a ``pyproject.toml`` text."""
    pyproject = tomllib.loads(pyproject_text)
    target = pyproject.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {})
    return [str(p) for p in target.get("exclude", [])]


def wheel_excludes(repo: Path, ref: str) -> list[str]:
    # Reads the bytes committed at ``ref``, not the working tree: the wheel must match
    # the tag, so what the tag says to exclude is what counts (deliberate).
    return parse_wheel_excludes(_git(repo, "show", f"{ref}:pyproject.toml").decode("utf-8"))


def _excluded(src_path: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        # A bare directory pattern excludes everything below it.
        if src_path == pattern or src_path.startswith(pattern.rstrip("/") + "/"):
            return True
        if fnmatch.fnmatchcase(src_path, pattern) or fnmatch.fnmatchcase(src_path, pattern.replace("**/", "")):
            return True
    return False


def check(wheel: Path, ref: str, repo: Path = REPO_ROOT) -> list[str]:
    problems: list[str] = []
    tracked = tracked_package_files(repo, ref)
    tracked_set = set(tracked)
    excludes = wheel_excludes(repo, ref)

    with zipfile.ZipFile(wheel) as zf:
        members = {info.filename: info for info in zf.infolist() if not info.is_dir()}
        in_wheel = {name for name in members if name.startswith(PACKAGE)}

        for name in sorted(in_wheel):
            if is_generated(name):
                continue
            if name in tracked_set:
                expected = _git(repo, "show", f"{ref}:src/{name}")
                if zf.read(name) != expected:
                    problems.append(f"differs from {ref}: {name}")
            else:
                problems.append(f"not in {ref} and not a known generated file: {name}")

    for name in tracked:
        if _excluded(f"src/{name}", excludes):
            continue
        if name not in in_wheel:
            problems.append(f"missing from the wheel: {name}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--ref", required=True, help="git tag or commit the wheel must match")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    try:
        problems = check(args.wheel, args.ref, args.repo)
    except (RuntimeError, OSError, zipfile.BadZipFile) as exc:
        print(f"ERROR {exc}")
        return 1
    for problem in problems:
        print(f"FAIL  {problem}")
    if problems:
        print(f"{len(problems)} problem(s): {args.wheel.name} does not match {args.ref}")
        return 1
    print(f"OK    {args.wheel.name} matches {args.ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
