"""Short, unique socket locations for tests (used by the ``sock_dir`` fixture).

Kept outside ``conftest.py`` so tests can import them by module path; importing
from a conftest is fragile.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

PIPE_ROOT = "\\\\.\\pipe\\"

# AF_UNIX path limit on macOS (sun_path is 104 bytes). Linux allows 108; the
# smaller one is the bound every POSIX socket path in the suite has to meet.
AF_UNIX_MAX = 104


def pipe_prefix() -> str:
    """A unique Windows named-pipe prefix, e.g. ``\\\\.\\pipe\\psi-1a2b3c4d5e6f``."""
    return f"{PIPE_ROOT}psi-{uuid.uuid4().hex[:12]}"


@contextmanager
def short_socket_dir() -> Iterator[str]:
    """Yield a socket location; on POSIX remove the directory afterwards.

    POSIX: ``tempfile.mkdtemp(prefix="psi-", dir="/tmp")``, removed in ``finally``
    so a test that raised still cleans up. Windows: a named-pipe prefix (pipes
    are not files, nothing to create or remove).
    """
    if sys.platform == "win32":
        yield pipe_prefix()
        return
    path = tempfile.mkdtemp(prefix="psi-", dir="/tmp")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def socket_in(sock_dir: str, name: str) -> str:
    """The address of socket *name* inside *sock_dir*.

    A named-pipe prefix is joined with a backslash, a POSIX directory with ``/``.
    """
    if sock_dir.startswith(PIPE_ROOT):
        return f"{sock_dir}\\{name}"
    return f"{sock_dir}/{name}"
