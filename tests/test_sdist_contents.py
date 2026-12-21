"""The built source archive ships only the tree's tracked files.

These tests build the real sdist with the same command the publish job uses
(``uv build --sdist --build-constraint packaging/build-constraints.txt``) and look
at its member list. Hatch walks the directory and packs every file no ignore rule
names, so the guarantee comes from the build hook keeping only tracked files, and
only the member list of a real build can show it holds.

``built_sdist`` is shared: other tests that need the real archive request it, so
the build runs once per session.

Decision (fixture shape): the fixture is a plain sync function that drives
``anyio.run_process`` through ``anyio.run``. A session-scoped *async* fixture would
need a session-scoped ``anyio_backend`` for the whole suite, while the repo's async
fixtures are module-scoped or per-file. A sync fixture is not in an async context
at setup time, so ``anyio.run`` is legal there.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable
from email.parser import BytesHeaderParser
from pathlib import Path

import anyio
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# ``scripts/`` is not a package: the checks import each other by bare name.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
inventory = importlib.import_module("_inventory")
report = importlib.import_module("_report")
BUILD_CONSTRAINTS = REPO_ROOT / "packaging" / "build-constraints.txt"

# Members that are not tracked files: written by the build itself, or the built SPA
# (a configured hatch artifact).
BUILD_OUTPUT = ("PKG-INFO", "SDIST-INVENTORY.txt")
SPA_DIST = "src/psi_agent/gateway/desktop/spa-v2/dist/"


async def _run_uv_build(source: Path, out_dir: Path, env: dict[str, str] | None) -> None:
    result = await anyio.run_process(
        [
            "uv",
            "build",
            "--sdist",
            "--build-constraint",
            str(BUILD_CONSTRAINTS),
            "--out-dir",
            str(out_dir),
            str(source),
        ],
        env=env,
        check=False,
    )
    assert result.returncode == 0, (
        f"uv build failed ({result.returncode}):\n"
        f"{result.stdout.decode(errors='replace')}\n{result.stderr.decode(errors='replace')}"
    )


def _build_sdist(source: Path, out_dir: Path, env: dict[str, str] | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    anyio.run(_run_uv_build, source, out_dir, env)
    tarballs = sorted(out_dir.glob("*.tar.gz"))
    assert len(tarballs) == 1, f"expected exactly one sdist in {out_dir}, got {tarballs}"
    return tarballs[0]


def _members(tarball: Path) -> list[str]:
    """Member paths with the top-level ``psi_agent-<ver>/`` directory removed."""
    with tarfile.open(tarball) as tf:
        names = tf.getnames()
    stripped = [name.partition("/")[2] for name in names]
    return [name for name in stripped if name]


@pytest.fixture(scope="session")
def built_sdist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The real sdist of the current working tree, built once per session."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed; cannot build the sdist")
    return _build_sdist(REPO_ROOT, tmp_path_factory.mktemp("sdist"))


def _git_ls_files(root: Path) -> set[str]:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "ls-files", "-z"], cwd=root, capture_output=True, check=True
    )
    return {p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p}


def _untracked_members(members: list[str], tracked: set[str]) -> list[str]:
    return [m for m in members if m not in tracked and m not in BUILD_OUTPUT and not m.startswith(SPA_DIST)]


def test_sdist_license_matches_distribution_metadata(built_sdist: Path) -> None:
    """Package indexes and recipients of the archive must see the same license."""
    with tarfile.open(built_sdist) as tf:
        top = tf.getnames()[0].split("/", 1)[0]
        info = tf.extractfile(f"{top}/PKG-INFO")
        assert info is not None
        metadata = BytesHeaderParser().parsebytes(info.read())
        assert metadata["License-Expression"] == "LicenseRef-MITNC-1.0"
        assert not any(c.startswith("License ::") for c in metadata.get_all("Classifier", []))
        assert set(metadata.get_all("License-File", [])) == {"LICENSE.md", "NOTICE.md", "THIRD_PARTY_NOTICES.md"}
        license_file = tf.extractfile(f"{top}/LICENSE.md")
        assert license_file is not None
        assert b"SPDX-License-Identifier: LicenseRef-MITNC-1.0" in license_file.read().splitlines()


def test_sdist_members_are_tracked_files(built_sdist: Path) -> None:
    if not anyio.run(_is_checkout_root):
        pytest.skip("the source tree is not a git checkout root (e.g. an unpacked sdist)")
    members = _members(built_sdist)
    assert "pyproject.toml" in members, "sdist has no members; the helper is not reading the archive"
    assert any(m.startswith("tests/fixtures/") for m in members)
    extra = _untracked_members(members, _git_ls_files(REPO_ROOT))
    assert not extra, f"files git does not track are in the sdist: {extra}"


# Working-tree files that decide what the sdist contains; the clone gets these on
# top of its HEAD so a not-yet-committed change to them is what gets tested.
PACKAGING_FILES = (
    "pyproject.toml",
    ".gitignore",
    "packaging/hatch_inventory.py",
    "scripts/_inventory.py",
    "scripts/_tracked_files.py",
)


async def _git(cwd: Path, *args: str) -> tuple[int, str]:
    result = await anyio.run_process(["git", *args], cwd=str(cwd), check=False)
    return result.returncode, result.stdout.decode(errors="replace").strip()


async def _is_checkout_root() -> bool:
    code, top = await _git(REPO_ROOT, "rev-parse", "--show-toplevel")
    return code == 0 and await anyio.Path(top).resolve() == REPO_ROOT


async def _shared_clone(clone: Path) -> None:
    code, out = await _git(REPO_ROOT, "clone", "--shared", "--quiet", str(REPO_ROOT), str(clone))
    assert code == 0, f"git clone --shared failed: {out}"


def test_untracked_directory_is_not_packaged(tmp_path: Path) -> None:
    """An untracked directory that no ignore rule names must not reach the archive.

    Builds in a disposable ``git clone --shared`` of this checkout, so hatch sees a
    real git checkout (VCS ignore rules and the ``exclude`` list both apply, and
    hatch-vcs finds a version). ``--shared`` only borrows objects through
    ``objects/info/alternates``: it adds no worktree, branch or remote entry to the
    real repository, and ``tmp_path`` removes the clone. The working-tree
    ``pyproject.toml`` and ``.gitignore`` are copied over the clone's, so the test
    covers uncommitted edits to them too.
    """
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed; cannot build the sdist")
    if shutil.which("git") is None:
        pytest.skip("git is not installed; cannot make a checkout")
    if not anyio.run(_is_checkout_root):
        pytest.skip("the source tree is not a git checkout root (e.g. an unpacked sdist)")

    clone = tmp_path / "clone"
    anyio.run(_shared_clone, clone)
    for name in PACKAGING_FILES:
        shutil.copy2(REPO_ROOT / name, clone / name)

    local = clone / "untracked-local"
    local.mkdir()
    (local / "README.md").write_text("untracked local notes\n", encoding="utf-8")
    (clone / "untracked-note.md").write_text("untracked local note\n", encoding="utf-8")

    tarball = _build_sdist(clone, tmp_path / "out")

    members = _members(tarball)
    assert "pyproject.toml" in members, "the clone did not build a real sdist"
    # Reverse control: the clone really sees both as untracked, not ignored.
    code, status = anyio.run(_git, clone, "status", "--porcelain", "--untracked-files=all")
    assert code == 0 and "untracked-local/README.md" in status and "untracked-note.md" in status
    leaked = [m for m in members if m.startswith(("untracked-local/", "untracked-note.md"))]
    assert not leaked, f"untracked files were packaged: {leaked}"
    assert not _untracked_members(members, _git_ls_files(clone))


# --- the inventory the sdist carries ---------------------------------------------


def _unpack(tarball: Path, dest: Path) -> Path:
    """Extract ``tarball`` into ``dest`` and return the top-level directory."""
    dest.mkdir(parents=True)
    with tarfile.open(tarball) as tf:
        tf.extractall(dest, filter="data")
    (top,) = list(dest.iterdir())
    return top


def test_sdist_carries_a_strict_inventory(built_sdist: Path, tmp_path: Path) -> None:
    root = _unpack(built_sdist, tmp_path / "unpacked")
    assert (root / inventory.INVENTORY_NAME).is_file()
    assert inventory.verify_strict(root) == []


def _tamper_extra_file(root: Path) -> None:
    (root / "stray.txt").write_text("not in the archive\n", encoding="utf-8")


def _tamper_changed_member(root: Path) -> None:
    with (root / "pyproject.toml").open("ab") as handle:
        handle.write(b"\n# edited after the build\n")


def _tamper_inventory_entry(root: Path) -> None:
    path = root / inventory.INVENTORY_NAME
    first, _, rest = path.read_bytes().partition(b"\n")
    digest, _, name = first.partition(b"  ")
    flipped = b"0" if digest[:1] != b"0" else b"1"
    path.write_bytes(flipped + digest[1:] + b"  " + name + b"\n" + rest)


@pytest.mark.parametrize(
    ("tamper", "kind", "path"),
    [
        (_tamper_extra_file, "extra", "stray.txt"),
        (_tamper_changed_member, "changed", "pyproject.toml"),
        (_tamper_inventory_entry, "changed", None),
    ],
    ids=["extra-file", "changed-member", "tampered-inventory"],
)
def test_strict_check_fails_on_a_modified_unpacked_sdist(
    built_sdist: Path, tmp_path: Path, tamper: Callable[[Path], None], kind: str, path: str | None
) -> None:
    """Reverse controls: each way of disturbing a good copy must be reported.

    The report names a file by its inventory line (when it has one) and a redacted path,
    because a file name can be an identifier. So the check is on that form, and on the
    plain file name being absent.
    """
    root = _unpack(built_sdist, tmp_path / "unpacked")
    assert inventory.verify_strict(root) == []
    tamper(root)
    problems = inventory.verify_strict(root)
    shown = re.escape(f"({report.redact_path(path)})") if path is not None else r"\(.*\)"
    line = r"line [0-9]+ " if kind == "changed" else ""
    assert any(re.fullmatch(f"{kind}: {line}{shown}", p) for p in problems), problems
    if path is not None:
        assert not any(path in p for p in problems), problems


def test_strict_check_fails_without_the_inventory(built_sdist: Path, tmp_path: Path) -> None:
    root = _unpack(built_sdist, tmp_path / "unpacked")
    (root / inventory.INVENTORY_NAME).unlink()
    with pytest.raises(inventory.InventoryError):
        inventory.verify_strict(root)
    # The working mode refuses too, rather than treating "no inventory" as "no files".
    with pytest.raises(inventory.InventoryError):
        inventory.listed_files(root)


def test_sdist_is_reproducible(tmp_path: Path) -> None:
    env = {**os.environ, "SOURCE_DATE_EPOCH": "1700000000"}
    first = _build_sdist(REPO_ROOT, tmp_path / "one", env)
    second = _build_sdist(REPO_ROOT, tmp_path / "two", env)
    assert hashlib.sha256(first.read_bytes()).hexdigest() == hashlib.sha256(second.read_bytes()).hexdigest()


async def _run(argv: list[str], cwd: Path) -> str:
    result = await anyio.run_process(argv, cwd=str(cwd), check=False)
    out = result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace")
    assert result.returncode == 0, f"{argv} failed ({result.returncode}):\n{out}"
    return out


async def _build_wheel_and_import(sdist: Path, work: Path) -> None:
    wheels = work / "wheels"
    await _run(
        ["uv", "build", "--wheel", "--build-constraint", str(BUILD_CONSTRAINTS), "--out-dir", str(wheels), str(sdist)],
        work,
    )
    (wheel,) = list(wheels.glob("*.whl"))
    target = work / "site"
    # The runtime dependencies come from this test's own environment, so the check
    # needs no network: only psi_agent itself is installed from the built wheel.
    await _run(["uv", "pip", "install", "--no-deps", "--target", str(target), str(wheel)], work)
    probe = "import psi_agent, sys; assert psi_agent.__file__.startswith(sys.argv[1]), psi_agent.__file__"
    await _run([sys.executable, "-c", f"import sys; sys.path.insert(0, sys.argv[1]); {probe}", str(target)], work)


@pytest.mark.sdist
def test_wheel_builds_from_the_sdist(built_sdist: Path, tmp_path: Path) -> None:
    anyio.run(_build_wheel_and_import, built_sdist, tmp_path)


# --- the unpacked sdist passes every check without git -------------------------


async def _step(argv: list[str], cwd: Path, env: dict[str, str]) -> None:
    """Run one command in the unpacked sdist; on failure show its whole output."""
    result = await anyio.run_process(argv, cwd=str(cwd), env=env, check=False)
    out = result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace")
    assert result.returncode == 0, f"{' '.join(argv)} exited {result.returncode}:\n{out[-6000:]}"


async def _scan_sensitive(root: Path, env: dict[str, str]) -> None:
    """The sensitive-content scan of the unpacked sdist must exit 0: no tolerated hit.

    Exit 3 (clean but a decision pending) fails too: the sdist is what ships. The
    scan's output carries only digests of its hits, so it is safe to show on failure.
    """
    await _step(["uv", "run", "python", "scripts/check_sensitive_content.py", "--repo", "."], root, env)


async def _check_unpacked(root: Path) -> None:
    # The outer ``uv run`` exports VIRTUAL_ENV (this checkout's venv); the unpacked
    # tree must build its own environment, so drop what points at the outer one.
    env = {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}}
    assert not (root / ".git").exists(), "the unpacked sdist must have no .git"
    await _step(["uv", "sync", "--locked"], root, env)
    # Working mode, because the sync above has added a ``.venv`` that strict mode would
    # rightly report as extra; the strict check ran on the fresh copy in the test body.
    await _step(
        [
            "uv",
            "run",
            "python",
            "-c",
            "import sys; from pathlib import Path; sys.path.insert(0, 'scripts'); "
            "import _inventory as i; assert i.listed_files(Path('.'))",
        ],
        root,
        env,
    )
    await _scan_sensitive(root, env)
    await _step(["uv", "run", "ruff", "check", "."], root, env)
    await _step(["uv", "run", "ruff", "format", "--check", "."], root, env)
    await _step(["uv", "run", "ty", "check"], root, env)
    await _step(
        [
            "uv",
            "run",
            "pytest",
            "-o",
            "testpaths=",
            "--no-cov",
            "-q",
            "-p",
            "no:cacheprovider",
            "-m",
            "not schedule",
            "tests",
            "agents/desktop/tests",
            # Would build the sdist again from inside the sdist.
            "--deselect",
            "tests/test_sdist_contents.py",
        ],
        root,
        env,
    )
    # Again after the suite: running the tests must not have added a hit or changed a
    # listed file (the scan reads the tree through the inventory, so a changed member
    # makes it fail), and files the suite wrote outside the inventory are not scanned.
    await _scan_sensitive(root, env)


@pytest.mark.sdist
def test_unpacked_sdist_passes_the_suite(built_sdist: Path, tmp_path: Path) -> None:
    """Unpack the real sdist into an empty parent and run the contributor checks there.

    ``tmp_path/empty-parent`` holds nothing but the unpacked tree, so a lookup that
    walks upward (a ``git`` call finding some outer repository, a stray ``.venv``)
    cannot be what makes this pass. The exact-match check of members against the
    inventory is ``test_sdist_carries_a_strict_inventory`` on the freshly unpacked
    copy; here the inventory is read in working mode, because ``uv sync`` has by then
    added a ``.venv`` that strict mode would rightly report as extra.
    """
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed; cannot sync the unpacked sdist")
    root = _unpack(built_sdist, tmp_path / "empty-parent")
    assert inventory.verify_strict(root) == []
    anyio.run(_check_unpacked, root)


def test_ignored_test_snapshot_is_not_packaged(tmp_path: Path) -> None:
    """A gitignored ``.skills_prompt_snapshot.json`` left by a test run must not reach the archive.

    The suite writes that file under ``agents/desktop/``; ``agents/desktop/.gitignore``
    ignores it, but hatch walks the directory and would pack it; it holds phone-shaped
    strings that the sensitive-content scan would report. Built in a
    shared clone (see ``test_untracked_directory_is_not_packaged``) with the file
    planted, so the result does not depend on whether this checkout ran tests before.
    """
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed; cannot build the sdist")
    if shutil.which("git") is None:
        pytest.skip("git is not installed; cannot make a checkout")
    if not anyio.run(_is_checkout_root):
        pytest.skip("the source tree is not a git checkout root (e.g. an unpacked sdist)")

    clone = tmp_path / "clone"
    anyio.run(_shared_clone, clone)
    for name in PACKAGING_FILES:
        shutil.copy2(REPO_ROOT / name, clone / name)
    (clone / "agents" / "desktop" / ".skills_prompt_snapshot.json").write_text("{}\n", encoding="utf-8")

    members = _members(_build_sdist(clone, tmp_path / "out"))
    assert "pyproject.toml" in members, "the clone did not build a real sdist"
    leaked = [m for m in members if m.endswith(".skills_prompt_snapshot.json")]
    assert not leaked, f"generated test snapshot was packaged: {leaked}"


def test_sdist_builds_from_an_unpacked_sdist(built_sdist: Path, tmp_path: Path) -> None:
    """The suite runs inside an unpacked sdist, and these tests build an sdist from the tree.

    The unpacked tree already holds ``PKG-INFO`` and ``SDIST-INVENTORY.txt``. Hatch
    would pack both and then add its own ``PKG-INFO``, which is a duplicate member (and
    a second inventory), so both are excluded from the file walk.
    """
    root = _unpack(built_sdist, tmp_path / "unpacked")
    rebuilt = _build_sdist(root, tmp_path / "rebuilt")
    names = _members(rebuilt)
    assert names.count("PKG-INFO") == 1
    assert names.count(inventory.INVENTORY_NAME) == 1
    with tarfile.open(rebuilt) as tf:
        raw = tf.getnames()
    assert len(raw) == len(set(raw)), "duplicate members in the rebuilt sdist"
    assert inventory.verify_tarball(rebuilt) == []


# --- the inventory digests are the committed bytes (line endings) -----------------------


def _blob_digests(root: Path, paths: list[str]) -> dict[str, str]:
    """sha256 of each path's committed (index) content, read with one ``git cat-file`` process."""
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=root,
        input="".join(f":{path}\n" for path in paths).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    out, digests = proc.stdout, {}
    pos = 0
    for path in paths:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        assert len(header) == 3 and header[1] == b"blob", f"{path}: unexpected cat-file header {header!r}"
        size = int(header[2])
        digests[path] = hashlib.sha256(out[end + 1 : end + 1 + size]).hexdigest()
        pos = end + 1 + size + 1
    return digests


def blob_mismatches(root: Path, listed: dict[str, str]) -> list[str]:
    """Inventory entries whose digest differs from the committed bytes of a tracked file.

    Entries for files git does not track (``PKG-INFO``, the built SPA) are not compared.
    Files with uncommitted edits are skipped too: their bytes differ from the blob for an
    ordinary reason. ``git diff`` compares after line-ending normalization, so a checkout
    that only changed CRLF/LF is *not* listed there and is still compared.
    """
    tracked = (
        subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True)
        .stdout.decode("utf-8")
        .split("\0")
    )
    edited = set(
        subprocess.run(["git", "diff", "--name-only", "-z", "HEAD"], cwd=root, capture_output=True, check=True)
        .stdout.decode("utf-8")
        .split("\0")
    )
    comparable = sorted(path for path in tracked if path in listed and path not in edited)
    committed = _blob_digests(root, comparable)
    return [path for path in comparable if committed[path] != listed[path]]


def test_inventory_digests_are_the_committed_bytes(built_sdist: Path) -> None:
    """A checkout that rewrote line endings would give an sdist unlike the Linux release build.

    On Windows with ``core.autocrlf=true`` the working tree holds CRLF, the inventory
    would record those bytes, and the sdist would no longer be the tagged source.
    ``.gitattributes`` pins LF; this test is the check that it did. In a checkout it
    compares every tracked member's inventory digest with the committed blob.
    """
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    if not anyio.run(_is_checkout_root):
        pytest.skip("the source tree is not a git checkout root (e.g. an unpacked sdist)")
    with tarfile.open(built_sdist) as tf:
        top = tf.getnames()[0].split("/", 1)[0]
        member = tf.extractfile(f"{top}/{inventory.INVENTORY_NAME}")
        assert member is not None
        listed = inventory.parse_inventory(member.read())
    mismatched = blob_mismatches(REPO_ROOT, listed)
    assert not mismatched, f"files whose bytes differ from the committed ones (line endings?): {mismatched[:10]}"
    assert len(listed) > 100, "the inventory is suspiciously small; the comparison did not run on the tree"


def test_blob_comparison_catches_crlf_conversion(tmp_path: Path) -> None:
    """Reverse control: ``core.autocrlf=true`` rewrites a checkout to CRLF and the check sees it."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "doc.txt").write_bytes(b"one\ntwo\n")
    git("add", "--", "doc.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")
    committed = {"doc.txt": hashlib.sha256(b"one\ntwo\n").hexdigest()}
    assert blob_mismatches(tmp_path, committed) == []  # LF on disk and in the blob

    git("config", "core.autocrlf", "true")
    (tmp_path / "doc.txt").unlink()
    git("checkout", "--", "doc.txt")
    on_disk = (tmp_path / "doc.txt").read_bytes()
    assert on_disk == b"one\r\ntwo\r\n", "git did not convert; the reverse control proves nothing"
    # An inventory built from this working tree records the CRLF bytes.
    crlf_inventory = {"doc.txt": hashlib.sha256(on_disk).hexdigest()}
    assert blob_mismatches(tmp_path, crlf_inventory) == ["doc.txt"]


def test_gitattributes_pins_lf_for_text_files() -> None:
    """The pin itself: every tracked text file has ``eol=lf`` and no tracked text file holds CR."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    if not anyio.run(_is_checkout_root):
        pytest.skip("the source tree is not a git checkout root (e.g. an unpacked sdist)")
    proc = subprocess.run(["git", "ls-files", "--eol"], cwd=REPO_ROOT, capture_output=True, check=True, text=True)
    not_lf = [line for line in proc.stdout.splitlines() if line.split()[0] == "i/crlf" or line.split()[0] == "i/mixed"]
    assert not not_lf, f"tracked text files with CR in the index: {not_lf[:5]}"
    attrs = subprocess.run(
        ["git", "check-attr", "eol", "--", "pyproject.toml", "README.md", "src/psi_agent/__init__.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    assert attrs.count("eol: lf") == 3, attrs
