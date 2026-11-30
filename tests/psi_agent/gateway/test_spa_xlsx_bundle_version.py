"""The SheetJS version inside the built SPA must be the one the lockfile resolves.

``tests/deploy/test_spa_dependency_pins.py`` pins ``package-lock.json``; this test
closes the other half: what ``npm run build`` actually bundled. It starts from the
build's ``index.html``, follows the chunk references (entry script, preloads, static
and dynamic ``import``) and finds the SheetJS chunk the app really loads. Node then
imports that chunk and reads the ``version`` it exports, the same value the SPA sees
at run time. A leftover ``xlsx-*.js`` in ``dist/assets`` that nothing references is
ignored, so a stale file can neither pass nor fail the check.

Reading the exported value through Node matters: the minified chunk also declares the
versions of the libraries SheetJS inlines (CFB 1.2.x), so a text match on
``.version=`` can pick the wrong one.

The artifact test needs a built SPA and ``node``; the reverse controls build their own
tiny ``dist`` under ``tmp_path`` and need only ``node``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import deque
from pathlib import Path

import pytest

from psi_agent.gateway.desktop import _routes as desktop_routes

SPA_ROOT = Path(desktop_routes.__file__).parent / "spa-v2"
DIST = SPA_ROOT / "dist"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to read the chunk's export")

# ``index.html`` references (``src``/``href``) and chunk-to-chunk references
# (``import(`./x.js`)``, ``from"./x.js"``, and ``assets/x.js`` entries of a preload map).
_HTML_REF = re.compile(r"""(?:src|href)\s*=\s*["'][^"']*?([\w.\-]+\.js)["']""")
_CHUNK_REF = re.compile(r"""[`"'](?:\./|(?:[\w./\-]*/)?assets/)([\w.\-]+\.js)[`"']""")
# Present in the SheetJS entry module only; used to tell its chunk from the others.
_SHEETJS_MARKER = "parse_xlscfb"


def locked_xlsx_version() -> str:
    lock = json.loads((SPA_ROOT / "package-lock.json").read_text(encoding="utf-8"))
    return str(lock["packages"]["node_modules/xlsx"]["version"])


def referenced_chunks(dist: Path) -> list[Path]:
    """Chunks reachable from ``dist/index.html``, in discovery order."""
    assets = dist / "assets"
    html = (dist / "index.html").read_text(encoding="utf-8")
    queue = deque(_HTML_REF.findall(html))
    seen: dict[str, Path] = {}
    while queue:
        name = queue.popleft()
        path = assets / name
        if name in seen or not path.is_file():
            continue
        seen[name] = path
        queue.extend(_CHUNK_REF.findall(path.read_text(encoding="utf-8")))
    return list(seen.values())


def exported_version(chunk: Path) -> str:
    """Import *chunk* in Node and return the ``version`` it exports."""
    script = "import(process.argv[1]).then(m => process.stdout.write(String(m.version)))"
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script, chunk.resolve().as_uri()],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, f"node could not import {chunk.name}: {done.stderr.strip()}"
    return done.stdout.strip()


def bundled_xlsx_versions(dist: Path) -> dict[str, str]:
    """``{chunk name: exported version}`` for each SheetJS chunk the build references."""
    return {
        chunk.name: exported_version(chunk)
        for chunk in referenced_chunks(dist)
        if _SHEETJS_MARKER in chunk.read_text(encoding="utf-8")
    }


def assert_bundle_has_locked_xlsx(versions: dict[str, str], locked: str) -> None:
    assert versions, "no SheetJS chunk is reachable from index.html"
    assert set(versions.values()) == {locked}, f"the build loads {versions}, the lockfile resolves xlsx {locked}"


@needs_node
@pytest.mark.skipif(not (DIST / "index.html").is_file(), reason="the SPA is not built; run `npm ci && npm run build`")
def test_built_xlsx_chunk_matches_the_locked_version() -> None:
    assert_bundle_has_locked_xlsx(bundled_xlsx_versions(DIST), locked_xlsx_version())


def _fake_dist(root: Path, *, referenced: str, leftover: str) -> Path:
    """An ``index.html`` -> entry -> dynamic import chain, plus one unreferenced chunk."""

    def chunk(version: str) -> str:
        return f"var e={{}};e.version=`{version}`;var v=e.version,p=1;export{{v as version,p as parse_xlscfb}};"

    assets = root / "assets"
    assets.mkdir(parents=True)
    # The chunks are ES modules. Node before 22.7 treats a bare ``.js`` as CommonJS unless the
    # nearest package.json says otherwise (the real ``dist`` inherits it from ``spa-v2/package.json``).
    (root / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    (root / "index.html").write_text(
        '<script type="module" src="/spa-v2/assets/index-A.js"></script>', encoding="utf-8"
    )
    (assets / "index-A.js").write_text("const load=()=>import(`./xlsx-REF.js`);export{load};", encoding="utf-8")
    (assets / "xlsx-REF.js").write_text(chunk(referenced), encoding="utf-8")
    (assets / "xlsx-LEFT.js").write_text(chunk(leftover), encoding="utf-8")
    return root


@needs_node
def test_a_stale_leftover_chunk_does_not_hide_a_wrong_referenced_one(tmp_path: Path) -> None:
    # Reverse control: the right version sits in an unreferenced chunk, the wrong one is loaded.
    dist = _fake_dist(tmp_path, referenced="0.18.5", leftover=locked_xlsx_version())
    assert bundled_xlsx_versions(dist) == {"xlsx-REF.js": "0.18.5"}
    with pytest.raises(AssertionError, match=r"0\.18\.5"):
        assert_bundle_has_locked_xlsx(bundled_xlsx_versions(dist), locked_xlsx_version())


@needs_node
def test_an_unreferenced_wrong_chunk_is_ignored(tmp_path: Path) -> None:
    # The mirror case: a wrong leftover must not fail a build whose loaded chunk is right.
    dist = _fake_dist(tmp_path, referenced=locked_xlsx_version(), leftover="0.18.5")
    assert_bundle_has_locked_xlsx(bundled_xlsx_versions(dist), locked_xlsx_version())


@needs_node
def test_a_build_that_never_references_a_sheetjs_chunk_fails(tmp_path: Path) -> None:
    dist = _fake_dist(tmp_path, referenced=locked_xlsx_version(), leftover=locked_xlsx_version())
    (dist / "assets" / "index-A.js").write_text("export{};", encoding="utf-8")
    with pytest.raises(AssertionError, match="no SheetJS chunk"):
        assert_bundle_has_locked_xlsx(bundled_xlsx_versions(dist), locked_xlsx_version())
