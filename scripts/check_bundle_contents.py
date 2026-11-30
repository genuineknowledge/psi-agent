#!/usr/bin/env python3
"""Check that an unpacked candidate installer holds what packaging/expected-contents.toml lists.

``pyinstaller.yml`` runs the ``kernel`` group on its own output; an installer pipeline
runs the other groups on its unpacked candidate.

Usage::

    check_bundle_contents.py <unpacked-dir> [--group kernel|pack|desktop ...]
        [--platform windows|macos|linux] [--root pack=<dir> ...]
        [--manifest release-manifest.json] [--expected <toml>]

Checks, in order: the expected-contents file is well formed; every entry for the
selected groups and platform has at least one path present; with ``--manifest``, pack
and frontend files match their sha256; every ``[[inventory]]`` table equals the set of
tools in its directory.

Files the model reads or executes (``tools/**/*.py``, ``skills/**/SKILL.md``,
``systems/*.py``, ``AGENTS.md``, ``TOOLS.md``) must match the manifest in both
directions; other added or missing files are warnings. ``--print-inventory`` prints a
table to paste by hand; the script never writes its own baseline.

Exit status: 0 when everything required is present and matches, 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXPECTED = REPO_ROOT / "packaging" / "expected-contents.toml"

GROUPS = ("kernel", "pack", "desktop")
PLATFORMS = ("windows", "macos", "linux")
INSIDE_KERNEL = "kernel-executable"
# "external-installer" marks files the installer pipeline outside this repository
# adds; this script only checks that each entry names a known provider.
KNOWN_PROVIDERS = frozenset({"pyinstaller.yml", "nuitka.yml", "external-installer"})
_GLOB_CHARS = frozenset("*?[")

sys.path.insert(0, str(Path(__file__).resolve().parent))
# Shared with the compliance gates: "could not see the tree" must not read as
# "saw the tree and found nothing". Only the exception is reused here -- a bundle is
# not a git checkout, so `tracked_files()`'s git-first lookup does not apply to it.
from _tracked_files import NoFilesFoundError  # noqa: E402


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ok: list[str] = field(default_factory=list)


def current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def load_expected(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def validate_expected(data: dict[str, Any]) -> list[str]:
    """Return one message per malformed entry; an empty list means the file is usable."""
    problems: list[str] = []
    entries = data.get("entry")
    if not isinstance(entries, list) or not entries:
        return ["expected-contents: no [[entry]] tables"]
    for index, entry in enumerate(entries):
        where = f"expected-contents entry #{index + 1}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: not a table")
            continue
        paths = entry.get("paths")
        if paths:
            where = f"{where} ({paths[0]!r})" if isinstance(paths, list) else where
        if entry.get("group") not in GROUPS:
            problems.append(f"{where}: group must be one of {list(GROUPS)}, got {entry.get('group')!r}")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
            problems.append(f"{where}: paths must be a non-empty list of strings")
        providers = entry.get("provided_by")
        if isinstance(providers, str):
            providers = [providers]
        if not isinstance(providers, list) or not providers:
            problems.append(f"{where}: provided_by is missing (which pipeline puts this file there?)")
        else:
            unknown = sorted(str(p) for p in providers if p not in KNOWN_PROVIDERS)
            if unknown:
                problems.append(f"{where}: unknown provided_by {unknown}; known: {sorted(KNOWN_PROVIDERS)}")
        platforms = entry.get("platforms")
        if platforms is not None and (
            not isinstance(platforms, list) or not platforms or any(p not in PLATFORMS for p in platforms)
        ):
            problems.append(f"{where}: platforms must be a non-empty subset of {list(PLATFORMS)}")
        inside = entry.get("inside")
        if inside is not None and inside != INSIDE_KERNEL:
            problems.append(f"{where}: inside must be {INSIDE_KERNEL!r}, got {inside!r}")
        if inside is not None and entry.get("group") != "kernel":
            problems.append(f"{where}: inside = {INSIDE_KERNEL!r} only makes sense in the kernel group")
    problems += validate_inventories(data)
    return problems


def validate_inventories(data: dict[str, Any]) -> list[str]:
    """Return one message per malformed ``[[inventory]]`` table.

    An absent ``[[inventory]]`` is allowed (a bundle may declare none), but a
    malformed one fails the run: silently skipping it is how a gate ends up
    checking nothing while reporting success.
    """
    problems: list[str] = []
    inventories = data.get("inventory")
    if inventories is None:
        return problems
    if not isinstance(inventories, list) or not inventories:
        return ["expected-contents: [[inventory]] present but empty"]
    for index, inv in enumerate(inventories):
        where = f"expected-contents inventory #{index + 1}"
        if not isinstance(inv, dict):
            problems.append(f"{where}: not a table")
            continue
        directory = inv.get("dir")
        if isinstance(directory, str) and directory:
            where = f"{where} ({directory})"
        if inv.get("group") not in GROUPS:
            problems.append(f"{where}: group must be one of {list(GROUPS)}, got {inv.get('group')!r}")
        if not isinstance(directory, str) or not directory:
            problems.append(f"{where}: dir must be a non-empty string")
        raw = inv.get("tools")
        if not isinstance(raw, list) or not raw or not all(isinstance(t, str) and t for t in raw):
            problems.append(f"{where}: tools must be a non-empty list of strings")
            continue
        tools: list[str] = [t for t in raw if isinstance(t, str)]
        duplicates = sorted({t for t in tools if tools.count(t) > 1})
        if duplicates:
            problems.append(f"{where}: tools lists {duplicates} more than once")
        not_python = sorted(t for t in tools if not t.endswith(".py"))
        if not_python:
            problems.append(f"{where}: tools entries must be file names ending in .py, got {not_python}")
    return problems


def discovered_tools(tools_dir: Path) -> list[str]:
    """File names the kernel would expose as tools from *tools_dir*.

    Mirrors the one discovery rule both dispatch and search use --
    ``ToolRegistry._load_from_dir`` and ``_tool_index._iter_tool_files`` each take
    ``glob("*.py")`` and drop names starting with ``_``. So private helpers
    (``_helper_env.py``), non-Python files (``EXPOSED.txt``) and nested packages
    (``helpers/``, ``_platforms/``) are not tools and must not read as additions.

    Raises :exc:`NoFilesFoundError` when the directory is absent or holds no tool
    at all: an inventory that lists tools cannot be satisfied by a directory the
    checker cannot see, and "compared nothing" must not exit like "all matched".
    """
    if not tools_dir.is_dir():
        raise NoFilesFoundError(f"no files to check under {tools_dir} (the directory does not exist)")
    names = sorted(p.name for p in tools_dir.glob("*.py") if p.is_file() and not p.name.startswith("_"))
    if not names:
        raise NoFilesFoundError(f"no files to check under {tools_dir} (it holds no exposed tool)")
    return names


def check_inventories(
    data: dict[str, Any],
    roots: dict[str, Path],
    *,
    groups: set[str],
    report: Report,
) -> None:
    """Compare each selected inventory's tool set against the bundle's."""
    for inv in data.get("inventory") or []:
        group = inv["group"]
        if group not in groups:
            continue
        tools_dir = roots[group] / inv["dir"]
        label = f"[inventory {group}/{inv['dir']}]"
        # validate_inventories() ran first and rejected anything but a list of
        # non-empty strings, so this reads the already-checked shape.
        expected: list[str] = sorted({str(t) for t in inv["tools"]})
        try:
            found = discovered_tools(tools_dir)
        except NoFilesFoundError as exc:
            report.errors.append(f"{label}: {exc}; {len(expected)} tool(s) are listed and none could be compared")
            continue
        removed = sorted(set(expected) - set(found))
        added = sorted(set(found) - set(expected))
        for name in removed:
            report.errors.append(
                f"{label}: tool removed from the bundle but still listed: {name} "
                "(a user who installs this no longer has that capability)"
            )
        for name in added:
            report.errors.append(
                f"{label}: tool present in the bundle but not in the inventory: {name} "
                "(the model can discover and execute it; add it to [[inventory]] after review)"
            )
        if not removed and not added:
            report.ok.append(f"{label}: {len(found)} tool(s) match the inventory")


def _exists(root: Path, rel: str) -> bool:
    want_dir = rel.endswith("/")
    rel = rel.rstrip("/")
    if _GLOB_CHARS & set(rel):
        hits = list(root.glob(rel))
        return any(h.is_dir() for h in hits) if want_dir else bool(hits)
    target = root / rel
    return target.is_dir() if want_dir else target.is_file()


def _find_kernel_executable(root: Path) -> Path | None:
    for name in ("psi-agent.exe", "psi-agent", "psi-agent.app"):
        candidate = root / name
        if candidate.exists():
            return candidate
    return None


def embedded_names(executable: Path) -> set[str] | None:
    """Names embedded in a PyInstaller executable, with ``/`` separators.

    ``None`` when the file is not a PyInstaller archive (or PyInstaller is not
    installed), so the caller can say "cannot inspect" instead of "missing".
    """
    # PyInstaller is optional: only the `inside = "kernel-executable"` entries need it,
    # and the publisher's pipeline outside this repository may run the pack group on a
    # machine without it.
    try:
        readers = importlib.import_module("PyInstaller.archive.readers")
    except ImportError:
        return None
    try:
        reader = readers.CArchiveReader(str(executable))
    except Exception:  # PyInstaller raises plain ValueError/OSError on a non-archive
        return None
    return {name.replace("\\", "/") for name in reader.toc}


def _check_inside(kernel_root: Path, rels: list[str], report: Report, label: str) -> None:
    executable = _find_kernel_executable(kernel_root)
    if executable is None:
        report.errors.append(f"{label}: no kernel executable under {kernel_root} to look inside")
        return
    if executable.is_dir():
        # Nuitka macOS app / standalone folder: data files lie on disk below it.
        for rel in rels:
            if list(executable.rglob(rel.rstrip("/"))) or (executable / rel).exists():
                report.ok.append(f"{label}: {rel} (on disk below {executable.name})")
                return
        report.errors.append(f"{label}: missing {' | '.join(rels)} below {executable}")
        return
    names = embedded_names(executable)
    if names is None:
        report.errors.append(
            f"{label}: cannot inspect {executable.name} (not a PyInstaller archive, or PyInstaller "
            "is not installed); this entry is unverified"
        )
        return
    for rel in rels:
        if rel.rstrip("/") in names:
            report.ok.append(f"{label}: {rel} (embedded in {executable.name})")
            return
    report.errors.append(f"{label}: missing {' | '.join(rels)} inside {executable.name}")


def check_entries(
    data: dict[str, Any],
    roots: dict[str, Path],
    *,
    groups: set[str],
    platform: str,
    report: Report,
) -> None:
    considered = 0
    for entry in data["entry"]:
        group = entry["group"]
        if group not in groups:
            continue
        platforms = entry.get("platforms")
        if platforms is not None and platform not in platforms:
            continue
        considered += 1
        rels: list[str] = entry["paths"]
        label = f"[{group}]"
        root = roots[group]
        if entry.get("inside") == INSIDE_KERNEL:
            _check_inside(root, rels, report, label)
            continue
        hit = next((rel for rel in rels if _exists(root, rel)), None)
        if hit is None:
            providers = entry["provided_by"]
            providers = [providers] if isinstance(providers, str) else providers
            report.errors.append(
                f"{label}: missing {' | '.join(rels)} under {root} "
                f"(provided by {', '.join(providers)}: {entry.get('why', '')})"
            )
        else:
            report.ok.append(f"{label}: {hit}")
    if not considered:
        # The publisher's pipeline outside this repository reads only the exit status, so
        # a --group/--platform pair that selects no entry must fail instead of passing as
        # "checked everything"; it means the selection or the file is wrong.
        report.errors.append(
            f"no expected-contents entry for groups={sorted(groups)} platform={platform}; "
            "nothing was checked (wrong --group/--platform, or the entry is missing)"
        )


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_pack_files(manifest: dict[str, Any]) -> dict[str, str]:
    pack = manifest.get("pack")
    files = pack.get("files") if isinstance(pack, dict) else None
    if not isinstance(files, dict) or not files:
        raise ValueError("release manifest has no pack.files mapping (see docs/release-manifest.md)")
    out: dict[str, str] = {}
    for rel, digest in files.items():
        if not isinstance(rel, str) or not isinstance(digest, str) or len(digest) != 64:
            raise ValueError(f"release manifest pack.files entry {rel!r} is not path -> sha256 hex")
        out[rel] = digest.lower()
    return out


_FRONTEND_IN_BUNDLE = Path("psi_agent/gateway/desktop/spa-v2/dist")


def manifest_frontend_files(manifest: dict[str, Any]) -> dict[str, str] | None:
    """Per-file frontend digests, or None when this manifest has no such mapping."""
    block = manifest.get("frontend_dist")
    if not isinstance(block, dict) or "files" not in block:
        return None
    files = block.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("release manifest frontend_dist.files is empty (see docs/release-manifest.md)")
    out: dict[str, str] = {}
    for rel, digest in files.items():
        if not isinstance(rel, str) or not isinstance(digest, str) or len(digest) != 64:
            raise ValueError(f"release manifest frontend_dist.files entry {rel!r} is not path -> sha256 hex")
        out[rel] = digest.lower()
    return out


def manifest_pack_omit(manifest: dict[str, Any]) -> set[str]:
    """Paths the release manifest explicitly allows the installer to leave out."""
    pack = manifest.get("pack")
    if not isinstance(pack, dict) or "omit" not in pack:
        return set()
    # An explicit ``"omit": null`` is a malformed manifest, not an absent key.
    omit = pack["omit"]
    if not isinstance(omit, list) or not all(isinstance(p, str) and p for p in omit):
        raise ValueError("release manifest pack.omit must be a list of path strings (see docs/release-manifest.md)")
    return {str(p) for p in omit}


def is_watched(rel: str) -> bool:
    """True for pack files the model reads or executes (see the module docstring)."""
    if rel in ("AGENTS.md", "TOOLS.md"):
        return True
    parts = rel.split("/")
    if parts[0] == "tools":
        return rel.endswith(".py")
    if parts[0] == "skills":
        return parts[-1] == "SKILL.md"
    if parts[0] == "systems":
        return len(parts) == 2 and rel.endswith(".py")
    return False


def check_manifest(
    pack_root: Path,
    expected: dict[str, str],
    report: Report,
    *,
    kind: str = "pack",
    omit: frozenset[str] | set[str] = frozenset(),
) -> None:
    watch = kind == "pack"
    omitted = 0
    if watch:
        for rel in sorted(omit - expected.keys()):
            report.errors.append(f"[manifest] pack.omit lists {rel}, which is not in pack.files")
    present: set[str] = set()
    for rel, digest in sorted(expected.items()):
        target = pack_root / rel
        if not target.is_file():
            if watch and is_watched(rel):
                if rel in omit:
                    omitted += 1
                    continue
                report.errors.append(
                    f"[manifest] listed but not in the bundle: {rel} "
                    "(a prompt, skill or tool file the release manifest vouches for; the installer must carry it)"
                )
                continue
            report.warnings.append(f"[manifest] listed but not in the bundle: {rel}")
            continue
        present.add(rel)
        actual = sha256_of(target)
        if actual != digest:
            report.errors.append(f"[manifest] sha256 mismatch: {rel} (bundle {actual}, manifest {digest})")
    if pack_root.is_dir():
        extra = sorted(
            p.relative_to(pack_root).as_posix()
            for p in pack_root.rglob("*")
            if p.is_file() and p.relative_to(pack_root).as_posix() not in expected
        )
        for rel in extra:
            if watch and is_watched(rel):
                report.errors.append(
                    f"[manifest] in the bundle but not in the manifest: {rel} "
                    "(the model reads or executes it; no release manifest vouches for it)"
                )
            else:
                report.warnings.append(f"[manifest] in the bundle but not in the manifest: {rel}")
    if not present:
        # Individual absences stay warnings (an installer may leave out tests), but
        # matching *none* of them means no digest was verified at all -- the same
        # shape as a wrong --root pack=. Not a warning: --manifest was asked for.
        report.errors.append(
            f"[manifest] compared 0 of {len(expected)} listed {kind} files under {pack_root}; "
            "no sha256 was verified (wrong --root pack=<dir>?)"
        )
        return
    report.ok.append(f"[manifest] {len(present)} of {len(expected)} {kind} files compared")
    if omitted:
        report.ok.append(f"[manifest] {omitted} watched file(s) omitted, as listed in pack.omit")


def _parse_roots(base: Path, specs: list[str]) -> dict[str, Path]:
    roots = dict.fromkeys(GROUPS, base)
    for spec in specs:
        group, sep, value = spec.partition("=")
        if not sep or group not in GROUPS or not value:
            raise ValueError(f"--root expects <group>=<dir> with group in {list(GROUPS)}, got {spec!r}")
        path = Path(value)
        roots[group] = path if path.is_absolute() else base / path
    return roots


def print_inventory(base: Path, spec: str, out: Any) -> int:
    """Print an ``[[inventory]]`` table for ``<group>=<dir>`` on stdout.

    Deliberately only prints. Updating the baseline stays a human edit and shows up
    as a reviewable diff; a checker that rewrites its own baseline from whatever it
    just found would turn an unreviewed tool into a compliant one.
    """
    group, sep, directory = spec.partition("=")
    if not sep or group not in GROUPS or not directory:
        out.write(f"ERROR --print-inventory expects <group>=<dir> with group in {list(GROUPS)}, got {spec!r}\n")
        return 1
    try:
        names = discovered_tools(base / directory)
    except NoFilesFoundError as exc:
        out.write(f"ERROR {exc}\n")
        return 1
    out.write("[[inventory]]\n")
    out.write(f'group = "{group}"\n')
    out.write(f'dir = "{directory}"\n')
    out.write("tools = [\n")
    for name in names:
        out.write(f'  "{name}",\n')
    out.write("]\n")
    out.write('why = "<what breaks when this set changes>"\n')
    return 0


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("bundle", type=Path, help="unpacked candidate installer (or a build output directory)")
    parser.add_argument("--expected", type=Path, default=DEFAULT_EXPECTED)
    parser.add_argument("--group", action="append", choices=GROUPS, help="check only these groups (repeatable)")
    parser.add_argument("--platform", choices=PLATFORMS, default=current_platform())
    parser.add_argument("--root", action="append", default=[], metavar="GROUP=DIR")
    parser.add_argument("--manifest", type=Path, help="release-manifest.json to compare pack files against")
    parser.add_argument(
        "--print-inventory",
        metavar="GROUP=DIR",
        help="print an [[inventory]] table for this directory and exit; never writes the expected file",
    )
    args = parser.parse_args(argv)

    out = sys.stdout
    if args.print_inventory is not None:
        return print_inventory(args.bundle, args.print_inventory, out)
    data = load_expected(args.expected)
    problems = validate_expected(data)
    if problems:
        for line in problems:
            out.write(f"ERROR {line}\n")
        return 1

    report = Report()
    try:
        roots = _parse_roots(args.bundle, args.root)
    except ValueError as exc:
        out.write(f"ERROR {exc}\n")
        return 1
    groups = set(args.group or GROUPS)
    check_entries(data, roots, groups=groups, platform=args.platform, report=report)
    check_inventories(data, roots, groups=groups, report=report)
    if args.manifest is not None:
        try:
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            expected = manifest_pack_files(manifest)
            frontend = manifest_frontend_files(manifest)
            omit = manifest_pack_omit(manifest)
        except (OSError, ValueError) as exc:
            report.errors.append(f"[manifest] {exc}")
        else:
            check_manifest(roots["pack"], expected, report, omit=omit)
            if frontend is not None:
                check_manifest(roots["kernel"] / _FRONTEND_IN_BUNDLE, frontend, report, kind="frontend")

    for line in report.ok:
        out.write(f"OK    {line}\n")
    for line in report.warnings:
        out.write(f"WARN  {line}\n")
    for line in report.errors:
        out.write(f"ERROR {line}\n")
    out.write(
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s); "
        f"groups={sorted(groups)} platform={args.platform}\n"
    )
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(run())
