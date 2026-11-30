#!/usr/bin/env python3
"""Report personal or private-deployment identifiers in the public files.

Scans tracked text files (lockfiles and binaries skipped) for e-mail addresses outside
reserved domains, phone numbers, IM open_id / chat_id values, private IPv4
addresses and internal host names. Intended hits are registered in
``packaging/sensitive-allowlist.toml`` by value, or by ``value_sha256`` plus path glob
and kind for generated code. Free-form personal text has no fixed shape and is left to
review.

Usage::

    check_sensitive_content.py [--repo <dir>] [--allowlist <toml>]

Exit status: 0 clean; 1 an unregistered hit, a stale entry or unusable input; 3 no
violation, but an entry's reason starts with pending-publisher-decision (undecided). Output never
contains a hit's value. The last line is always a ``summary:``.
"""

# ruff: noqa: T201  This is a CLI script; stdout is its output channel.

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Run as a script, ``scripts/`` is already on sys.path; imported as a module it is
# not. Insert it either way so both entry paths find the shared helpers. The imports
# follow straight after, and ``REPO_ROOT`` is assigned below them: ruff accepts a
# ``sys.path`` change before imports only while nothing else comes first.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _inventory import InventoryError
from _report import redact_path, safe
from _tracked_files import NoFilesFoundError
from _tracked_files import tracked_files as _list_files

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ALLOWLIST = REPO_ROOT / "packaging" / "sensitive-allowlist.toml"

# Lockfiles and similar are long runs of hashes and URLs: digit runs in them look
# like phone numbers and say nothing about people.
SKIP_SUFFIXES = (".lock", "package-lock.json", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".woff2")
# The one file whose job is to name the values: the allowlist lists them, and would
# keep every entry from going stale. An exact path, so the same value anywhere else is
# still reported. The test file is not exempt: it builds its real-shaped cases at run
# time and keeps only reserved or synthetic literals.
SELF_FILES = frozenset({"packaging/sensitive-allowlist.toml"})
# The author contact address reaches the published sdist as ``PKG-INFO`` (the build
# writes it from ``pyproject.toml``), and only there. An entry registered for that file
# is not stale in an ordinary checkout, which has no ``PKG-INFO`` to match.
SDIST_ONLY_FILE = "PKG-INFO"
# Present only in a release archive built after ``npm run build`` (``dist/`` is untracked, so
# a checkout never lists it). A digest entry for the bundles is expected to match there.
BUILT_SPA_DIR = "src/psi_agent/gateway/desktop/spa-v2/dist/"
PENDING_PREFIX = "pending-publisher-decision"
EXIT_CLEAN, EXIT_VIOLATION, EXIT_PENDING = 0, 1, 3

# The last label must be letters: ``esbuild@0.25.12`` is a package pin, not an address.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?![A-Za-z0-9.-])")
# RFC 2606 / 6761 reserved names only. Short or placeholder-looking domains and local
# parts are not exempt: they can be real, registrable addresses. A
# synthetic address in a document or test uses a reserved name instead.
RESERVED_DOMAIN = re.compile(r"(?:^|\.)(?:example\.(?:com|org|net)|example|test|invalid|localhost)$", re.I)
# Code-host SSH remotes are not addresses of a person, but only the *syntax* of a
# remote is exempt, not the user name: ``git@host:path`` (scp-like, a path follows the
# colon) and ``ssh://git@host``. The user name on its own (a contact line, or the target
# of an ``ssh -T`` connectivity check) is still reported; the two guides that show that
# command are registered by path in the allowlist.
SSH_REMOTE_USER = {"git"}
# The path of an scp-like remote is a run of path characters (``A-Za-z0-9_./~-``) that
# holds at least one name character: ``git@host:org/repo.git``, ``git@host:~/r``,
# ``git@host:./r``. A colon followed by a delimiter (``**git@host:**``, ``git@host:)``), a
# space, the end of the line, or only slashes, dots and dashes is a label, not a remote.
SSH_SCP_PATH = re.compile(r":[A-Za-z0-9_./~-]*[A-Za-z0-9_~]")

# Not preceded by a digit or a bare ``+``: ``+14155551212`` is a North American number.
CN_MOBILE = re.compile(r"(?<![0-9+])(?:\+86[- ]?)?(1[3-9][0-9]{9})(?![0-9])")
NA_PHONE = re.compile(r"(?<![0-9])\+1[- ]?\(?([0-9]{3})\)?[- ]?([0-9]{3})[- ]?([0-9]{4})(?![0-9])")
# Widely used test numbers: 138 0013 8000 and friends, plus long runs of zeros or
# sequential digits. A real number with that shape is vanishingly unlikely.
CN_TEST = re.compile(r"^1[3-9]{2}(?:0{4}|00[0-9]{2}|0013[89]000|[0-9]0013[89]000|12345678|00001[0-9]{3})")

OPEN_ID = re.compile(r"\b(o[unc]_[0-9a-f]{20,})\b")
SYNTHETIC_OPEN_ID = re.compile(r"^o[unc]_0+[0-9a-f]$")

PRIVATE_IP = re.compile(
    r"(?<![0-9.])("
    r"10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}"
    r"|192\.168\.[0-9]{1,3}\.[0-9]{1,3}"
    r"|172\.(?:1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}"
    r")(?![0-9.])"
)
INTERNAL_HOST = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:internal|corp|lan|intranet))\b", re.I)


def _redact(value: str) -> str:
    return f"<redacted:{hashlib.sha256(value.encode()).hexdigest()[:8]}>"


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    kind: str
    value: str

    def __str__(self) -> str:
        # Redacted here, not only in main(): assertion messages in tests print ``str(hit)``.
        return f"{redact_path(self.path)}:{self.line}: {self.kind}: {_redact(self.value)}"


def _is_ssh_remote(line: str, match: re.Match[str]) -> bool:
    """Is this ``git@host`` the user part of an SSH remote (``ssh://`` URL or ``host:path``)?

    The scp form needs a path after the colon: path characters holding at least one name
    character (see ``SSH_SCP_PATH``). ``git@host:)``, ``git@host:**``, ``git@host: text``,
    a bare ``/`` and the end of the line are not paths.
    """
    return line[: match.start()].endswith("ssh://") or SSH_SCP_PATH.match(line, match.end()) is not None


def _email_hits(line: str) -> list[tuple[str, str]]:
    out = []
    for match in EMAIL.finditer(line):
        address, domain = match.group(0), match.group(1)
        local = address.split("@", 1)[0].lower()
        if RESERVED_DOMAIN.search(domain) or (local in SSH_REMOTE_USER and _is_ssh_remote(line, match)):
            continue
        out.append(("email", address))
    return out


def _phone_hits(line: str) -> list[tuple[str, str]]:
    out = []
    for match in CN_MOBILE.finditer(line):
        if not CN_TEST.match(match.group(1)):
            out.append(("phone", match.group(0)))
    for match in NA_PHONE.finditer(line):
        exchange, number = match.group(2), match.group(3)
        # 555-01xx is reserved for fiction; 555-1212 is directory assistance.
        if exchange == "555" and (number.startswith("01") or number == "1212"):
            continue
        out.append(("phone", match.group(0)))
    return out


def _id_hits(line: str) -> list[tuple[str, str]]:
    return [("im-id", m.group(1)) for m in OPEN_ID.finditer(line) if not SYNTHETIC_OPEN_ID.match(m.group(1))]


def _network_hits(line: str) -> list[tuple[str, str]]:
    out = [("private-ip", m.group(1)) for m in PRIVATE_IP.finditer(line)]
    for match in INTERNAL_HOST.finditer(line):
        host = match.group(1)
        # `foo.internal` as an attribute in code (``tokens.internal``) is not a host.
        if "." in host.rsplit(".", 1)[0] or "-" in host:
            out.append(("internal-host", host))
    return out


def scan_text(path: str, text: str) -> list[Hit]:
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        for kind, value in (*_email_hits(line), *_phone_hits(line), *_id_hits(line), *_network_hits(line)):
            hits.append(Hit(path, number, kind, value))
    return hits


def tracked_files(repo: Path) -> list[str]:
    """The files to scan: tracked files in a checkout, the inventory's files in an sdist.

    Delegates the git-or-inventory decision to ``_tracked_files`` so this gate and the
    other two share one answer (see that module for why there is no disk walk).
    """
    return [p for p in _list_files(repo) if not p.endswith(SKIP_SUFFIXES) and p not in SELF_FILES]


class AllowlistError(ValueError):
    """The allowlist is not usable. The message names a field and an entry number, never a value."""


SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def load_allowlist(path: Path) -> list[dict[str, str]]:
    """Read the allowlist; every entry must carry path and reason, and one way to name the value.

    Validated before anything is compared, so a malformed record cannot read as an
    approval: a ``reason`` that is an array holding the pending marker would stringify to
    text that does not start with it, and the entry would look decided.

    Two forms. ``value`` is the exact value, as before. ``value_sha256`` is the lowercase
    hex digest of the value, and needs a ``kind`` (``email``, ``internal-host``, ...) too;
    its ``path`` is a glob in which ``*`` stays inside one directory.
    The digest form exists for false positives inside generated third-party code, where
    the file is still scanned and the value is not an identifier worth printing. Exactly
    one of ``value`` and ``value_sha256`` may be present.
    """
    entries = tomllib.loads(path.read_text(encoding="utf-8")).get("allow", [])
    if not isinstance(entries, list):
        raise AllowlistError("'allow' must be an array of tables")
    checked: list[dict[str, str]] = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise AllowlistError(f"allowlist entry #{number} is not a table")
        digest_form = "value_sha256" in entry
        if digest_form and "value" in entry:
            raise AllowlistError(f"allowlist entry #{number}: 'value' and 'value_sha256' are mutually exclusive")
        keys = ("path", "kind", "value_sha256", "reason") if digest_form else ("path", "value", "reason")
        record: dict[str, str] = {}
        for key in keys:
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise AllowlistError(f"allowlist entry #{number}: '{key}' is missing or not a non-empty string")
            record[key] = value
        if digest_form and SHA256_HEX.fullmatch(record["value_sha256"]) is None:
            raise AllowlistError(f"allowlist entry #{number}: 'value_sha256' is not a lowercase hex sha256")
        checked.append(record)
    return checked


def describe_stale(allow: list[dict[str, str]], stale: list[dict[str, str]]) -> list[str]:
    """Stale entries as ``allowlist#N: <redacted path>``: the entry number and a redacted path, never the value.

    The path is redacted as well: a path in the allowlist is a file name, and a file name can be
    an identifier. The number locates the entry in ``sensitive-allowlist.toml``.
    """
    numbers = {id(entry): number for number, entry in enumerate(allow, 1)}
    return [f"allowlist#{numbers[id(entry)]}: {redact_path(entry['path'])}" for entry in stale]


def _glob_match(path: str, pattern: str) -> bool:
    regex = "".join("[^/]*" if part == "*" else re.escape(part) for part in re.split(r"(\*)", pattern))
    return re.fullmatch(regex, path) is not None


def _allowed(hit: Hit, allow: list[dict[str, str]]) -> bool:
    return any(_entry_allows(a, hit) for a in allow)


def _entry_allows(entry: dict[str, str], hit: Hit) -> bool:
    if "value_sha256" in entry:
        # Digest form: path glob, kind and value digest must all agree. A different value in
        # the same file, or the same text in another path or kind, is not covered.
        return (
            _glob_match(hit.path, entry["path"])
            and hit.kind == entry["kind"]
            and hashlib.sha256(hit.value.encode()).hexdigest() == entry["value_sha256"]
        )
    return entry["value"] == hit.value and (entry["path"] == "*" or entry["path"] == hit.path)


def _expected_in_tree(entry: dict[str, str], files: list[str]) -> bool:
    """May this unused entry be reported stale for a tree with these files?

    A ``PKG-INFO`` entry only when the tree has that file. A digest entry when the tree is a
    built release archive (it holds files under ``BUILT_SPA_DIR``) or some file matches its
    glob. The built SPA's bundles exist in the release sdist and not in a checkout, and in a
    release archive an entry that matches nothing fails the run like any other: the library
    was upgraded and the false positive is gone, or the bundle it covered was dropped (an
    entry whose glob matches no file must not pass silently just because the file is gone).
    """
    if "value_sha256" in entry:
        return any(p.startswith(BUILT_SPA_DIR) for p in files) or any(_glob_match(p, entry["path"]) for p in files)
    return any(_is_sdist_only(p) for p in files) or not _is_sdist_only(entry["path"])


def _is_sdist_only(path: str) -> bool:
    return path == SDIST_ONLY_FILE or path.endswith("/" + SDIST_ONLY_FILE)


def scan_repo(repo: Path, allow: list[dict[str, str]]) -> tuple[list[Hit], list[dict[str, str]]]:
    """Return (unallowed hits, allowlist entries that matched nothing).

    An entry for ``PKG-INFO`` is only expected to match when the tree has that file, and
    a digest entry in a built release archive or when a file matches its glob (see
    ``_expected_in_tree``), so in an ordinary checkout neither is reported as stale.
    """
    hits: list[Hit] = []
    files = tracked_files(repo)
    for rel in files:
        try:
            text = (repo / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        hits.extend(scan_text(rel, text))
    used = [a for a in allow if any(_entry_allows(a, h) for h in hits)]
    stale = [a for a in allow if a not in used and _expected_in_tree(a, files)]
    return [h for h in hits if not _allowed(h, allow)], stale


def report_pending(allow: list[dict[str, str]]) -> list[dict[str, str]]:
    """Print a line for every entry the publisher has not decided on yet.

    Names the entry by its number in the allowlist and a redacted path, never its value.
    """
    pending = [(i, a) for i, a in enumerate(allow, 1) if a["reason"].strip().startswith(PENDING_PREFIX)]
    for index, entry in pending:
        print(f"PENDING  allowlist#{index}: {redact_path(entry['path'])}")
    return [a for _, a in pending]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST)
    args = parser.parse_args(argv)
    try:
        allow = load_allowlist(args.allowlist)
    except AllowlistError as exc:
        print(f"ERROR allowlist: {exc}")
        print("summary: did not complete (invalid allowlist), pending unknown")
        return EXIT_VIOLATION
    except (OSError, ValueError) as exc:
        # ``ValueError`` covers ``TOMLDecodeError`` and ``UnicodeDecodeError`` (both are
        # subclasses) and a plain ``ValueError`` from the parser, e.g. an integer past
        # Python's digit limit. The exception text may quote the file and the file name can
        # itself be an identifier: a fixed label and the exception type only.
        print(f"ERROR allowlist: {type(exc).__name__} reading the allowlist")
        print("summary: did not complete (invalid allowlist), pending unknown")
        return EXIT_VIOLATION
    try:
        hits, stale = scan_repo(args.repo, allow)
    except (NoFilesFoundError, InventoryError) as exc:
        # Not "nothing to report": the gate never saw the tree. Exiting 0 here would be
        # indistinguishable from a clean run. The pending entries are still listed, and
        # the summary says the scan did not finish rather than "0 unregistered".
        print(f"ERROR {safe(str(exc))}")
        pending = report_pending(allow)
        print(f"summary: did not complete (input error), {len(pending)} pending")
        return EXIT_VIOLATION
    except OSError as exc:
        # A listed file that cannot be read: its OS error text carries the path.
        print(f"ERROR scan: {type(exc).__name__} reading a file to scan")
        pending = report_pending(allow)
        print(f"summary: did not complete (input error), {len(pending)} pending")
        return EXIT_VIOLATION
    for hit in hits:
        print(f"FAIL  {hit}")
    for described in describe_stale(allow, stale):
        print(f"FAIL  stale allowlist entry (matches nothing): {described}")
    pending = report_pending(allow)
    print(f"summary: {len(hits)} unregistered, {len(stale)} stale, {len(pending)} pending")
    if hits or stale:
        return EXIT_VIOLATION
    return EXIT_PENDING if pending else EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
