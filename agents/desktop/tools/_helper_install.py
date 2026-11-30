"""Private helper: install the pinned external Node helpers before first use.

The browser and canvas tools run third-party npm packages. Starting them with
``npx -y <package>@latest`` would download whatever the registry serves that day
and check nothing against an approved version.

So the approved versions live in ``tools/helpers/package.json`` with a
``package-lock.json`` that records each tarball's ``integrity`` hash. On first
use this module runs ``npm ci`` against that lockfile in a cache directory named
after the lockfile's own hash; npm refuses any tarball whose hash differs. The
tools then launch the installed binary directly. A changed lockfile gets a new
directory, so an old install is never reused for a new pin.

``--ignore-scripts``: none of the pinned packages need an install script
(checked when pinning). Playwright MCP drives the browser already on the
machine over CDP, so it needs no browser download either.

An operator override (``BROWSER_MCP_PACKAGE`` / ``CANVAS_MCP_PACKAGE``) bypasses
all of this and falls back to ``npx -y <value>``, with a warning that the
download is not verified.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import suppress
from pathlib import Path

import platformdirs
from _helper_env import helper_env
from loguru import logger

_IS_WINDOWS = sys.platform == "win32"
HELPERS_SRC = Path(__file__).resolve().parent / "helpers"
_INSTALL_TIMEOUT = float(os.environ.get("HELPER_INSTALL_TIMEOUT", "600"))

_lock = threading.Lock()


class HelperInstallError(RuntimeError):
    """Raised when the pinned helpers cannot be installed."""


def lock_digest(src: Path = HELPERS_SRC) -> str:
    """Short hash of the lockfile; names the install directory."""
    return hashlib.sha256((src / "package-lock.json").read_bytes()).hexdigest()[:16]


def install_root() -> Path:
    override = os.environ.get("HELPER_INSTALL_DIR", "").strip()
    if override:
        return Path(override)
    return Path(platformdirs.user_cache_dir("psi-agent")) / "helpers"


def install_dir(src: Path = HELPERS_SRC, root: Path | None = None) -> Path:
    return (install_root() if root is None else root) / lock_digest(src)


def _find_npm() -> str:
    for name in ("npm", "npm.cmd", "npm.exe"):
        found = shutil.which(name)
        if found:
            return found
    raise HelperInstallError(
        "npm (Node.js) not found on PATH. The browser and canvas tools require Node.js; "
        "install it or ensure npm is reachable, then reload tools."
    )


def _bin(directory: Path, name: str) -> Path:
    return directory / "node_modules" / ".bin" / (f"{name}.cmd" if _IS_WINDOWS else name)


_STAMP_NAME = ".psi-helper-stamp.json"


def _bin_identity(path: Path) -> dict[str, object]:
    data = path.read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _stamp_for(directory: Path, bins: tuple[str, ...], src: Path) -> dict[str, object]:
    return {
        "lock": lock_digest(src),
        "bins": {name: _bin_identity(_bin(directory, name)) for name in bins},
    }


def _read_stamp(directory: Path) -> dict[str, object] | None:
    try:
        data = json.loads((directory / _STAMP_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_stamp(directory: Path, bins: tuple[str, ...], src: Path) -> None:
    payload = json.dumps(_stamp_for(directory, bins, src), ensure_ascii=False, sort_keys=True)
    (directory / _STAMP_NAME).write_text(payload, encoding="utf-8")


def _is_complete(directory: Path, bins: tuple[str, ...], src: Path = HELPERS_SRC) -> bool:
    """A same-name file without this install's stamp is not this package."""
    if not all(_bin(directory, name).is_file() for name in bins):
        return False
    return _read_stamp(directory) == _stamp_for(directory, bins, src)


# Recovery precondition shared by both ``npm ci`` failure messages: the first install
# downloads the pinned packages, so it only works while the machine is online.
_NEEDS_NETWORK = "The first install downloads the pinned packages, so connect to the internet and reload tools."


def _run_npm_ci(npm: str, directory: Path) -> None:
    cmd = [npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund"]
    logger.info(f"Installing pinned helpers into {directory}")
    try:
        result = subprocess.run(
            cmd,
            cwd=directory,
            env=helper_env(),
            capture_output=True,
            text=True,
            timeout=_INSTALL_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HelperInstallError(f"npm ci failed to run: {exc}. {_NEEDS_NETWORK}") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "")[-2000:]
        raise HelperInstallError(f"npm ci exited with {result.returncode}. {_NEEDS_NETWORK}\n{tail}")


def _recover_interrupted_swap(target: Path, bins: tuple[str, ...], src: Path) -> None:
    """Put the live path back after a crash between the two renames of a swap.

    The swap moves the old install to ``<name>.old.<id>`` and then renames the staged copy
    onto ``target``. A crash in between leaves ``target`` absent. Prefer a staged copy whose
    stamp verifies for *bins* (the finished new install), otherwise restore the backup, so
    the previous install is never stranded under a name nothing looks at. A no-op while
    ``target`` exists.
    """
    if target.exists():
        return
    prefix = f"{target.name}."
    try:
        siblings = [entry for entry in target.parent.iterdir() if entry.name.startswith(prefix) and entry.is_dir()]
    except OSError:
        return
    backups = [entry for entry in siblings if entry.name.startswith(f"{prefix}old.")]
    staged = [entry for entry in siblings if entry not in backups]
    # Newest first, so the most recent interrupted swap wins.
    ordered = [
        *sorted((e for e in staged if _is_complete(e, bins, src)), key=lambda e: e.stat().st_mtime, reverse=True),
        *sorted((e for e in backups if _is_complete(e, bins, src)), key=lambda e: e.stat().st_mtime, reverse=True),
        *sorted((e for e in backups if not _is_complete(e, bins, src)), key=lambda e: e.stat().st_mtime, reverse=True),
    ]
    for candidate in ordered:
        try:
            candidate.rename(target)
        except OSError as exc:
            logger.warning(f"Could not recover {candidate} into {target}: {exc!r}")
            continue
        logger.warning(f"Recovered an interrupted install swap: {candidate.name} is live again at {target}")
        if candidate in staged:
            # The finished new copy is live, so the aside copies of the old one are leftovers.
            for backup in backups:
                with suppress(OSError):
                    shutil.rmtree(backup)
        return


def ensure_installed(bins: tuple[str, ...], *, src: Path = HELPERS_SRC, root: Path | None = None) -> Path:
    """Install the pinned helpers if needed; return the install directory.

    Installs into a temporary sibling first and renames it into place, so a
    half-finished install is never mistaken for a complete one. When another
    process wins the rename, its complete install is used as is.
    """
    target = install_dir(src, root)
    if _is_complete(target, bins, src):
        return target
    with _lock:
        if _is_complete(target, bins, src):
            return target
        # Before npm is even looked for: a recovered copy may already be what was asked for.
        target.parent.mkdir(parents=True, exist_ok=True)
        _recover_interrupted_swap(target, bins, src)
        if _is_complete(target, bins, src):
            return target
        npm = _find_npm()
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f"{target.name}.", dir=target.parent))
        try:
            for name in ("package.json", "package-lock.json"):
                shutil.copyfile(src / name, staging / name)
            _run_npm_ci(npm, staging)
            if not all(_bin(staging, name).is_file() for name in bins):
                raise HelperInstallError(f"npm ci finished but {bins} are missing under {staging}")
            _write_stamp(staging, bins, src)
            # An existing directory that only shares the executable name is not
            # this install, and a rename onto a nonempty directory fails. Move it
            # aside instead of deleting it: it may be another tool's valid
            # install, and an interrupted swap must not lose it. It is removed only
            # after the new copy is in place, and put back if the swap fails. A
            # complete tree is left for the loser of a rename race to adopt.
            backup: Path | None = None
            if target.exists() and not _is_complete(target, bins, src):
                backup = target.parent / f"{target.name}.old.{uuid.uuid4().hex}"
                target.rename(backup)
            try:
                staging.rename(target)
            except OSError:
                if backup is not None and not target.exists():
                    # ``os.replace`` onto the now-absent target: restoring the old copy.
                    os.replace(backup, target)
                    logger.warning(f"Install swap into {target} failed; the previous copy was restored")
                if not _is_complete(target, bins, src):
                    raise
                logger.debug(f"Another process installed {target} first; using it")
            if backup is not None and backup.exists() and target.exists():
                with suppress(OSError):
                    shutil.rmtree(backup)
        finally:
            if staging.exists():
                with suppress(OSError):
                    shutil.rmtree(staging)
    logger.info(f"Pinned helpers ready at {target}")
    return target


def helper_command(bin_name: str, override_env: str) -> list[str]:
    """Return the argv prefix that launches helper *bin_name*.

    With ``override_env`` set, returns ``[npx, "-y", <value>]`` and warns that the
    download is not verified. Otherwise returns the installed, pinned binary.
    """
    override = os.environ.get(override_env, "").strip()
    if override:
        logger.warning(f"helper override: {override_env}={override}, integrity not verified")
        for name in ("npx", "npx.cmd", "npx.exe"):
            found = shutil.which(name)
            if found:
                return [found, "-y", override]
        raise HelperInstallError(
            "npx (Node.js) not found on PATH. The browser and canvas tools require Node.js; "
            "install it or ensure npx is reachable, then reload tools."
        )
    directory = ensure_installed((bin_name,))
    return [str(_bin(directory, bin_name))]
