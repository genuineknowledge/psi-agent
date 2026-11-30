"""scripts/_tracked_files.py: where the file list of a compliance gate comes from.

Order: ``git ls-files`` when git's repository root is the requested root, else the
sdist inventory, else an error. It never walks the filesystem: a walk sees ignored
generated files (a test snapshot, a ``.venv``) that no release contains.
"""

from __future__ import annotations

import hashlib
import importlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
tf = importlib.import_module("_tracked_files")
inventory = importlib.import_module("_inventory")

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

FILES = {"a.md": b"alpha\n", "docs/b.md": b"beta\n"}


def _write_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)


def _write_inventory(root: Path, files: dict[str, bytes]) -> None:
    entries = ((rel, hashlib.sha256(data).hexdigest()) for rel, data in files.items())
    (root / inventory.INVENTORY_NAME).write_bytes(inventory.render_inventory(entries))


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_repo(root: Path, files: dict[str, bytes]) -> None:
    _write_tree(root, files)
    _git(root, "init", "-q")
    _git(root, "add", "--", *files)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")


@needs_git
def test_git_root_mismatch_is_not_trusted(tmp_path: Path) -> None:
    """A directory inside someone else's repository is not that repository.

    ``git ls-files`` run in a subdirectory answers for the *outer* repository's
    files below it, so an unpacked sdist placed inside any checkout would be scanned
    as the checkout. Only a git top level equal to the requested root counts.
    """
    outer = tmp_path / "outer"
    _init_repo(outer, {"outer-only.md": b"outer\n", "inner/tracked-by-outer.md": b"x\n"})
    inner = outer / "inner"
    with pytest.raises(tf.NoFilesFoundError):
        tf.tracked_files(inner)
    # With an inventory the inner tree is read from it, not from the outer repository.
    _write_tree(inner, FILES)
    _write_inventory(inner, FILES)
    assert tf.tracked_files(inner) == sorted(FILES)


@needs_git
@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not keep a trailing space in a directory name")
def test_git_top_level_is_compared_without_stripping_the_path(tmp_path: Path) -> None:
    """Only git's trailing newline is removed: a directory name may end in a space."""
    root = tmp_path / "repo "
    root.mkdir()
    _init_repo(root, FILES)
    assert sorted(tf.tracked_files(root)) == sorted(FILES)


@needs_git
def test_git_is_used_when_root_is_the_repository_top_level(tmp_path: Path) -> None:
    _init_repo(tmp_path, FILES)
    (tmp_path / "untracked.md").write_bytes(b"not tracked\n")
    assert sorted(tf.tracked_files(tmp_path)) == sorted(FILES)


@needs_git
def test_git_wins_over_a_stale_inventory(tmp_path: Path) -> None:
    _init_repo(tmp_path, FILES)
    (tmp_path / inventory.INVENTORY_NAME).write_bytes(b"garbage\n")
    assert sorted(tf.tracked_files(tmp_path)) == sorted(FILES)


def test_inventory_is_used_without_git(tmp_path: Path) -> None:
    _write_tree(tmp_path, FILES)
    _write_inventory(tmp_path, FILES)
    assert tf.tracked_files(tmp_path) == sorted(FILES)


def test_extra_generated_files_are_ignored_without_git(tmp_path: Path) -> None:
    _write_tree(tmp_path, FILES)
    _write_inventory(tmp_path, FILES)
    _write_tree(
        tmp_path,
        {".skills_prompt_snapshot.json": b"{}", "docs/.skills_prompt_snapshot.json": b"{}", ".venv/lib/x.py": b""},
    )
    got = tf.tracked_files(tmp_path)
    assert got == sorted(FILES)
    assert not any("snapshot" in p or p.startswith(".venv") for p in got)


def test_neither_git_nor_inventory_refuses(tmp_path: Path) -> None:
    _write_tree(tmp_path, FILES)
    with pytest.raises(tf.NoFilesFoundError, match="refusing to guess the file list"):
        tf.tracked_files(tmp_path)


def test_a_changed_listed_file_is_an_error_without_git(tmp_path: Path) -> None:
    _write_tree(tmp_path, FILES)
    _write_inventory(tmp_path, FILES)
    (tmp_path / "a.md").write_bytes(b"tampered\n")
    with pytest.raises(inventory.InventoryError, match=r"changed: line 1 \("):
        tf.tracked_files(tmp_path)


def test_the_filesystem_walk_is_gone() -> None:
    assert not hasattr(tf, "walked_files")


def test_the_no_file_list_errors_name_no_directory(tmp_path: Path) -> None:
    """The message is printed by the gates; the directory name can be an identifier."""
    root = tmp_path / "leak-canary-7f3a"
    root.mkdir()
    with pytest.raises(tf.NoFilesFoundError) as no_source:
        tf.tracked_files(root)
    assert "leak-canary-7f3a" not in str(no_source.value) and str(tmp_path) not in str(no_source.value)
    assert "repo root" in str(no_source.value)
    (root / inventory.INVENTORY_NAME).write_bytes(b"")
    with pytest.raises(tf.NoFilesFoundError) as empty:
        tf.tracked_files(root)
    assert "leak-canary-7f3a" not in str(empty.value) and str(tmp_path) not in str(empty.value)
    assert "no files to check" in str(empty.value)
