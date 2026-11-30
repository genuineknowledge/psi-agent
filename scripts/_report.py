"""Output helpers shared by the compliance CLIs and the inventory checks.

``safe`` escapes control characters so text read from a file cannot start its own
output line. ``redact_path`` shows a path from a file as its top directory plus a
digest, because file names can themselves be identifiers and the output lands in CI
logs. Standard library only.
"""

from __future__ import annotations

import hashlib
import re
import sys

# A top-level directory name shown as written: short, letters with ``-`` / ``_``
# separators, an optional leading dot and at most two trailing digits (``.github``,
# ``spa-v2``). Anything with ``@``, a dot inside, a long digit run or a long token is
# replaced by ``<dir>``: those are the shapes of an address, a host, a phone number or
# an id.
_PLAIN_DIR = re.compile(r"\.?[A-Za-z]+(?:[_-][A-Za-z]+)*(?:[_-]?v?[0-9]{1,2})?")
_PLAIN_DIR_MAX = 16


def safe(text: str) -> str:
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in text)


def out(line: str) -> None:
    sys.stdout.write(line + "\n")


def redact_path(path: str) -> str:
    """``top/<redacted:sha256[:8]>`` for a nested path, ``<redacted:...>`` for a top-level one.

    ``*`` (the allowlist wildcard) is not a path and is returned as is.
    """
    if path == "*":
        return path
    digest = hashlib.sha256(path.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
    if "/" not in path:
        return f"<redacted:{digest}>"
    top = path.split("/", 1)[0]
    shown = top if len(top) <= _PLAIN_DIR_MAX and _PLAIN_DIR.fullmatch(top) else "<dir>"
    return f"{shown}/<redacted:{digest}>"
