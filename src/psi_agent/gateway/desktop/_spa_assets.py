"""SPA v2 asset location: put the frontend build in a stable AppData directory,
decoupled from the unpack directory.

**Why this layer is needed.** The installed build is a onefile package (PyInstaller
``--onefile`` / Nuitka ``--mode=app``), and ``spa-v2/dist`` is unpacked under
``%TEMP%\\_MEI*`` (or ``onefile_*``) at process startup. That directory is not held
under an exclusive process lock: Windows Storage Sense "delete temporary files",
third-party cleanup tools, antivirus, and even the updater swapping directories when a
process has not exited cleanly can all delete the HTML/JS inside it **while the process
is running**. And ``_routes._handle_spa_v2_index`` **reads from disk on every request**,
which produces the most confusing state of all: the process is alive, ``/defaults`` /
``/sessions`` / chat SSE all work, and only ``/spa-v2/index.html`` returns
``{"error": "SPA v2 index.html not found"}``.

**The approach.** At startup, copy dist to ``{appdata}/web/spa-v2/<index hash>/`` and
serve everything from that directory afterwards. The copy happens while the files are
still there; after that, whatever gets deleted in ``%TEMP%`` does not affect the
running process. The hash is taken over the built ``index.html`` contents (Vite changes
the hashed asset names referenced in index on every build), so a given version is
copied only once; the next startup only removes old versions that have "not been
touched for an hour" and are not the most recent one — see
:func:`_prune_stable_versions`.

**The fallback is deliberate.** If the copy fails (disk full / no permission), fall
back to serving the unpack directory directly: better to lose a layer of protection
than to stop the client from starting. A failure logs a WARNING and ``/health``'s
``spa_source`` reports ``bundle``, so support staff can see the protection is not in
effect.
"""

from __future__ import annotations

import hashlib
import html
import os
import shutil
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import version as package_version
from pathlib import Path

from loguru import logger

from psi_agent.i18n import DEFAULT_LANGUAGE, normalize_language, t

#: Location of the stable directory, relative to the AppData root.
_STABLE_REL = Path("web") / "spa-v2"

#: Prefix for the temporary directory used mid-copy. Crash leftovers are cleaned up on
#: the next startup.
_TMP_PREFIX = ".tmp-"


@dataclass(frozen=True, slots=True)
class SpaAssets:
    """The result of one resolution. ``source`` has four values, reported
    faithfully in the logs and by ``/health``."""

    root: str
    """The directory actually passed to ``add_static``; empty string when missing."""

    index_path: str
    """Absolute path of ``index.html``; empty string when missing."""

    source: str
    """``stable`` = the stable AppData copy; ``bundle`` = reading the unpack directory
    directly; ``unbuilt`` = a source checkout with no ``dist``; ``missing`` = neither
    a build nor a source ``index.html`` is present."""

    version: str
    """Frontend build version (first 16 hex digits of the ``index.html`` sha256); empty
    string when missing."""

    @property
    def ok(self) -> bool:
        return self.source != "missing" and bool(self.index_path)


def is_frozen() -> bool:
    """Whether the current process comes from a packaged build (PyInstaller / Nuitka /
    another onefile wrapper).

    PyInstaller sets ``sys.frozen``; Nuitka injects ``__compiled__`` into every
    **compiled** module; ``sys._MEIPASS`` is the fallback check. Any one of them being
    true means treat this as running frozen.

    Do not check this module's own ``globals()``: this module may be excluded, switched
    to loading from a data file, or only partially compiled, any of which would make
    the check unreliable. Check the package / main module instead -- they are either
    compiled as a whole or carry no marker at all.
    """
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        return True
    owner = sys.modules.get("psi_agent") or sys.modules.get("__main__")
    return "__compiled__" in vars(owner) if owner is not None else False


@lru_cache(maxsize=1)
def app_version() -> str:
    """Backend version for ``/health``; falls back to an environment variable or
    ``unknown`` when a frozen package has no dist-info."""
    try:
        return package_version("psi-agent")
    except Exception:
        return os.environ.get("PSI_AGENT_VERSION", "").strip() or "unknown"


def prepare_spa_v2_assets(package_dir: str, appdata: str) -> SpaAssets:
    """Locate / copy the SPA v2 assets. A synchronous function; callers should wrap it
    in ``to_thread``.

    *package_dir* is the ``spa-v2/`` package directory, not ``dist``. A source checkout
    with no ``dist/index.html`` returns ``source="unbuilt"`` and does not serve the
    package-root ``index.html`` (deliberate: that file references ``/src/main.tsx``, so the
    page is HTTP 200 while the script is 404). The browser gets a page that says how
    to build. An installed package and a ``dist/`` from ``npm run build`` are what
    gets served.

    When ``appdata`` is empty nothing is copied (tests and pure-REST callers have no
    persistence root) and the source directory is served directly.
    """
    package = Path(package_dir)
    source = package / "dist"
    source_index = source / "index.html"
    if not source_index.is_file():
        dev_index = package / "index.html"
        if dev_index.is_file() and not is_frozen():
            return SpaAssets(root="", index_path="", source="unbuilt", version="")
        return SpaAssets(root="", index_path="", source="missing", version="")

    version = _index_version(source_index)
    if not appdata:
        return SpaAssets(root=str(source), index_path=str(source_index), source="bundle", version=version)

    stable_root = Path(appdata) / _STABLE_REL / version
    stable_index = stable_root / "index.html"
    if stable_index.is_file():
        return SpaAssets(root=str(stable_root), index_path=str(stable_index), source="stable", version=version)

    try:
        _atomic_copy_tree(source, stable_root)
    except OSError as e:
        logger.warning(
            f"SPA v2: copying assets to the stable directory failed; serving the unpacked directory "
            f"(source={str(source)!r}, target={str(stable_root)!r}): {e!r}"
        )
        return SpaAssets(root=str(source), index_path=str(source_index), source="bundle", version=version)

    _prune_stable_versions(stable_root.parent, keep=stable_root.name)
    return SpaAssets(root=str(stable_root), index_path=str(stable_index), source="stable", version=version)


def _index_version(index_path: Path) -> str:
    """Use the built index contents as the version key.

    Vite writes hashed JS/CSS filenames into index, so this value changes on every
    build; repeated startups on the same build output hit the cache and do not copy
    again. Only index is hashed rather than the whole tree: hashing 7.5 MB file by file
    is pointless at startup, and index already is the identity of the build output.
    """
    return hashlib.sha256(index_path.read_bytes()).hexdigest()[:16]


def _atomic_copy_tree(source: Path, target: Path) -> None:
    """Copy into a sibling temporary directory, then rename once complete. A failure
    part-way through leaves no half-written ``target``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{_TMP_PREFIX}{target.name}-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        shutil.copytree(source, tmp)
        if target.exists():
            # Another process finished the same version first (there is an instance lock
            # per AppData, so this is not normally reachable).
            if (target / "index.html").is_file():
                shutil.rmtree(tmp, ignore_errors=True)
                return
            shutil.rmtree(target, ignore_errors=True)
        os.replace(tmp, target)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


#: Skip pruning a directory that was written to recently. This is a second safeguard
#: beyond ``AppDataInstanceLock``: if the lock fails, a second instance is started by
#: hand, or an old tab is still using a version, directories that were "created not
#: long ago" are not deleted.
_PRUNE_MIN_AGE_SEC = 3600.0
#: Besides the current version, keep the most recent old one. Across a version upgrade,
#: an old tab that is still open can still lazy-load its own chunks, so the page is not
#: broken for a user who has not refreshed.
_PRUNE_KEEP_PREVIOUS = 1


def _recent_mtime(path: Path) -> float:
    """The newer of the mtimes on the directory itself and on ``index.html``; treated as
    0 when unreadable (i.e. eligible for deletion)."""
    latest = 0.0
    for candidate in (path, path / "index.html"):
        try:
            latest = max(latest, candidate.stat().st_mtime)
        except OSError:
            continue
    return latest


def _prune_stable_versions(parent: Path, *, keep: str) -> None:
    """Clear out old versions and ``.tmp-*`` leftovers from a previous crash, while
    keeping the current version and the most recent old one.

    The decision to delete does **not** rest on ``AppDataInstanceLock`` alone: that
    invariant is "only one Gateway per AppData", and once it fails (two started by
    hand, a regression in the lock implementation) it would delete a directory another
    process is actively serving. Two local criteria are added on top: a directory
    written to within the last hour is not deleted, and the most recent old version is
    kept. The cost is occasionally keeping one extra directory; the benefit is that
    "deleted the version currently being served" can no longer happen.
    """
    try:
        children = [child for child in parent.iterdir() if child.is_dir()]
    except OSError:
        return

    now = time.time()
    versions: list[tuple[float, Path]] = []
    for child in children:
        if child.name == keep:
            continue
        mtime = _recent_mtime(child)
        if now - mtime < _PRUNE_MIN_AGE_SEC:
            logger.debug(f"SPA v2: skipping the recently used version directory {str(child)!r} (mtime={mtime:.0f})")
            continue
        if child.name.startswith(_TMP_PREFIX):
            # A copy site left over from a crash is never a usable version, so it does
            # not take part in "keep the most recent one".
            _remove_tree(child)
            continue
        versions.append((mtime, child))

    # Newest to oldest; the most recent old version stays, the rest are deleted.
    versions.sort(key=lambda item: item[0], reverse=True)
    for _mtime, child in versions[_PRUNE_KEEP_PREVIOUS:]:
        _remove_tree(child)


def _remove_tree(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError as e:
        logger.debug(f"SPA v2: failed to clean up the old version directory {str(path)!r}: {e!r}")


_FALLBACK_PAGE = """<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{app} · {title}</title>
<style>
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
         color: #e9f4ff; background: #0b2237; }}
  main {{ max-width: 600px; padding: 28px 30px; border-radius: 14px;
         background: rgba(12, 40, 64, 0.92); border: 1px solid rgba(143, 200, 255, 0.22); }}
  h1 {{ margin: 0 0 10px; font-size: 20px; }}
  p {{ margin: 8px 0 0; font-size: 14px; line-height: 1.7; color: #b9cfe4; }}
  pre {{ margin: 12px 0 0; padding: 12px 14px; border-radius: 8px; overflow: auto;
        background: rgba(0, 0, 0, 0.28); color: #e9f4ff; font-size: 13px; }}
  code {{ padding: 1px 5px; border-radius: 4px; background: rgba(255, 255, 255, 0.08); }}
</style>
</head>
<body>
<main>
  <h1>{title}</h1>
  <p>{body}</p>{extra}
</main>
</body>
</html>
"""


def _fallback_page(kind: str, language: str, app_name: str, extra: str = "") -> str:
    language = normalize_language(language)
    app = html.escape(app_name)
    return _FALLBACK_PAGE.format(
        lang=language,
        app=app,
        title=html.escape(t(f"spa.{kind}.title", language)),
        body=t(
            f"spa.{kind}.body",
            language,
            app=app,
            dist="<code>spa-v2/dist</code>",
            index="<code>spa-v2/index.html</code>",
        ),
        extra=extra,
    )


def unbuilt_spa_page(app_name: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Page shown when a source checkout has not run ``npm run build``.

    The package-root ``index.html`` is not returned: it references ``/src/main.tsx``,
    so the browser would get HTTP 200 for the page and 404 for the script.
    """
    commands = "cd src/psi_agent/gateway/desktop/spa-v2\nnpm ci\nnpm run build"
    return _fallback_page("unbuilt", language, app_name, f"\n  <pre>{commands}</pre>")


def missing_spa_page(app_name: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Page shown when ``index.html`` cannot be read, instead of a line of JSON.

    Rendered by the server because the frontend and its i18n are what failed to load.
    """
    return _fallback_page("missing", language, app_name)
