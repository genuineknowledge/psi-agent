"""Gate the desktop SPA's SheetJS (`xlsx`) dependency on a patched build.

`xlsx` before 0.20.2 carries CVE-2023-30533 (prototype pollution when reading a
crafted file) and CVE-2024-22363 (ReDoS). SheetJS stopped publishing to npm at
0.18.5, so `npm install xlsx` or a Dependabot bump lands on a vulnerable
version. Patched builds come only from cdn.sheetjs.com. These tests fail if the
dependency drifts back to the npm registry or below the patched version.

Reads package.json and package-lock.json only; no Node needed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SPA_ROOT = REPO_ROOT / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2"
CDN_PREFIX = "https://cdn.sheetjs.com/"
PATCHED = (0, 20, 2)


def _load(name: str) -> dict[str, Any]:
    data = json.loads((SPA_ROOT / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("-", maxsplit=1)[0].split("."))


def assert_locked_xlsx_is_patched(lock: dict[str, Any]) -> None:
    entry = lock["packages"]["node_modules/xlsx"]
    assert _version(entry["version"]) >= PATCHED, f"xlsx {entry['version']} is below the patched {PATCHED}"
    assert entry["resolved"].startswith(CDN_PREFIX), f"xlsx resolves from {entry['resolved']}, not {CDN_PREFIX}"
    assert entry.get("integrity", "").startswith("sha512-"), "xlsx has no sha512 integrity in the lockfile"


def test_lockfile_pins_patched_xlsx_from_cdn() -> None:
    assert_locked_xlsx_is_patched(_load("package-lock.json"))


def test_package_json_points_at_cdn_tarball() -> None:
    spec = _load("package.json")["dependencies"]["xlsx"]
    assert spec.startswith(CDN_PREFIX), f"package.json asks for xlsx {spec!r}; npm only has vulnerable builds"


def test_pin_check_rejects_npm_registry_build() -> None:
    # Reverse control: the last version on npm must fail the check above.
    lock = _load("package-lock.json")
    lock["packages"]["node_modules/xlsx"] = {
        "version": "0.18.5",
        "resolved": "https://registry.npmjs.org/xlsx/-/xlsx-0.18.5.tgz",
        "integrity": "sha512-dmg3LCjBPHZnQp5/F/+nnTa+miPJxUXB6vtk42YjBBKayDNagxGEeIdWApkYPOf3Z3pm3k62Knjzp7lMeTEtFQ==",
    }
    with pytest.raises(AssertionError):
        assert_locked_xlsx_is_patched(lock)


# Minimum patched versions for advisories that `npm audit --omit=dev` reported
# against the SPA. echarts and uuid come in through pptx-preview, whose
# own ranges (^5.5.1, ^10.0.0) cannot reach a patched release, so package.json
# overrides them; pptx-preview only calls echarts.init and uuid.v4, both unchanged
# across those majors (a chart slide was rendered with each version and matched).
PATCHED_MINIMUMS: dict[str, tuple[int, ...]] = {
    "node_modules/echarts": (6, 1, 0),  # GHSA-fgmj-fm8m-jvvx, XSS
    "node_modules/uuid": (11, 1, 1),  # GHSA-w5hq-g745-h8pq
    "node_modules/katex": (0, 19, 0),  # GHSA-238p-pmpm-9mq7
}


def assert_locked_at_least(lock: dict[str, Any], minimums: dict[str, tuple[int, ...]]) -> None:
    packages = lock["packages"]
    for name, minimum in minimums.items():
        assert name in packages, f"{name} is no longer in the lockfile; drop it from PATCHED_MINIMUMS"
        assert _version(packages[name]["version"]) >= minimum, f"{name} {packages[name]['version']} < {minimum}"


def test_advisory_fixes_stay_in_the_lockfile() -> None:
    assert_locked_at_least(_load("package-lock.json"), PATCHED_MINIMUMS)


def test_overrides_reach_pptx_previews_dependencies() -> None:
    overrides = _load("package.json").get("overrides", {}).get("pptx-preview", {})
    assert set(overrides) == {"echarts", "uuid"}


def test_minimum_check_rejects_the_old_versions() -> None:
    # Reverse control: the versions npm audit flagged must fail the check.
    lock = _load("package-lock.json")
    lock["packages"]["node_modules/echarts"] = {"version": "5.6.0"}
    with pytest.raises(AssertionError):
        assert_locked_at_least(lock, PATCHED_MINIMUMS)
