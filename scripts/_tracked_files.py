"""The file list a compliance gate checks: ``git ls-files`` in a checkout, the
sdist inventory in an unpacked sdist, an error anywhere else.

``git ls-files`` is used only when git's top level is exactly the requested root;
otherwise an sdist unpacked inside some checkout would be scanned as that checkout.
There is no filesystem walk: it cannot tell the release from local leftovers. An
unavailable or empty list raises, because a gate that checked nothing must not exit 0.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from _inventory import INVENTORY_NAME, listed_files


class NoFilesFoundError(RuntimeError):
    """Neither git nor an sdist inventory produced a file to check.

    Raised rather than returning ``[]`` so that "the gate could not see the tree"
    cannot be read as "the gate found nothing wrong".
    """


def git_tracked_files(root: Path) -> list[str] | None:
    """Repo-relative paths from ``git ls-files``, or ``None`` if git cannot answer for ``root``.

    ``None`` means "no git checkout rooted here": git is missing, ``root`` is not in a
    repository, or ``root`` is only a subdirectory of one. It is distinct from an empty
    list, which would mean git answered that the tree has no files. ``check=False``: a
    missing ``.git`` is an expected state, not a crash. The ``-z`` /
    ``core.quotepath=off`` pair keeps non-ASCII paths intact and unquoted.
    """
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            check=False,
        )
        if top.returncode != 0:
            return None
        # git prints the top level with forward slashes (also on Windows) and one
        # trailing newline, which is all that is removed: a directory name may end in
        # a space. Resolve both sides so symlinks (/tmp on macOS) and drive-letter case
        # do not cause a false mismatch.
        git_root = Path(top.stdout.decode("utf-8", errors="surrogateescape").removesuffix("\n")).resolve()
        if git_root != root.resolve():
            return None
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=off", "ls-files", "-z"],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # git not installed at all.
        return None
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]


def tracked_files(root: Path) -> list[str]:
    """The files a gate should check: git, else the sdist inventory, else refuse.

    Raises :exc:`NoFilesFoundError` if there is no source or it yields no file, so that
    a gate pointed at the wrong directory fails loudly instead of passing vacuously.
    """
    from_git = git_tracked_files(root)
    # ``is None`` rather than falsiness: git answering "this tree has no tracked
    # files" is a real answer about a real checkout, and it should raise below
    # rather than quietly fall through to the inventory of some other tree.
    if from_git is not None:
        source = "git ls-files"
        files = from_git
    elif (root / INVENTORY_NAME).is_file():
        source = INVENTORY_NAME
        files = listed_files(root)
    else:
        # The directory is not named: the gates print this message, and a directory name can
        # be an identifier. The caller knows which directory it passed.
        raise NoFilesFoundError(
            f"not a git checkout and no {INVENTORY_NAME}: refusing to guess the file list (checked the repo root)"
        )
    if not files:
        raise NoFilesFoundError(f"no files to check under the repo root ({source} came back empty)")
    return files
