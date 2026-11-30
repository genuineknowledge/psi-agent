#!/usr/bin/env python3
"""Write release-manifest.json: what a tagged release was built from.

The ``publish`` job runs this after the wheel check passes, attaches the file to
the GitHub Release, and attests it with ``actions/attest-build-provenance``. The
publisher's pipeline outside this repository reads it (format: ``docs/release-manifest.md``)
and compares the agent pack inside its candidate installer against ``pack.files``
with ``scripts/check_bundle_contents.py --manifest``.

Contents:

- ``schema``: 1
- ``tag``, ``commit``: the ref the release was built from
- ``artifacts``: file name -> sha256 for each file in ``--dist`` (wheel, sdist)
- ``lockfiles``: repository path -> sha256 for the frontend and agent-pack locks
- ``frontend_dist``: per-file sha256 of the built spa-v2 ``dist/`` tree, plus one
  digest of that listing (not of the lockfile)
- ``pack.root`` and ``pack.files``: every tracked file under ``agents/desktop`` at
  the commit, path relative to the pack -> sha256 of the committed bytes
- ``tests``: optional, the per-OS record ``scripts/coverage_report.py --json``
  wrote, copied in unchanged

Usage::

    build_release_manifest.py --dist dist --ref <tag> [--tests coverage.json]
        [--repo <dir>] [-o release-manifest.json]
"""

# ruff: noqa: T201  This is a CLI script; stdout is its output channel.

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_ROOT = "agents/desktop"
LOCKFILES = (
    "src/psi_agent/gateway/desktop/spa-v2/package-lock.json",
    "agents/desktop/uv.lock",
    "uv.lock",
)
FRONTEND_DIST = "src/psi_agent/gateway/desktop/spa-v2/dist"


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=repo, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def frontend_dist_files(root: Path) -> dict[str, str]:
    """Relative posix path -> sha256 of each file in the built frontend tree.

    A missing or empty tree is an error: a release that never built the UI must
    not look complete. The lockfile does not determine these bytes.
    """
    paths = [path for path in root.rglob("*") if path.is_file()]
    if not paths:
        raise RuntimeError(f"no frontend build output in {root}")
    ordered = sorted(paths, key=lambda item: item.relative_to(root).as_posix())
    return {path.relative_to(root).as_posix(): _file_sha(path) for path in ordered}


def _listing_digest(files: dict[str, str]) -> str:
    """sha256 of ``relative/posix/path <sha256>`` lines, joined with ``\\n`` plus a trailing newline."""
    lines = [f"{rel} {digest}" for rel, digest in files.items()]
    return _sha(("\n".join(lines) + "\n").encode("utf-8"))


def frontend_dist_digest(root: Path) -> str:
    """sha256 of the listing ``frontend_dist_files`` produces.

    Two builds of the same source produce the same digest.
    """
    return _listing_digest(frontend_dist_files(root))


def committed_files(repo: Path, commit: str, prefix: str) -> dict[str, str]:
    """path relative to *prefix* -> sha256 of the committed bytes (not the checkout)."""
    out = _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", prefix)
    files: dict[str, str] = {}
    for record in out.decode("utf-8").split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, kind, _ = meta.split(" ")
        if kind != "blob" or mode == "120000":
            continue
        files[path.removeprefix(prefix.rstrip("/") + "/")] = _sha(_git(repo, "show", f"{commit}:{path}"))
    return dict(sorted(files.items()))


def build(dist: Path, ref: str, repo: Path = REPO_ROOT, tests: Path | None = None) -> dict[str, Any]:
    commit = _git(repo, "rev-parse", f"{ref}^{{commit}}").decode().strip()
    artifacts = {p.name: _file_sha(p) for p in sorted(dist.iterdir()) if p.is_file()}
    if not artifacts:
        raise RuntimeError(f"no build artifacts in {dist}")
    lockfiles = {path: _sha(_git(repo, "show", f"{commit}:{path}")) for path in LOCKFILES}
    frontend_root = repo / FRONTEND_DIST
    frontend_files = frontend_dist_files(frontend_root)
    frontend = _listing_digest(frontend_files)
    pack_files = committed_files(repo, commit, PACK_ROOT)
    if not pack_files:
        raise RuntimeError(f"no tracked files under {PACK_ROOT} at {commit}")
    manifest: dict[str, Any] = {
        "schema": 1,
        "tag": ref,
        "commit": commit,
        "artifacts": artifacts,
        "lockfiles": lockfiles,
        "frontend_dist": {"root": FRONTEND_DIST, "digest": frontend, "files": frontend_files},
        "pack": {"root": PACK_ROOT, "files": pack_files},
    }
    if tests is not None:
        manifest["tests"] = json.loads(tests.read_text(encoding="utf-8"))
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--dist", type=Path, required=True, help="directory holding the built wheel and sdist")
    parser.add_argument("--ref", required=True, help="tag the release is built from")
    parser.add_argument("--tests", type=Path, help="coverage_report.py --json output to embed")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("-o", "--output", type=Path, default=Path("release-manifest.json"))
    args = parser.parse_args(argv)
    try:
        manifest = build(args.dist, args.ref, args.repo, args.tests)
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR {exc}")
        return 1
    # Binary write with explicit \n so the file is identical on every OS.
    args.output.write_bytes((json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    counts = f"{len(manifest['artifacts'])} artifact(s), {len(manifest['pack']['files'])} pack file(s)"
    print(f"wrote {args.output}: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
