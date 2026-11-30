"""scripts/_inventory.py: the sdist file inventory (format, strict and working modes).

Pure functions only: nothing here builds an sdist (``tests/test_sdist_contents.py``
does that). The module lives in ``scripts/`` and is imported by bare name there, so
the directory is put on ``sys.path`` first.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib
import io
import os
import re
import sys
import tarfile
from pathlib import Path, PureWindowsPath
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]


def _scripts_module(name: str) -> ModuleType:
    scripts = str(REPO / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module(name)


inv = _scripts_module("_inventory")

NAME = inv.INVENTORY_NAME


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree(root: Path, files: dict[str, bytes], *, with_inventory: bool = True) -> Path:
    """Write ``files`` under ``root`` and, by default, a matching inventory."""
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if with_inventory:
        (root / NAME).write_bytes(inv.render_inventory((rel, _sha(data)) for rel, data in files.items()))
    return root


FILES = {"pyproject.toml": b"[project]\n", "src/pkg/a.py": b"x = 1\n", "docs/readme.md": b"hi\n"}


# --- render_inventory ------------------------------------------------------------


def test_render_sorts_and_uses_two_spaces_and_lf() -> None:
    a, b = _sha(b"a"), _sha(b"b")
    out = inv.render_inventory([("z.txt", b), ("a/b.txt", a)])
    assert out == f"{a}  a/b.txt\n{b}  z.txt\n".encode()


def test_render_of_nothing_is_empty_bytes() -> None:
    assert inv.render_inventory([]) == b""


def test_render_is_utf8() -> None:
    out = inv.render_inventory([("文档/说明.md", _sha(b"x"))])
    assert out.decode("utf-8").endswith("  文档/说明.md\n")


def test_render_has_no_cr_and_no_backslash() -> None:
    out = inv.render_inventory((rel, _sha(data)) for rel, data in FILES.items())
    assert b"\r" not in out
    assert b"\\" not in out


@pytest.mark.parametrize(
    "bad",
    [
        "a\\b.txt",
        "a/b\\",
        "C:\\x.txt",
        "C:/x.txt",
        "C:x.txt",
        "c:x.txt",
        "/abs.txt",
        "a/../b.txt",
        "../b.txt",
        "a//b.txt",
        "",
    ],
)
def test_render_refuses_non_relative_posix_paths(bad: str) -> None:
    """A Windows build must not be able to write a backslash path."""
    with pytest.raises(inv.InventoryError):
        inv.render_inventory([(bad, _sha(b"x"))])


def test_render_refuses_newline_in_a_path() -> None:
    with pytest.raises(inv.InventoryError):
        inv.render_inventory([("a\nb.txt", _sha(b"x"))])


def test_render_refuses_duplicates_and_bad_digests() -> None:
    with pytest.raises(inv.InventoryError):
        inv.render_inventory([("a", _sha(b"1")), ("a", _sha(b"2"))])
    with pytest.raises(inv.InventoryError):
        inv.render_inventory([("a", "not-a-digest")])
    with pytest.raises(inv.InventoryError):
        inv.render_inventory([("a", _sha(b"x").upper())])


def test_render_refuses_the_inventory_itself() -> None:
    with pytest.raises(inv.InventoryError):
        inv.render_inventory([(NAME, _sha(b"x"))])


def test_windows_derived_paths_render_byte_identical_to_posix() -> None:
    """``PureWindowsPath(...).as_posix()`` is what a Windows build produces.

    The inventory must come out byte-for-byte the same as on POSIX, and only the
    explicit ``\\n`` in the renderer may end a line (no text-mode ``\\r\\n``).
    """
    rels = ["src/pkg/a.py", "docs/readme.md", "pyproject.toml"]
    posix = inv.render_inventory((rel, _sha(rel.encode())) for rel in rels)
    windows = inv.render_inventory(
        (PureWindowsPath(rel.replace("/", "\\")).as_posix(), _sha(rel.encode())) for rel in rels
    )
    assert windows == posix
    assert b"\r" not in windows


# --- parse_inventory ---------------------------------------------------------------


def test_parse_round_trips_render() -> None:
    entries = {rel: _sha(data) for rel, data in FILES.items()}
    assert inv.parse_inventory(inv.render_inventory(entries.items())) == entries


def test_parse_of_empty_bytes_is_empty() -> None:
    assert inv.parse_inventory(b"") == {}


@pytest.mark.parametrize(
    "data",
    [
        f"{_sha(b'x')}  a\n{_sha(b'y')}  a\n".encode(),  # duplicate path
        f"{_sha(b'x')}  /abs\n".encode(),  # absolute
        f"{_sha(b'x')}  a/../b\n".encode(),  # parent segment
        f"{_sha(b'x')}  ../b\n".encode(),
        f"{_sha(b'x')}  a\\b\n".encode(),  # backslash
        f"{_sha(b'x')}  C:/x\n".encode(),  # drive-qualified
        f"{_sha(b'x')}  C:x\n".encode(),  # drive-relative
        f"{_sha(b'x')} a\n".encode(),  # one space
        f"{_sha(b'x')}   a\n".encode(),  # three spaces: path would start with a space
        f"{_sha(b'x')[:-1]}  a\n".encode(),  # short digest
        f"{_sha(b'x').upper()}  a\n".encode(),  # upper-case digest
        b"garbage\n",
        f"{_sha(b'x')}  a".encode(),  # no final newline
        f"{_sha(b'x')}  a\r\n".encode(),  # CRLF
        f"{_sha(b'x')}  {NAME}\n".encode(),  # lists itself
        b"\xff\xfe\n",  # not UTF-8
    ],
)
def test_parse_rejects_malformed_input(data: bytes) -> None:
    with pytest.raises(inv.InventoryError):
        inv.parse_inventory(data)


# A canary instead of a real-shaped identifier: the claim is that no byte of a rejected
# line reaches the message, whatever it looks like.
CANARY = "leak-canary-7f3a"
report = _scripts_module("_report")


def _red(rel: str) -> str:
    """The redacted form the diagnostics use for ``rel``."""
    return report.redact_path(rel)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (f"{CANARY}\n".encode(), "line 1"),  # not the line format at all
        (f"{_sha(b'x')}  ok.txt\n{_sha(b'y')}  ok.txt\n".encode(), "line 2"),  # duplicate
        (f"{_sha(b'x')}  C:/{CANARY}\n".encode(), "line 1"),  # drive-qualified
        (f"{_sha(b'x')}  a\\{CANARY}\n".encode(), "line 1"),  # backslash
        (f"{_sha(b'x')}  /{CANARY}\n".encode(), "line 1"),  # absolute
        (f"{_sha(b'x')}  a/../{CANARY}\n".encode(), "line 1"),  # parent segment
        (f"{_sha(b'x')}  a\x01{CANARY}\n".encode(), "line 1"),  # control character
        (b"\xff\xfe" + CANARY.encode() + b"\n", "UTF-8"),
        (f"{_sha(b'x')}  {CANARY}".encode(), "line feed"),
    ],
)
def test_parse_errors_name_the_line_not_its_content(data: bytes, expected: str) -> None:
    """A rejected inventory line may hold anything; the error carries its number and a category only."""
    with pytest.raises(inv.InventoryError) as raised:
        inv.parse_inventory(data)
    assert expected in str(raised.value)
    assert CANARY not in str(raised.value)


def test_verify_strict_does_not_echo_a_malformed_line(tmp_path: Path) -> None:
    (tmp_path / NAME).write_bytes(f"{CANARY}\n".encode())
    assert [CANARY in problem for problem in inv.verify_strict(tmp_path)] == [False]


def _canary_tree(root: Path) -> tuple[str, dict[str, bytes]]:
    """A valid tree with one file whose path carries the canary (an identifier-shaped path)."""
    name = f"notes/{CANARY}.md"
    files = {**FILES, name: b"text\n"}
    _tree(root, files)
    return name, files


def _line_of(root: Path, rel: str) -> int:
    return [line.split("  ", 1)[1] for line in (root / NAME).read_text(encoding="utf-8").splitlines()].index(rel) + 1


def test_a_changed_file_is_named_by_line_number_and_redacted_path(tmp_path: Path) -> None:
    name, _ = _canary_tree(tmp_path)
    (tmp_path / name).write_bytes(b"edited\n")
    problems = inv.verify_strict(tmp_path)
    assert problems == [f"changed: line {_line_of(tmp_path, name)} ({report.redact_path(name)})"]
    assert CANARY not in "".join(problems)


def test_a_missing_file_is_named_by_line_number_and_redacted_path(tmp_path: Path) -> None:
    name, _ = _canary_tree(tmp_path)
    (tmp_path / name).unlink()
    problems = inv.verify_strict(tmp_path)
    assert problems == [f"missing: line {_line_of(tmp_path, name)} ({report.redact_path(name)})"]


def test_an_extra_file_has_no_line_so_it_gets_only_a_redacted_path(tmp_path: Path) -> None:
    _canary_tree(tmp_path)
    stray = f"stray/{CANARY}.txt"
    (tmp_path / "stray").mkdir()
    (tmp_path / stray).write_bytes(b"x")
    assert inv.verify_strict(tmp_path) == [f"extra: ({report.redact_path(stray)})"]


def test_a_linked_directory_is_redacted_too(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    _symlink_or_skip(tmp_path / f"link-{CANARY}", outside)
    problems = inv.verify_strict(tmp_path)
    assert problems and CANARY not in "".join(problems)


@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_listed_files_error_carries_no_path_text(tmp_path: Path, damage: str) -> None:
    name, _ = _canary_tree(tmp_path)
    if damage == "changed":
        (tmp_path / name).write_bytes(b"edited\n")
    else:
        (tmp_path / name).unlink()
    with pytest.raises(inv.InventoryError) as raised:
        inv.listed_files(tmp_path)
    assert CANARY not in str(raised.value)
    assert f"line {_line_of(tmp_path, name)}" in str(raised.value)


def test_listed_files_error_for_a_path_below_a_linked_directory_is_redacted(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    (outside).mkdir()
    (outside / f"{CANARY}.txt").write_bytes(b"outside the tree\n")
    entries = [("pyproject.toml", _sha(b"[project]\n")), (f"linked-{CANARY}/{CANARY}.txt", _sha(b"outside the tree\n"))]
    (tmp_path / "pyproject.toml").write_bytes(b"[project]\n")
    _symlink_or_skip(tmp_path / f"linked-{CANARY}", outside)
    (tmp_path / NAME).write_bytes(inv.render_inventory(entries))
    with pytest.raises(inv.InventoryError) as raised:
        inv.listed_files(tmp_path)
    assert "unsafe" in str(raised.value) and CANARY not in str(raised.value)


def test_the_verify_command_prints_no_path_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    name, _ = _canary_tree(tmp_path)
    (tmp_path / name).write_bytes(b"edited\n")
    assert inv.main(["verify", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "changed: line" in out and CANARY not in out.replace(str(tmp_path), "")


def _tar_with(tmp_path: Path, members: dict[str, bytes], extra: list[tarfile.TarInfo] | None = None) -> Path:
    return _make_sdist(tmp_path / "x.tar.gz", members, extra=extra)


@pytest.mark.parametrize(
    "kind",
    ["dotdot", "outside-top", "device", "duplicate", "top-is-file"],
)
def test_tar_member_errors_name_the_member_number_not_its_name(tmp_path: Path, kind: str) -> None:
    members = dict(MEMBERS)
    extra: list[tarfile.TarInfo] = []
    if kind == "dotdot":
        members[f"{TOP}/../{CANARY}"] = b"x"
    elif kind == "outside-top":
        members[f"other-{CANARY}/x"] = b"x"
    elif kind == "device":
        info = tarfile.TarInfo(f"{TOP}/odd-{CANARY}")
        info.type = tarfile.CHRTYPE
        extra.append(info)
    elif kind == "top-is-file":
        members = {CANARY: b"x"}
    if kind == "duplicate":
        raw = io.BytesIO()
        with (
            gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz,
            tarfile.TarFile(fileobj=gz, mode="w") as tf,
        ):
            for data in (b"one", b"two"):
                info = tarfile.TarInfo(f"{TOP}/dup-{CANARY}.txt")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        sdist = tmp_path / "d.tar.gz"
        sdist.write_bytes(raw.getvalue())
    else:
        sdist = _tar_with(tmp_path, members, extra)
    with pytest.raises(inv.InventoryError) as raised:
        inv.append_inventory(sdist, epoch=1700000000)
    assert CANARY not in str(raised.value)
    assert "member #" in str(raised.value)


# --- verify_strict -----------------------------------------------------------------


def test_strict_passes_on_a_complete_tree(tmp_path: Path) -> None:
    assert inv.verify_strict(_tree(tmp_path, FILES)) == []


def test_strict_reports_an_extra_file(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / "stray.txt").write_bytes(b"new")
    problems = inv.verify_strict(tmp_path)
    assert problems == [f"extra: ({_red('stray.txt')})"], problems


def test_strict_reports_a_changed_file(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / "src/pkg/a.py").write_bytes(b"x = 2\n")
    problems = inv.verify_strict(tmp_path)
    assert problems == [f"changed: line 3 ({_red('src/pkg/a.py')})"], problems


def test_strict_reports_a_missing_file(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / "docs/readme.md").unlink()
    problems = inv.verify_strict(tmp_path)
    assert problems == [f"missing: line 1 ({_red('docs/readme.md')})"], problems


def test_strict_raises_when_the_inventory_is_missing(tmp_path: Path) -> None:
    _tree(tmp_path, FILES, with_inventory=False)
    with pytest.raises(inv.InventoryError):
        inv.verify_strict(tmp_path)


def test_strict_reports_a_malformed_inventory(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / NAME).write_bytes(b"garbage\n")
    problems = inv.verify_strict(tmp_path)
    assert any(p.startswith("malformed") for p in problems), problems


def test_strict_reports_a_non_canonical_inventory(tmp_path: Path) -> None:
    """Same entries, different bytes (a blank line): strict mode wants the exact rendering."""
    _tree(tmp_path, FILES)
    (tmp_path / NAME).write_bytes(b"\n" + (tmp_path / NAME).read_bytes())
    problems = inv.verify_strict(tmp_path)
    assert any(p.startswith("malformed") for p in problems), problems


def test_strict_reports_an_inventory_entry_edited_to_match_a_changed_file(tmp_path: Path) -> None:
    """Editing a digest without touching the file is caught as ``changed``."""
    _tree(tmp_path, FILES)
    text = (tmp_path / NAME).read_text(encoding="utf-8")
    victim = _sha(FILES["pyproject.toml"])
    (tmp_path / NAME).write_text(text.replace(victim, _sha(b"other")), encoding="utf-8", newline="\n")
    problems = inv.verify_strict(tmp_path)
    assert problems == [f"changed: line 2 ({_red('pyproject.toml')})"], problems


def test_strict_reports_a_symlink(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(tmp_path / "pyproject.toml")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    problems = inv.verify_strict(tmp_path)
    assert f"unsafe: symbolic link: ({_red('link.txt')})" in problems, problems


# --- listed_files (working mode) -----------------------------------------------------


def test_listed_files_returns_only_listed_paths(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x").write_bytes(b"venv")
    (tmp_path / "src/pkg/.skills_prompt_snapshot.json").write_bytes(b"{}")
    got = inv.listed_files(tmp_path)
    assert got == sorted(FILES)
    assert NAME not in got


def test_listed_files_refuses_a_changed_file(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / "pyproject.toml").write_bytes(b"[project]\nname = 'tampered'\n")
    with pytest.raises(inv.InventoryError, match=r"changed: line 2 \(" + re.escape(_red("pyproject.toml"))):
        inv.listed_files(tmp_path)


def test_listed_files_refuses_a_missing_file(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    (tmp_path / "pyproject.toml").unlink()
    with pytest.raises(inv.InventoryError, match=r"missing: line 2 \(" + re.escape(_red("pyproject.toml"))):
        inv.listed_files(tmp_path)


def test_listed_files_refuses_a_malformed_or_missing_inventory(tmp_path: Path) -> None:
    _tree(tmp_path, FILES, with_inventory=False)
    with pytest.raises(inv.InventoryError):
        inv.listed_files(tmp_path)
    (tmp_path / NAME).write_bytes(b"garbage\n")
    with pytest.raises(inv.InventoryError):
        inv.listed_files(tmp_path)


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")


def test_listed_files_refuses_a_symlinked_ancestor_directory(tmp_path: Path) -> None:
    """A listed path below a symlinked directory is not read, even when the digest matches.

    The digest is of the file the link leads to, so the only thing that can reject
    this case is the check on the path itself.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"outside the tree\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    _symlink_or_skip(root / "linked", outside)
    entries = [("pyproject.toml", _sha(b"[project]\n")), ("linked/secret.txt", _sha(b"outside the tree\n"))]
    (root / NAME).write_bytes(inv.render_inventory(entries))
    with pytest.raises(inv.InventoryError, match=r"unsafe.*line 1 \(" + re.escape(_red("linked/secret.txt"))):
        inv.listed_files(root)


def test_listed_files_works_when_the_root_itself_is_reached_through_a_symlink(tmp_path: Path) -> None:
    """Reverse control: only links *below* the root are refused (``/tmp`` is a link on macOS)."""
    real = tmp_path / "real"
    real.mkdir()
    _tree(real, FILES)
    alias = tmp_path / "alias"
    _symlink_or_skip(alias, real)
    assert inv.listed_files(alias) == sorted(FILES)


def test_strict_reports_a_symlinked_directory(tmp_path: Path) -> None:
    _tree(tmp_path, FILES)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    _symlink_or_skip(tmp_path / "linked", outside)
    problems = inv.verify_strict(tmp_path)
    assert f"unsafe: symbolic link: ({_red('linked')})" in problems, problems


# --- append_inventory (what the hatch hook runs) -------------------------------------

TOP = "psi_agent-1.2.3"


def _make_sdist(path: Path, members: dict[str, bytes], *, extra: list[tarfile.TarInfo] | None = None) -> Path:
    raw = io.BytesIO()
    with (
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=1580601600) as gz,
        tarfile.TarFile(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1580601600
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            tf.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tf.addfile(info)
    path.write_bytes(raw.getvalue())
    return path


MEMBERS = {
    f"{TOP}/pyproject.toml": b"[project]\n",
    f"{TOP}/src/pkg/a.py": b"x = 1\n",
    f"{TOP}/run.sh": b"#!/bin/sh\n",
    f"{TOP}/PKG-INFO": b"Name: psi-agent\n",
}


def test_append_adds_a_strict_inventory_and_keeps_members(tmp_path: Path) -> None:
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS)
    inv.append_inventory(sdist, epoch=1700000000)
    with tarfile.open(sdist) as tf:
        names = tf.getnames()
        assert names == [*MEMBERS, f"{TOP}/{NAME}"]
        for name, data in MEMBERS.items():
            member = tf.extractfile(name)
            assert member is not None and member.read() == data
        assert tf.getmember(f"{TOP}/run.sh").mode == 0o755  # original metadata is kept
        info = tf.getmember(f"{TOP}/{NAME}")
        assert (info.mtime, info.uid, info.gid, info.uname, info.gname, info.mode) == (1700000000, 0, 0, "", "", 0o644)
        inventory = tf.extractfile(info)
        assert inventory is not None
        listed = inv.parse_inventory(inventory.read())
    assert listed == {name.partition("/")[2]: _sha(data) for name, data in MEMBERS.items()}
    tmp_leftovers = [p.name for p in tmp_path.iterdir() if p.name != "x.tar.gz"]
    assert tmp_leftovers == []


def test_append_is_deterministic_and_writes_no_temp_name_or_clock(tmp_path: Path) -> None:
    first = _make_sdist(tmp_path / "a.tar.gz", MEMBERS)
    second = _make_sdist(tmp_path / "b.tar.gz", MEMBERS)
    inv.append_inventory(first, epoch=1700000000)
    inv.append_inventory(second, epoch=1700000000)
    assert first.read_bytes() == second.read_bytes()
    header = first.read_bytes()[:10]
    assert int.from_bytes(header[4:8], "little") == 1700000000  # gzip MTIME
    assert header[3] == 0  # FLG: no FNAME, so no temporary file name in the header


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports 0o666 for st_mode; there is no POSIX mode to keep")
def test_append_keeps_the_archive_permissions(tmp_path: Path) -> None:
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS)
    sdist.chmod(0o644)
    inv.append_inventory(sdist, epoch=1700000000)
    assert sdist.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "device", "fifo"])
def test_append_aborts_on_non_regular_members(tmp_path: Path, kind: str) -> None:
    info = tarfile.TarInfo(f"{TOP}/odd")
    if kind == "symlink":
        info.type, info.linkname = tarfile.SYMTYPE, "pyproject.toml"
    elif kind == "hardlink":
        info.type, info.linkname = tarfile.LNKTYPE, f"{TOP}/pyproject.toml"
    elif kind == "device":
        info.type = tarfile.CHRTYPE
    else:
        info.type = tarfile.FIFOTYPE
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS, extra=[info])
    before = sdist.read_bytes()
    with pytest.raises(inv.InventoryError, match=r"member #5"):
        inv.append_inventory(sdist, epoch=1700000000)
    assert sdist.read_bytes() == before  # the original archive is left alone


@pytest.mark.parametrize(
    "bad_name",
    [
        f"{TOP}/../escape.txt",
        "/abs/escape.txt",
        f"{TOP}/a\\b.txt",
        "other-top/file.txt",
        "toplevel-file.txt",
        f"{TOP}/C:/escape.txt",
        f"{TOP}/C:escape.txt",
        "C:/escape.txt",
        "C:escape.txt/x",
    ],
)
def test_append_aborts_on_unsafe_or_stray_member_paths(tmp_path: Path, bad_name: str) -> None:
    sdist = _make_sdist(tmp_path / "x.tar.gz", {**MEMBERS, bad_name: b"x"})
    with pytest.raises(inv.InventoryError):
        inv.append_inventory(sdist, epoch=1700000000)


def test_append_aborts_on_duplicate_members(tmp_path: Path) -> None:
    raw = io.BytesIO()
    with (
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz,
        tarfile.TarFile(fileobj=gz, mode="w") as tf,
    ):
        for data in (b"one", b"two"):
            info = tarfile.TarInfo(f"{TOP}/dup.txt")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    (tmp_path / "d.tar.gz").write_bytes(raw.getvalue())
    with pytest.raises(inv.InventoryError, match=r"duplicate member \(member #2\)"):
        inv.append_inventory(tmp_path / "d.tar.gz", epoch=1700000000)


def test_append_refuses_an_archive_that_already_has_an_inventory(tmp_path: Path) -> None:
    sdist = _make_sdist(tmp_path / "x.tar.gz", {**MEMBERS, f"{TOP}/{NAME}": b"old"})
    with pytest.raises(inv.InventoryError):
        inv.append_inventory(sdist, epoch=1700000000)


def test_the_source_archive_is_closed_before_it_is_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows cannot replace a file that is still open, so the source must be closed first.

    POSIX lets ``os.replace`` succeed over an open file, so the test looks at the
    handles directly: every ``TarFile`` the module opened must be closed at the
    moment ``os.replace`` runs.
    """
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS)
    opened: list[tarfile.TarFile] = []
    real_open = tarfile.open
    real_replace = os.replace

    def recording_open(*args: Any, **kwargs: Any) -> tarfile.TarFile:
        handle = real_open(*args, **kwargs)
        opened.append(handle)
        return handle

    def checking_replace(src: Any, dst: Any) -> None:
        # ``TarFile.closed`` exists at run time but is missing from the type stubs.
        still_open = [handle.name for handle in opened if not getattr(handle, "closed", True)]
        assert not still_open, f"os.replace ran while archives were open: {still_open}"
        real_replace(src, dst)

    monkeypatch.setattr(tarfile, "open", recording_open)
    monkeypatch.setattr(os, "replace", checking_replace)
    inv.append_inventory(sdist, epoch=1700000000)
    assert opened, "the test did not see the module open any archive"


def _open_fds() -> set[str] | None:
    """Names of this process's open file descriptors, or ``None`` where there is no listing."""
    for listing in ("/dev/fd", "/proc/self/fd"):
        try:
            return set(os.listdir(listing))
        except OSError:
            continue
    return None


def _leftovers(directory: Path, keep: str) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name != keep)


def test_a_rejected_archive_leaves_no_temp_file_and_no_open_descriptor(tmp_path: Path) -> None:
    """An unsafe member: the original ``InventoryError`` propagates, nothing is left behind.

    Failure shape: the temporary file is created (and its raw descriptor opened) before
    the source is validated, and the descriptor is only handed to a file object after
    validation. A rejected archive then leaks the descriptor, and on Windows the cleanup
    cannot delete the still-open file, so a ``PermissionError`` replaces the real error
    and the file stays. Run twice: a leak of one descriptor per call shows.
    """
    info = tarfile.TarInfo(f"{TOP}/odd")
    info.type, info.linkname = tarfile.SYMTYPE, "pyproject.toml"
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS, extra=[info])
    before_bytes = sdist.read_bytes()
    before_fds = _open_fds()
    for _ in range(2):
        with pytest.raises(inv.InventoryError, match=r"member #5"):
            inv.append_inventory(sdist, epoch=1700000000)
    assert _leftovers(tmp_path, "x.tar.gz") == [], "a temporary file was left in the directory"
    assert sdist.read_bytes() == before_bytes
    if before_fds is not None:
        assert _open_fds() == before_fds, "a file descriptor was leaked"


def test_a_failed_check_of_the_rewritten_archive_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure after the temp archive is complete: same guarantees, original untouched."""
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS)
    before_bytes = sdist.read_bytes()
    before_fds = _open_fds()
    monkeypatch.setattr(inv, "verify_tarball", lambda _path: ["changed: pyproject.toml"])
    with pytest.raises(inv.InventoryError, match="rewritten archive"):
        inv.append_inventory(sdist, epoch=1700000000)
    assert _leftovers(tmp_path, "x.tar.gz") == []
    assert sdist.read_bytes() == before_bytes
    if before_fds is not None:
        assert _open_fds() == before_fds, "a file descriptor was leaked"


def test_a_failure_while_copying_members_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Failure in the middle of the rewrite, with the temp file open for writing."""
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS)
    before_bytes = sdist.read_bytes()
    before_fds = _open_fds()

    def boom(self: tarfile.TarFile, *args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tarfile.TarFile, "addfile", boom)
    with pytest.raises(OSError, match="disk full"):
        inv.append_inventory(sdist, epoch=1700000000)
    monkeypatch.undo()
    assert _leftovers(tmp_path, "x.tar.gz") == []
    assert sdist.read_bytes() == before_bytes
    if before_fds is not None:
        assert _open_fds() == before_fds, "a file descriptor was leaked"


def test_the_final_archive_is_checked_by_an_independent_reopen(tmp_path: Path) -> None:
    """``verify_tarball`` reads the archive again and compares members with the inventory."""
    sdist = _make_sdist(tmp_path / "x.tar.gz", MEMBERS)
    inv.append_inventory(sdist, epoch=1700000000)
    assert inv.verify_tarball(sdist) == []
    # An archive whose inventory does not match its members is reported, not trusted.
    tampered = _make_sdist(
        tmp_path / "t.tar.gz",
        {**MEMBERS, f"{TOP}/{NAME}": inv.render_inventory([("pyproject.toml", _sha(b"not it"))])},
    )
    problems = inv.verify_tarball(tampered)
    assert any(p.startswith("changed") for p in problems), problems
    assert any(p.startswith("extra") for p in problems), problems


# --- command line (the release job's strict check) --------------------------------------


def test_cli_accepts_a_good_sdist_and_rejects_each_disturbance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _make_sdist(tmp_path / "good.tar.gz", MEMBERS)
    inv.append_inventory(good, epoch=1700000000)
    assert inv.main(["verify-sdist", str(good)]) == 0
    assert "OK" in capsys.readouterr().out

    # An archive that was never given an inventory.
    bare = _make_sdist(tmp_path / "bare.tar.gz", MEMBERS)
    assert inv.main(["verify-sdist", str(bare)]) == 1
    assert "FAIL" in capsys.readouterr().out

    # A member changed after the inventory was written.
    with tarfile.open(good) as src:
        inventory_bytes = src.extractfile(f"{TOP}/{NAME}")
        assert inventory_bytes is not None
        data = inventory_bytes.read()
    changed = _make_sdist(
        tmp_path / "changed.tar.gz",
        {**MEMBERS, f"{TOP}/pyproject.toml": b"[project]\nname = 'edited'\n", f"{TOP}/{NAME}": data},
    )
    assert inv.main(["verify-sdist", str(changed)]) == 1
    assert f"changed: line 2 ({_red('pyproject.toml')})" in capsys.readouterr().out

    # An extra member the inventory does not list.
    extra = _make_sdist(tmp_path / "extra.tar.gz", {**MEMBERS, f"{TOP}/stray.txt": b"x", f"{TOP}/{NAME}": data})
    assert inv.main(["verify-sdist", str(extra)]) == 1
    assert f"extra: ({_red('stray.txt')})" in capsys.readouterr().out


def test_cli_verifies_an_unpacked_directory_and_refuses_bad_usage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _tree(tmp_path, FILES)
    assert inv.main(["verify", str(tmp_path)]) == 0
    (tmp_path / "stray.txt").write_bytes(b"x")
    assert inv.main(["verify", str(tmp_path)]) == 1
    capsys.readouterr()
    assert inv.main(["verify"]) == 1
    assert inv.main(["verify", str(tmp_path / "does-not-exist")]) == 1


# --- the command line prints fixed labels, never the target or an OS error text ---


def test_the_verify_command_names_no_target_on_success_or_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / f"{CANARY}-tree"
    root.mkdir()
    _tree(root, FILES)
    assert inv.main(["verify", str(root)]) == 0
    assert capsys.readouterr().out == "OK    target matches its inventory\n"
    (root / "stray.txt").write_bytes(b"x")
    assert inv.main(["verify", str(root)]) == 1
    out = capsys.readouterr().out
    assert CANARY not in out and str(tmp_path) not in out
    assert "1 problem(s): target does not match its inventory" in out


@pytest.mark.parametrize("command", ["verify", "verify-sdist"])
def test_a_missing_target_is_reported_by_exception_type_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert inv.main([command, str(tmp_path / f"{CANARY}-missing")]) == 1
    out = capsys.readouterr().out
    assert CANARY not in out and str(tmp_path) not in out
    assert "FAIL  " in out


def test_a_corrupt_archive_is_reported_by_exception_type_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / f"{CANARY}.tar.gz"
    bad.write_bytes(b"not a gzip stream " + CANARY.encode())
    assert inv.main(["verify-sdist", str(bad)]) == 1
    out = capsys.readouterr().out
    assert CANARY not in out and str(tmp_path) not in out


def test_a_rejected_inventory_is_still_explained_by_its_sanitized_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / NAME).write_bytes(f"{CANARY}\n".encode())
    assert inv.main(["verify", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "line 1" in out and CANARY not in out


def test_the_ok_line_of_the_archive_command_names_no_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = _make_sdist(tmp_path / f"{CANARY}.tar.gz", MEMBERS)
    inv.append_inventory(good, epoch=1700000000)
    assert inv.main(["verify-sdist", str(good)]) == 0
    assert capsys.readouterr().out == "OK    target matches its inventory\n"


@pytest.mark.parametrize("cut", [0.5, 0.9])
def test_a_truncated_archive_is_reported_by_exception_type_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], cut: float
) -> None:
    """A gzip stream cut short raises ``EOFError`` (or ``zlib.error``), neither a ``TarError`` nor an ``OSError``."""
    good = _make_sdist(tmp_path / f"{CANARY}.tar.gz", {**MEMBERS, f"{TOP}/big.bin": os.urandom(200_000)})
    inv.append_inventory(good, epoch=1700000000)
    raw = good.read_bytes()
    truncated = tmp_path / f"{CANARY}-cut.tar.gz"
    truncated.write_bytes(raw[: int(len(raw) * cut)])
    assert inv.main(["verify-sdist", str(truncated)]) == 1
    out = capsys.readouterr().out
    assert out.startswith("FAIL  ") and "reading the target" in out
    assert CANARY not in out and str(tmp_path) not in out
    assert "Compressed file ended" not in out


def test_append_drops_members_keep_rejects(tmp_path: Path) -> None:
    sdist = _make_sdist(tmp_path / "x.tar.gz", {**MEMBERS, f"{TOP}/local/note.md": b"untracked\n"})
    inv.append_inventory(sdist, epoch=1700000000, keep=lambda rel: not rel.startswith("local/"))
    with tarfile.open(sdist) as tf:
        names = tf.getnames()
        inventory = tf.extractfile(f"{TOP}/{NAME}")
        assert inventory is not None
        listed = inv.parse_inventory(inventory.read())
    assert names == [*MEMBERS, f"{TOP}/{NAME}"]
    assert set(listed) == {name.partition("/")[2] for name in MEMBERS}
    assert inv.verify_tarball(sdist) == []
