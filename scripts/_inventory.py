"""The sdist file inventory: ``SDIST-INVENTORY.txt``, its format, and how it is checked.

One line per regular member, ``<sha256>  <path>``, sorted, UTF-8, ``/`` separators,
``\n`` line endings; the inventory does not list itself. :func:`verify_strict`
requires a freshly unpacked tree to match exactly. :func:`listed_files` ignores
unlisted files (``.venv``, caches) but still fails on a missing or changed one.

Standard library only: the build hook imports it inside hatchling's isolated build
environment.

Command line::

    python scripts/_inventory.py verify <unpacked-dir>
    python scripts/_inventory.py verify-sdist <sdist.tar.gz>

Exit status: 0 when the tree or archive matches its inventory exactly, 1 otherwise.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import stat
import sys
import tarfile
import tempfile
import zlib
from collections.abc import Callable, Iterable
from pathlib import Path

# Run as a script, ``scripts/`` is already on sys.path; the build hook adds it while it
# imports this module. Either way the shared helper is found by bare name.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _report import redact_path

INVENTORY_NAME = "SDIST-INVENTORY.txt"

_LINE = re.compile(r"([0-9a-f]{64})  (\S.*)")
_CHUNK = 1 << 20


class InventoryError(ValueError):
    """The inventory, or the archive it describes, is not acceptable."""


def _check_path(rel: str, where: str) -> None:
    """Accept only a non-empty relative POSIX path with no ``..`` and no control characters.

    ``where`` names the place the path came from (``line 7`` when parsing, ``entry 7``
    when rendering). The messages carry a category and ``where``, never the
    rejected text: an inventory line is read from a file that may be hostile or
    malformed, and the message ends up in CI logs.

    The backslash check is what makes a Windows build safe: a path assembled with
    ``os.sep`` on Windows would carry ``\\`` and must fail here rather than be written.
    A colon is refused in any segment: ``C:/x`` and ``C:x`` are drive-qualified on
    Windows (the second is relative to that drive's current directory, so it escapes a
    root the same way an absolute path does), and ``name:stream`` is an NTFS alternate
    data stream. No file of this repository has a colon in its path.
    """
    if not rel:
        raise InventoryError(f"empty path ({where})")
    if "\\" in rel:
        raise InventoryError(f"backslash in path ({where})")
    if ":" in rel:
        raise InventoryError(f"colon in path, drive-qualified or stream name ({where})")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rel):
        raise InventoryError(f"control character in path ({where})")
    if rel.startswith("/"):
        raise InventoryError(f"absolute path ({where})")
    parts = rel.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise InventoryError(f"path has an empty, '.' or '..' segment ({where})")
    if rel == INVENTORY_NAME:
        raise InventoryError(f"the inventory cannot list itself ({where})")


def _check_digest(digest: str, where: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise InventoryError(f"not a lower-case sha256 hex digest ({where})")


def render_inventory(entries: Iterable[tuple[str, str]]) -> bytes:
    """``(relpath, sha256hex)`` pairs to inventory bytes, sorted by path.

    Writes ``\\n`` explicitly into a bytes object: no text mode is involved, so a
    Windows build cannot turn it into ``\\r\\n``.
    """
    seen: dict[str, str] = {}
    for number, (rel, digest) in enumerate(entries, 1):
        _check_path(rel, f"entry {number}")
        _check_digest(digest, f"entry {number}")
        if rel in seen:
            raise InventoryError(f"duplicate path (entry {number})")
        seen[rel] = digest
    return b"".join(f"{seen[rel]}  {rel}\n".encode() for rel in sorted(seen))


def parse_inventory(data: bytes) -> dict[str, str]:
    """Inventory bytes to ``{relpath: sha256hex}``; any deviation is an :exc:`InventoryError`."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InventoryError(f"not UTF-8 (undecodable byte at offset {exc.start})") from exc
    if not text:
        return {}
    if not text.endswith("\n"):
        raise InventoryError("the last line has no line feed")
    entries: dict[str, str] = {}
    for number, line in enumerate(text[:-1].split("\n"), 1):
        match = _LINE.fullmatch(line)
        if match is None:
            raise InventoryError(f"line {number} is not '<sha256>  <path>'")
        digest, rel = match.groups()
        _check_path(rel, f"line {number}")
        if rel in entries:
            raise InventoryError(f"line {number}: duplicate path")
        entries[rel] = digest
    return entries


def _read_inventory(root: Path) -> bytes:
    path = root / INVENTORY_NAME
    try:
        return path.read_bytes()
    except OSError as exc:
        raise InventoryError(f"cannot read {INVENTORY_NAME} ({type(exc).__name__})") from exc


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _label(rel: str, line_of: dict[str, int]) -> str:
    """``line N (top/<redacted:...>)`` for a listed path, ``(top/<redacted:...>)`` for any other.

    File names can be identifiers, so the name is redacted; the line number is where a
    maintainer finds the file in ``SDIST-INVENTORY.txt``.
    """
    line = f"line {line_of[rel]} " if rel in line_of else ""
    return f"{line}({redact_path(rel)})"


def _compare(listed: dict[str, str], actual: dict[str, str]) -> list[str]:
    line_of = {rel: number for number, rel in enumerate(listed, 1)}
    problems = [f"missing: {_label(rel, line_of)}" for rel in sorted(listed.keys() - actual.keys())]
    problems += [f"extra: {_label(rel, line_of)}" for rel in sorted(actual.keys() - listed.keys())]
    problems += [
        f"changed: {_label(rel, line_of)}"
        for rel in sorted(listed.keys() & actual.keys())
        if listed[rel] != actual[rel]
    ]
    return problems


def verify_strict(root: Path) -> list[str]:
    """Problems found comparing ``root`` with its inventory; ``[]`` means exact match.

    Raises :exc:`InventoryError` only when there is no readable inventory at all.
    Everything else is a returned problem, prefixed ``missing:``, ``extra:``,
    ``changed:``, ``unsafe:`` or ``malformed:``.
    """
    data = _read_inventory(root)
    try:
        listed = parse_inventory(data)
    except InventoryError as exc:
        return [f"malformed: {exc}"]
    if render_inventory(listed.items()) != data:
        return ["malformed: the inventory is valid but not in its canonical (sorted) form"]

    problems: list[str] = []
    actual: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in [*dirnames, *filenames]:
            path = base / name
            rel = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                problems.append(f"unsafe: symbolic link: ({redact_path(rel)})")
            elif stat.S_ISREG(mode):
                if rel != INVENTORY_NAME:
                    actual[rel] = _sha256_file(path)
            elif not stat.S_ISDIR(mode):
                problems.append(f"unsafe: not a regular file: ({redact_path(rel)})")
        # A symlink to a directory shows up in dirnames; never descend into it.
        dirnames[:] = [d for d in dirnames if not (base / d).is_symlink()]
    return sorted([*problems, *_compare(listed, actual)])


def _linked_ancestor(root: Path, rel: str) -> str | None:
    """The first directory below ``root`` on the way to ``rel`` that is a symbolic link.

    ``root`` itself may be reached through a link (``/tmp`` is one on macOS); only
    links *inside* the tree matter, because those lead out of it.
    """
    current = root
    for part in rel.split("/")[:-1]:
        current = current / part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                return current.relative_to(root).as_posix()
        except OSError:
            return None  # a missing directory is reported as a missing file by the caller
    return None


def listed_files(root: Path) -> list[str]:
    """Working mode: the paths the inventory lists, after checking each one is intact.

    Files on disk that the inventory does not list (``.venv``, caches, test
    snapshots) are not part of the answer and are not an error. A listed file that
    is absent or whose digest differs, or an unreadable or malformed inventory,
    raises :exc:`InventoryError`. So does a listed path that leaves the tree: one
    below a symbolic-link directory, or whose resolved location is outside ``root``
    (the digest of the file the link leads to can match, so the digest cannot be the
    only check).
    """
    listed = parse_inventory(_read_inventory(root))
    line_of = {rel: number for number, rel in enumerate(listed, 1)}
    real_root = root.resolve()
    bad: list[str] = []
    for rel, digest in listed.items():
        path = root / rel
        label = _label(rel, line_of)
        linked = _linked_ancestor(root, rel)
        if linked is not None:
            bad.append(f"unsafe: below a symbolic link: {label}")
            continue
        if not path.resolve().is_relative_to(real_root):
            bad.append(f"unsafe: resolves outside the tree: {label}")
            continue
        try:
            mode = path.lstat().st_mode
        except OSError:
            bad.append(f"missing: {label}")
            continue
        if not stat.S_ISREG(mode):
            bad.append(f"unsafe: not a regular file: {label}")
        elif _sha256_file(path) != digest:
            bad.append(f"changed: {label}")
    if bad:
        raise InventoryError("the tree does not match its inventory: " + "; ".join(sorted(bad)))
    return sorted(listed)


def _tar_regular_members(tf: tarfile.TarFile) -> tuple[str, dict[str, str]]:
    """``(top-level dir, {relpath: sha256})`` of an archive; reject anything unsafe.

    Rejected: members outside the single top-level directory, absolute / ``..`` /
    backslash paths, duplicate regular members, and every member type other than a
    regular file or a directory (symlinks, hard links, devices, FIFOs).
    """
    top = ""
    digests: dict[str, str] = {}
    for number, member in enumerate(tf.getmembers(), 1):
        name = member.name
        if not top:
            top = name.split("/", 1)[0]
        if (
            "\\" in name
            or ":" in name
            or name.startswith("/")
            or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
        ):
            raise InventoryError(f"unsafe member path (member #{number})")
        if name.split("/", 1)[0] != top:
            raise InventoryError(f"member outside the top-level directory (member #{number})")
        if member.isdir():
            continue
        if not member.isreg():
            raise InventoryError(f"member is not a regular file or directory (member #{number})")
        if name == top:
            raise InventoryError(f"top-level entry is a file, not a directory (member #{number})")
        rel = name.split("/", 1)[1]
        if rel in digests:
            raise InventoryError(f"duplicate member (member #{number})")
        handle = tf.extractfile(member)
        if handle is None:
            raise InventoryError(f"cannot read member (member #{number})")
        digest = hashlib.sha256()
        with handle:
            while chunk := handle.read(_CHUNK):
                digest.update(chunk)
        digests[rel] = digest.hexdigest()
    if not top:
        raise InventoryError("the archive is empty")
    return top, digests


def verify_tarball(tarball: Path) -> list[str]:
    """Reopen ``tarball`` and compare its members with the inventory member it carries.

    Same problem vocabulary as :func:`verify_strict`; raises :exc:`InventoryError`
    for an unsafe archive or one without an inventory.
    """
    with tarfile.open(tarball, "r:gz") as tf:
        top, digests = _tar_regular_members(tf)
    # Second, independent pass over the same file: the inventory bytes come from a
    # fresh open, not from state left over from the member scan.
    with tarfile.open(tarball, "r:gz") as tf:
        try:
            handle = tf.extractfile(f"{top}/{INVENTORY_NAME}")
        except KeyError as exc:
            raise InventoryError(f"the archive has no {INVENTORY_NAME}") from exc
        if handle is None:
            raise InventoryError(f"{INVENTORY_NAME} is not a regular file")
        with handle:
            data = handle.read()
    digests.pop(INVENTORY_NAME, None)
    try:
        listed = parse_inventory(data)
    except InventoryError as exc:
        return [f"malformed: {exc}"]
    if render_inventory(listed.items()) != data:
        return ["malformed: the inventory is valid but not in its canonical (sorted) form"]
    return sorted(_compare(listed, digests))


def append_inventory(tarball: Path, *, epoch: int, keep: Callable[[str], bool] | None = None) -> None:
    """Rewrite ``tarball`` in place with ``<top>/SDIST-INVENTORY.txt`` appended.

    ``keep``, when given, is asked about every regular member by its path relative to
    the top-level directory; members it rejects are left out of the new archive and
    of the inventory. Original members are copied in their original order with their ``TarInfo``
    untouched. The new member and the gzip header use ``epoch`` only (uid/gid 0,
    empty names, mode 0o644, no file name in the gzip header), so the output depends
    on the input archive and ``epoch`` and on nothing about the machine or the moment.

    The new archive is written to a temporary file beside the original and checked
    before it replaces the original (``os.replace`` is atomic and works on Windows);
    after the replace the final path is opened again and checked once more. Any
    failure leaves the original archive in place.
    """
    mode = stat.S_IMODE(tarball.stat().st_mode)
    tmp: Path | None = None
    try:
        with tarfile.open(tarball, "r:gz") as source:
            # Nothing is created until the source has been validated: a rejected archive
            # must leave neither a temporary file nor an open descriptor behind.
            top, digests = _tar_regular_members(source)
            if INVENTORY_NAME in digests:
                raise InventoryError(f"the archive already has {INVENTORY_NAME}")
            if keep is not None:
                digests = {rel: digest for rel, digest in digests.items() if keep(rel)}
            data = render_inventory(digests.items())

            fd, tmp_name = tempfile.mkstemp(dir=tarball.parent, prefix=f".{tarball.name}.", suffix=".tmp")
            tmp = Path(tmp_name)
            # ``fdopen`` is the very next statement: from then on the file object owns the
            # descriptor and closes it whatever happens. Only if ``fdopen`` itself fails is
            # the descriptor still ours, and it is closed on that one path.
            try:
                raw = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            # ``filename=""`` keeps the temporary file's name out of the gzip header.
            with (
                raw,
                gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=epoch) as gz,
                tarfile.TarFile(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as out,
            ):
                for number, member in enumerate(source.getmembers(), 1):
                    if member.isreg():
                        if member.name.split("/", 1)[1] not in digests:
                            continue
                        handle = source.extractfile(member)
                        if handle is None:
                            raise InventoryError(f"cannot read member (member #{number})")
                        with handle:
                            out.addfile(member, handle)
                    else:
                        out.addfile(member)
                info = tarfile.TarInfo(f"{top}/{INVENTORY_NAME}")
                info.size = len(data)
                info.mtime = epoch
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o644
                out.addfile(info, io.BytesIO(data))
        # The source and the temporary file are both closed here, before the check and
        # the replace: Windows refuses to replace or delete a file that is still open
        # (POSIX would not notice).
        tmp.chmod(mode)
        problems = verify_tarball(tmp)
        if problems:
            raise InventoryError("the rewritten archive does not match its inventory: " + "; ".join(problems))
        os.replace(tmp, tarball)
    finally:
        # Runs after every ``with`` above has closed its handle, on every path. After a
        # successful replace the path no longer exists, hence ``missing_ok``.
        if tmp is not None:
            tmp.unlink(missing_ok=True)

    problems = verify_tarball(tarball)
    if problems:
        raise InventoryError("the final archive does not match its inventory: " + "; ".join(problems))


def verify_sdist(tarball: Path) -> list[str]:
    """Strict check of a built sdist, the way a recipient would see it.

    The archive is first checked in place (:func:`verify_tarball`), then extracted into
    a temporary directory with the ``data`` filter and the unpacked tree is checked with
    :func:`verify_strict`. The second step is the one a downstream user depends on:
    it sees what ``tar`` actually writes to disk, not what the member list says.
    """
    problems = verify_tarball(tarball)
    with tempfile.TemporaryDirectory(prefix="sdist-verify-") as tmp:
        with tarfile.open(tarball, "r:gz") as tf:
            tf.extractall(tmp, filter="data")
        tops = list(Path(tmp).iterdir())
        if len(tops) != 1 or not tops[0].is_dir():
            return [*problems, "malformed: the archive does not unpack to one top-level directory"]
        problems += verify_strict(tops[0])
    return sorted(set(problems))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] not in {"verify", "verify-sdist"}:
        sys.stderr.write("usage: _inventory.py verify <dir> | verify-sdist <sdist.tar.gz>\n")
        return 1
    target = Path(args[1])
    # Fixed labels only: the target's name, the OS error text and the archive's own error text
    # can all carry an identifier (a directory called after a person), and this goes to CI logs.
    try:
        problems = verify_strict(target) if args[0] == "verify" else verify_sdist(target)
    except InventoryError as exc:
        sys.stdout.write(f"FAIL  {exc}\n")
        return 1
    except (OSError, EOFError, zlib.error, tarfile.TarError) as exc:
        # A truncated gzip stream raises ``EOFError`` or ``zlib.error``, which are neither.
        sys.stdout.write(f"FAIL  {type(exc).__name__} reading the target\n")
        return 1
    for problem in problems:
        sys.stdout.write(f"FAIL  {problem}\n")
    if problems:
        sys.stdout.write(f"{len(problems)} problem(s): target does not match its inventory\n")
        return 1
    sys.stdout.write("OK    target matches its inventory\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
