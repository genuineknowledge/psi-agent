from __future__ import annotations

import hashlib
import os
import sys
import time
from pathlib import Path

import pytest

from psi_agent.gateway.desktop import _spa_assets
from psi_agent.gateway.desktop._spa_assets import (
    app_version,
    is_frozen,
    missing_spa_page,
    prepare_spa_v2_assets,
    unbuilt_spa_page,
)


def _write_dist(root: Path, index: str = "<html>v1</html>") -> Path:
    """Build a ``spa-v2/`` package dir with a ``dist/``; returns the package dir."""
    package = root / "spa-v2"
    dist = package / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(index, encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    return package


def _age(path: Path, seconds: float = 7200.0) -> None:
    """Push a file/dir's mtime into the past so the prune age guard stops protecting it."""
    ts = time.time() - seconds
    os.utime(path, (ts, ts))


def _make_version_dir(parent: Path, name: str, *, age_sec: float) -> Path:
    target = parent / name
    target.mkdir(parents=True)
    (target / "index.html").write_text("old", encoding="utf-8")
    _age(target / "index.html", age_sec)
    _age(target, age_sec)
    return target


def test_missing_source_is_reported_not_raised(tmp_path: Path) -> None:
    assets = prepare_spa_v2_assets(str(tmp_path / "nope"), str(tmp_path / "appdata"))
    assert assets.source == "missing"
    assert assets.ok is False
    assert assets.index_path == ""
    assert not (tmp_path / "appdata" / "web").exists()


def test_without_appdata_serves_bundle_directly(tmp_path: Path) -> None:
    package = _write_dist(tmp_path)
    assets = prepare_spa_v2_assets(str(package), "")
    assert assets.source == "bundle"
    assert assets.ok is True
    assert assets.root == str(package / "dist")
    assert assets.version == hashlib.sha256(b"<html>v1</html>").hexdigest()[:16]


def test_source_index_is_not_served_when_dist_is_missing(tmp_path: Path) -> None:
    """In a source checkout without ``npm run build``, the package-root index.html is not served as the page.

    That file references ``/src/main.tsx``; serving it makes the home page 200 and its script 404.
    """
    package = tmp_path / "spa-v2"
    package.mkdir()
    (package / "index.html").write_text('<script src="/src/main.tsx"></script>', encoding="utf-8")

    assets = prepare_spa_v2_assets(str(package), str(tmp_path / "appdata"))
    assert assets.source == "unbuilt"
    assert assets.ok is False
    assert assets.root == ""
    assert assets.index_path == ""
    page = unbuilt_spa_page("App")
    assert "npm run build" in page
    assert "/src/main.tsx" not in page
    assert not (tmp_path / "appdata" / "web").exists(), "unbuilt checkout must not copy"


def test_copies_once_then_reuses_the_stable_copy(tmp_path: Path) -> None:
    package = _write_dist(tmp_path)
    appdata = tmp_path / "appdata"
    first = prepare_spa_v2_assets(str(package), str(appdata))
    stable = Path(first.root)
    assert first.source == "stable"
    assert (stable / "index.html").is_file()
    assert (stable / "assets" / "app.js").is_file()

    marker = stable / "marker"
    marker.write_text("keep", encoding="utf-8")
    second = prepare_spa_v2_assets(str(package), str(appdata))
    assert second.source == "stable"
    assert second.root == first.root
    assert marker.is_file(), "same build must not be copied again"


def test_new_build_gets_a_new_dir_and_keeps_the_previous_version(tmp_path: Path) -> None:
    package = _write_dist(tmp_path)
    appdata = tmp_path / "appdata"
    first = prepare_spa_v2_assets(str(package), str(appdata))
    _age(Path(first.root) / "index.html")
    _age(Path(first.root))

    (package / "dist" / "index.html").write_text("<html>v2</html>", encoding="utf-8")
    second = prepare_spa_v2_assets(str(package), str(appdata))
    assert second.version != first.version
    assert Path(first.root).exists(), "one upgrade keeps the previous build for open tabs"

    _age(Path(second.root) / "index.html")
    _age(Path(second.root))
    (package / "dist" / "index.html").write_text("<html>v3</html>", encoding="utf-8")
    third = prepare_spa_v2_assets(str(package), str(appdata))

    assert third.version not in {first.version, second.version}
    assert Path(second.root).exists(), "the most recent old version survives"
    assert not Path(first.root).exists(), "older versions are pruned"
    assert (Path(third.root) / "index.html").is_file()


def test_prunes_stale_tmp_dirs_and_old_versions(tmp_path: Path) -> None:
    package = _write_dist(tmp_path)
    parent = tmp_path / "appdata" / "web" / "spa-v2"
    stale_tmp = _make_version_dir(parent, ".tmp-old-123", age_sec=7200)
    older = _make_version_dir(parent, "older", age_sec=10800)
    newer = _make_version_dir(parent, "newer", age_sec=7200)

    assets = prepare_spa_v2_assets(str(package), str(tmp_path / "appdata"))
    assert assets.source == "stable"
    assert not stale_tmp.exists(), "crash leftovers are never a usable version"
    assert not older.exists()
    assert newer.exists(), "the most recent old version is kept"


def test_prune_keeps_the_most_recent_old_version(tmp_path: Path) -> None:
    """A stale tab left open across an upgrade can still lazy-load its chunks: the most recent old version is kept."""
    package = _write_dist(tmp_path)
    parent = tmp_path / "appdata" / "web" / "spa-v2"
    older = _make_version_dir(parent, "older", age_sec=10800)
    newer = _make_version_dir(parent, "newer", age_sec=7200)

    prepare_spa_v2_assets(str(package), str(tmp_path / "appdata"))

    assert not older.exists()
    assert newer.exists(), "the most recent old version must survive one upgrade"


def test_prune_skips_recently_touched_dirs(tmp_path: Path) -> None:
    """Deletion does not rely on the instance lock alone: directories written within the last hour are never deleted."""
    package = _write_dist(tmp_path)
    parent = tmp_path / "appdata" / "web" / "spa-v2"
    fresh = _make_version_dir(parent, "fresh", age_sec=0)

    prepare_spa_v2_assets(str(package), str(tmp_path / "appdata"))

    assert fresh.exists(), "a directory written moments ago may belong to another instance"


def test_copy_failure_falls_back_to_the_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a full disk or without permission, lose a layer of protection rather than stop the client from starting."""
    package = _write_dist(tmp_path)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(_spa_assets.shutil, "copytree", _boom)
    assets = prepare_spa_v2_assets(str(package), str(tmp_path / "appdata"))

    assert assets.source == "bundle"
    assert assets.ok is True
    assert assets.root == str(package / "dist")
    stable_parent = tmp_path / "appdata" / "web" / "spa-v2"
    assert not stable_parent.exists() or not list(stable_parent.iterdir()), "no half-copied dir may be left"


@pytest.mark.parametrize(
    ("language", "title"),
    [("zh-CN", "前端资源缺失"), ("zh-TW", "前端資源缺失"), ("en-US", "Frontend assets missing")],
)
def test_fallback_pages_render_in_the_app_language(language: str, title: str) -> None:
    page = missing_spa_page("Acme Desk", language)
    assert page.lstrip().startswith("<!doctype html>")
    assert f'<html lang="{language}">' in page
    assert f"<h1>{title}</h1>" in page
    assert "{" not in page.split("</style>")[1]
    assert "Acme Desk" in page
    unbuilt = unbuilt_spa_page("Acme Desk", language)
    assert "npm run build" in unbuilt
    assert "<code>spa-v2/dist</code>" in unbuilt


def test_tests_run_unfrozen_and_version_is_available() -> None:
    assert is_frozen() is False
    assert app_version()


def test_frozen_detection_reads_nuitka_marker_from_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """``__compiled__`` is injected by Nuitka into compiled modules; it must be detected even when this module is
    excluded.
    """
    package = sys.modules["psi_agent"]
    monkeypatch.setattr(package, "__compiled__", object(), raising=False)
    assert is_frozen() is True
