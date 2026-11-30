"""Generate THIRD_PARTY_NOTICES.md from the lockfiles and the asset register.

Sources: every package in ``uv.lock`` and ``agents/desktop/uv.lock``, every non-dev
package in ``spa-v2/package-lock.json``, and ``packaging/assets-licenses.toml``.

A locked Python ``name==version`` takes its license from installed metadata of the
same version, then the value already recorded for that version, then the PyPI JSON
API (skipped with ``--offline``), else ``unknown``. Installed metadata comes first so a
hand edit to the generated file cannot make itself authoritative. ``unknown`` is never
guessed; ``tests/deploy/test_license_denylist.py`` fails until it is registered in
``packaging/license-exceptions.toml``.

Usage:
    uv run python scripts/gen_third_party_notices.py            # generate
    uv run python scripts/gen_third_party_notices.py --offline  # generate, no PyPI lookups
    uv run python scripts/gen_third_party_notices.py --refresh  # look every license up again
    uv run python scripts/gen_third_party_notices.py --check    # verify without network (CI)
"""

from __future__ import annotations

import argparse
import difflib
import importlib.metadata
import json
import re
import sys
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON_LOCKS: tuple[str, ...] = ("uv.lock", "agents/desktop/uv.lock")
NPM_LOCK = "src/psi_agent/gateway/desktop/spa-v2/package-lock.json"
ASSETS_TOML = "packaging/assets-licenses.toml"
OUTPUT = "THIRD_PARTY_NOTICES.md"

UNKNOWN = "unknown"
_NO_BASIS = "-"
_LICENSE_FIELD_MAX = 80
_CLASSIFIER_PREFIX = "License :: "
_PYPI_URL = "https://pypi.org/pypi/{name}/{version}/json"
_PYPI_ATTEMPTS = 3

SCOPE_RUNTIME = "runtime"
SCOPE_DEV = "dev only"

SECTION_PYTHON = "## Python dependencies"
SECTION_NPM = "## Frontend dependencies (spa-v2, non-dev)"
SECTION_ASSETS = "## Bundled assets and prebuilt code"


@dataclass(frozen=True)
class PythonRow:
    name: str
    version: str
    license: str
    basis: str
    scope: str
    locks: str


@dataclass(frozen=True)
class NpmRow:
    name: str
    version: str
    license: str


@dataclass(frozen=True)
class AssetRow:
    path: str
    kind: str
    source: str
    license: str


@dataclass(frozen=True)
class Notices:
    python: tuple[PythonRow, ...]
    npm: tuple[NpmRow, ...]
    assets: tuple[AssetRow, ...]


# ---------------------------------------------------------------- license picking


def pick_license(expression: str | None, license_field: str | None, classifiers: Iterable[str]) -> tuple[str, str]:
    """Return ``(license, basis)`` from the three metadata fields, in priority order.

    A long ``License`` field is the full license text (contourpy, matplotlib), not an
    identifier, so it is skipped in favour of the classifiers rather than truncated.
    """
    if expression and expression.strip():
        return _flatten(expression), "License-Expression"
    field = (license_field or "").strip()
    if field and field.upper() != "UNKNOWN" and "\n" not in field and len(field) <= _LICENSE_FIELD_MAX:
        return _flatten(field), "License"
    names = [c.split(" :: ")[-1].strip() for c in classifiers if c.startswith(_CLASSIFIER_PREFIX)]
    if names:
        return "; ".join(sorted(set(names))), "classifier"
    return UNKNOWN, _NO_BASIS


def _flatten(text: str) -> str:
    return " ".join(text.split())


def _installed_license(name: str, version: str) -> tuple[str, str] | None:
    try:
        meta = importlib.metadata.metadata(name)
    except importlib.metadata.PackageNotFoundError:
        return None
    if meta.get("Version") != version:
        return None
    return pick_license(meta.get("License-Expression"), meta.get("License"), meta.get_all("Classifier") or [])


def _pypi_license(name: str, version: str) -> tuple[str, str] | None:
    url = _PYPI_URL.format(name=name, version=version)
    for attempt in range(_PYPI_ATTEMPTS):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                info = json.load(response)["info"]
        except OSError as exc:
            sys.stderr.write(f"PyPI lookup failed ({attempt + 1}/{_PYPI_ATTEMPTS}) {name}=={version}: {exc}\n")
            time.sleep(1 + attempt)
            continue
        return pick_license(info.get("license_expression"), info.get("license"), info.get("classifiers") or [])
    return None


# ---------------------------------------------------------------- sources


def _lock_scopes(lock: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """Map each registry package in one uv.lock to ``(version, scope)``.

    Runtime = reachable from the project packages (editable / virtual sources)
    through ``dependencies`` and every ``optional-dependencies`` extra of the
    projects, following the extras each edge requests. Markers are ignored on
    purpose: the notices cover every platform the lock resolves for. Anything else
    in the lock is only reachable through dev groups.
    """
    packages = {p["name"]: p for p in lock.get("package", [])}
    projects = [p for p in packages.values() if not _is_registry(p)]
    queue: list[tuple[str, frozenset[str]]] = []
    for project in projects:
        queue.append((project["name"], frozenset(project.get("optional-dependencies", {}))))
    seen: set[tuple[str, frozenset[str]]] = set()
    reached: set[str] = set()
    while queue:
        name, extras = queue.pop()
        if (name, extras) in seen or name not in packages:
            continue
        seen.add((name, extras))
        reached.add(name)
        package = packages[name]
        edges = list(package.get("dependencies", []))
        for extra in extras:
            edges.extend(package.get("optional-dependencies", {}).get(extra, []))
        for edge in edges:
            queue.append((edge["name"], frozenset(edge.get("extra", []))))
    result: dict[str, tuple[str, str]] = {}
    for name, package in packages.items():
        if not _is_registry(package):
            continue
        result[name] = (package["version"], SCOPE_RUNTIME if name in reached else SCOPE_DEV)
    return result


def _is_registry(package: Mapping[str, Any]) -> bool:
    return "registry" in package.get("source", {})


def python_packages(root: Path) -> list[tuple[str, str, str, str]]:
    """``(name, version, scope, locks)`` for every registry package across both locks."""
    merged: dict[tuple[str, str], tuple[set[str], set[str]]] = {}
    for label in PYTHON_LOCKS:
        lock = tomllib.loads((root / label).read_text(encoding="utf-8"))
        for name, (version, scope) in _lock_scopes(lock).items():
            scopes, locks = merged.setdefault((name, version), (set(), set()))
            scopes.add(scope)
            locks.add(label)
    rows = []
    for (name, version), (scopes, locks) in sorted(merged.items()):
        scope = SCOPE_RUNTIME if SCOPE_RUNTIME in scopes else SCOPE_DEV
        rows.append((name, version, scope, ", ".join(label for label in PYTHON_LOCKS if label in locks)))
    return rows


def npm_rows(root: Path) -> tuple[NpmRow, ...]:
    lock = json.loads((root / NPM_LOCK).read_text(encoding="utf-8"))
    rows: set[NpmRow] = set()
    for path, package in lock.get("packages", {}).items():
        if not path or package.get("dev"):
            continue
        name = package.get("name") or path.rsplit("node_modules/", 1)[-1]
        license_value = package.get("license")
        text = _flatten(license_value) if isinstance(license_value, str) and license_value.strip() else UNKNOWN
        if text.upper() == "UNKNOWN":
            text = UNKNOWN
        rows.add(NpmRow(name=name, version=str(package.get("version", "")), license=text))
    return tuple(sorted(rows, key=lambda r: (r.name, r.version)))


def asset_rows(root: Path) -> tuple[AssetRow, ...]:
    data = tomllib.loads((root / ASSETS_TOML).read_text(encoding="utf-8"))
    rows = []
    for entry in data.get("asset", []):
        license_value = _flatten(str(entry.get("license", ""))) or UNKNOWN
        rows.append(
            AssetRow(
                path=str(entry["path"]),
                kind=str(entry.get("kind", "")),
                source=_flatten(str(entry.get("source", ""))),
                license=license_value,
            )
        )
    return tuple(sorted(rows, key=lambda r: r.path))


# ---------------------------------------------------------------- build / render / parse

Resolver = Callable[[str, str], tuple[str, str] | None]


def build(
    root: Path,
    recorded: Notices | None,
    *,
    installed: Resolver | None = None,
    remote: Resolver | None = None,
) -> Notices:
    """Resolve every locked package's license.

    ``installed`` defaults to ``_installed_license`` looked up at call time, not as
    a default argument value: binding it at definition time made the resolver
    impossible to substitute, so the tests' fake never took effect.

    Installed metadata outranks the recorded value whenever the installed version
    equals the locked version. The recorded value is what keeps the result stable
    across platforms, but trusting it *first* meant a hand edit to
    THIRD_PARTY_NOTICES.md was read back as authoritative and reproduced verbatim,
    so ``--check`` could not see it -- and the denylist test reads the same file.
    Packages that are not installed here (another platform's wheels, or a different
    version) still fall back to the recorded value.
    """
    resolve_installed = _installed_license if installed is None else installed
    previous = {(r.name, r.version): (r.license, r.basis) for r in (recorded.python if recorded else ())}
    python: list[PythonRow] = []
    for name, version, scope, locks in python_packages(root):
        found = resolve_installed(name, version) or previous.get((name, version))
        if found is None and remote is not None:
            found = remote(name, version)
        license_value, basis = found or (UNKNOWN, _NO_BASIS)
        python.append(PythonRow(name, version, license_value, basis, scope, locks))
    return Notices(python=tuple(python), npm=npm_rows(root), assets=asset_rows(root))


_HEADER = """\
# Third-party components and licenses

Generated by `scripts/gen_third_party_notices.py`. **Do not edit by hand.** After changing a dependency or asset, run:

```bash
uv run python scripts/gen_third_party_notices.py
```

CI runs it with `--check` and fails when this file and the lockfiles disagree.
`tests/deploy/test_license_denylist.py` reads this file: an AGPL, GPL or SSPL entry, or one whose license is
`unknown`, fails unless `packaging/license-exceptions.toml` records why it is accepted.

The license of this repository's own code is in [LICENSE.md](LICENSE.md). The tables list the license each component
**declares**, not a legal reading of it. Whether redistribution is allowed is the publisher's call; see
[docs/redistribution.md](docs/redistribution.md).

- **Basis** is the metadata field the license came from: `License-Expression`, then a `License` field of at most 80
  characters, then a `License ::` classifier. With none of them the license is `unknown`, never a guess.
- **Scope**: `runtime` is reachable from the project dependencies, extras included; `dev only` is reachable only
  through the dev dependency group and does not ship. Platform markers are not filtered, so every platform is listed.
"""


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def render(notices: Notices) -> str:
    lines = [_HEADER, SECTION_PYTHON, ""]
    lines.append(f"{len(notices.python)} entries.")
    lines.append("")
    lines.append("| Package | Version | License | Basis | Scope | Lockfile |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for r in notices.python:
        cells = (r.name, r.version, r.license, r.basis, r.scope, r.locks)
        lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    lines += ["", SECTION_NPM, ""]
    lines.append(f"{len(notices.npm)} entries, from the `license` field of `{NPM_LOCK}`.")
    lines.append("")
    lines.append("| Package | Version | License |")
    lines.append("| --- | --- | --- |")
    for r in notices.npm:
        lines.append(f"| {_cell(r.name)} | {_cell(r.version)} | {_cell(r.license)} |")
    lines += ["", SECTION_ASSETS, ""]
    lines.append(f"{len(notices.assets)} entries, registered by hand in `{ASSETS_TOML}`.")
    lines.append("")
    lines.append("| Path | Kind | Source | License |")
    lines.append("| --- | --- | --- | --- |")
    for r in notices.assets:
        lines.append(f"| `{_cell(r.path)}` | {_cell(r.kind)} | {_cell(r.source)} | {_cell(r.license)} |")
    lines.append("")
    return "\n".join(lines)


_SPLIT = re.compile(r"(?<!\\)\|")


def _cells(line: str) -> list[str]:
    inner = line.strip()[1:-1]
    return [c.strip().replace("\\|", "|") for c in _SPLIT.split(inner)]


def parse(text: str) -> Notices:
    """Read the tables back out of a rendered file (the denylist test uses this too)."""
    section = ""
    python: list[PythonRow] = []
    npm: list[NpmRow] = []
    assets: list[AssetRow] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if line.startswith("## "):
            section = line
            continue
        if not line.startswith("|") or line.startswith("| ---"):
            continue
        cells = _cells(line)
        if cells[0] in {"Package", "Path"}:
            continue
        if section == SECTION_PYTHON and len(cells) == 6:
            python.append(PythonRow(*cells))
        elif section == SECTION_NPM and len(cells) == 3:
            npm.append(NpmRow(*cells))
        elif section == SECTION_ASSETS and len(cells) == 4:
            assets.append(AssetRow(cells[0].strip("`"), cells[1], cells[2], cells[3]))
    return Notices(python=tuple(python), npm=tuple(npm), assets=tuple(assets))


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n")


def _force_utf8(stream: Any) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None, root: Path = REPO_ROOT) -> int:
    _force_utf8(sys.stdout)
    _force_utf8(sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="verify without writing; exit 1 when stale")
    parser.add_argument("--offline", action="store_true", help="generate without PyPI lookups")
    parser.add_argument("--refresh", action="store_true", help="generate ignoring the recorded licenses")
    args = parser.parse_args(argv)

    out = root / OUTPUT
    current = _normalize(out.read_text(encoding="utf-8")) if out.exists() else ""
    recorded = parse(current) if current else None

    if args.check:
        expected = render(build(root, recorded))
        if expected == current:
            sys.stdout.write(f"{OUTPUT} matches the lockfiles and {ASSETS_TOML}.\n")
            return 0
        diff = difflib.unified_diff(
            current.splitlines(), expected.splitlines(), f"{OUTPUT} (checked in)", f"{OUTPUT} (expected)", lineterm=""
        )
        sys.stdout.write("\n".join(list(diff)[:60]) + "\n")
        sys.stdout.write(f"\n{OUTPUT} is stale; run: uv run python scripts/gen_third_party_notices.py\n")
        return 1

    notices = build(root, None if args.refresh else recorded, remote=None if args.offline else _pypi_license)
    out.write_text(render(notices), encoding="utf-8", newline="\n")
    unknown = sum(r.license == UNKNOWN for r in (*notices.python, *notices.npm, *notices.assets))
    sys.stdout.write(
        f"generated {OUTPUT}: {len(notices.python)} python, {len(notices.npm)} npm, "
        f"{len(notices.assets)} assets, {unknown} with unknown license\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
