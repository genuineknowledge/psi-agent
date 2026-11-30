#!/usr/bin/env python3
"""Check the third-party license list against its registered exceptions.

Reads ``THIRD_PARTY_NOTICES.md`` and ``packaging/license-exceptions.toml``. A denied
license (AGPL / GPL / SSPL or unknown, see ``_license_policy.py``) needs an exception with
a reason; an exception that matches nothing is stale.

Usage::

    check_license_exceptions.py [--repo <dir>]

Exit status: 0 clean; 1 a violation or unusable input; 3 no violation, but an
exception's reason starts with pending-publisher-decision (undecided). The last line is always
``summary: N unregistered, N stale, N pending``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Run as a script, ``scripts/`` is already on sys.path; imported as a module it is
# not. Insert it either way so both entry paths find the shared helpers.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gen_third_party_notices as gen
from _license_policy import PENDING, ExceptionsError, entries, load_exceptions, violations
from _report import out, safe

REPO_ROOT = Path(__file__).resolve().parents[1]
EXIT_CLEAN, EXIT_VIOLATION, EXIT_PENDING = 0, 1, 3


def _pending(exceptions: list[dict[str, str]]) -> list[tuple[int, dict[str, str]]]:
    return [(i, e) for i, e in enumerate(exceptions, 1) if e["reason"].strip().startswith(PENDING)]


def _report_pending(pending: list[tuple[int, dict[str, str]]]) -> None:
    for index, exc in pending:
        out(f"PENDING  exceptions#{index}: {safe(exc['section'])}:{safe(exc['name'])}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    try:
        exceptions = load_exceptions(args.repo / "packaging" / "license-exceptions.toml")
    except ExceptionsError as exc:
        out(f"ERROR exceptions: {exc}")
        out("summary: did not complete (invalid exceptions), pending unknown")
        return EXIT_VIOLATION
    except (OSError, ValueError) as exc:
        # ``ValueError`` covers ``TOMLDecodeError`` and ``UnicodeDecodeError`` and a plain
        # ``ValueError`` from the parser (an integer past Python's digit limit).
        out(f"ERROR exceptions: {type(exc).__name__} reading packaging/license-exceptions.toml")
        out("summary: did not complete (invalid exceptions), pending unknown")
        return EXIT_VIOLATION
    pending = _pending(exceptions)
    try:
        notices = gen.parse((args.repo / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        out(f"ERROR notices: {type(exc).__name__} reading THIRD_PARTY_NOTICES.md")
        _report_pending(pending)
        out(f"summary: did not complete (input error), {len(pending)} pending")
        return EXIT_VIOLATION
    if not (notices.python and notices.npm and notices.assets):
        # An empty table is an empty check: exiting 0 would look like a clean run.
        out("ERROR THIRD_PARTY_NOTICES.md parsed to an empty table: nothing was checked")
        _report_pending(pending)
        out(f"summary: did not complete (input error), {len(pending)} pending")
        return EXIT_VIOLATION
    unregistered, stale = violations(entries(notices), exceptions)
    for entry in unregistered:
        out(f"FAIL  {safe(entry.section)}:{safe(entry.name)}: {safe(entry.license)}")
    for exc in stale:
        index = exceptions.index(exc) + 1
        out(f"FAIL  stale exception (matches nothing): exceptions#{index}: {safe(exc['section'])}:{safe(exc['name'])}")
    _report_pending(pending)
    out(f"summary: {len(unregistered)} unregistered, {len(stale)} stale, {len(pending)} pending")
    if unregistered or stale:
        return EXIT_VIOLATION
    return EXIT_PENDING if pending else EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
