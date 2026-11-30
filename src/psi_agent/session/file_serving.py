"""Byte supply for outbound files — the pure-logic part of ``GET /files`` (no HTTP).

**Why the Session has to supply the bytes.** A Session and its Channel need not share a
file system: they are separate processes and may run on different hosts or in separate
sandboxes. When the agent emits ``[SEND:/workspace/x.md]``, a Channel that read the path
itself would read *its own* ``/workspace``, which may be a different directory or not exist.
The upload then fails, the marker is not consumed, and the user receives the bare
``[SEND:/workspace/...]`` text while the agent believes the file was sent.

So paths are not passed across that boundary, **bytes** are: the Session supplies them and
a Channel that does not share the file system fetches them from ``GET /files`` and
uploads them. A Channel on the same machine, such as the bundled Telegram client, may
still read the path directly.

The checks are the same set as ``read_file`` in
``gateway/desktop/_workspace_manager.py`` (containment checked after ``resolve()``), and
deliberately not a shared implementation: a Session should not import a private Gateway
module (the same trade-off as ``_send_markers``). This logic lives in its own module rather
than in the handler so that checks like path escape can be unit-tested without aiohttp.
"""

from __future__ import annotations

import os
from pathlib import Path

import anyio
from loguru import logger

from psi_agent._send_markers import SEND_RE

# Files under a ``.private/`` directory in the workspace are never served by the
# Gateway, regardless of configuration.
PRIVATE_DIRNAME = ".private"

# The Gateway's single-file serving limit is 30MB. An oversized file is rejected right
# here and never read into memory, so an agent mistakenly sending a multi-GB file cannot
# exhaust the container's memory.
MAX_FILE_BYTES = 30 * 1024 * 1024


class FileServingError(Exception):
    """Fetching the bytes failed; ``status`` is the corresponding HTTP status code.

    Carries the status code rather than letting the handler map it from the exception type:
    the decision logic lives in this module, and "is going out of bounds a 403 or a 404?" is
    part of that one decision — split across two files, the two would eventually disagree.
    """

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


def _norm(path: str) -> str:
    """Normalize case and separators, for use by the containment check."""
    return os.path.normcase(os.path.normpath(path))


async def resolve_within_root(raw: str, root: Path | None) -> Path:
    """Resolve the path from the request into a real file path inside *root*.

    A *root* of ``None`` means this Session has no workspace: with no root to confine to,
    always return 403 rather than allowing it through — "there is no boundary" must not be
    read as "the boundary is the whole file system".

    ``resolve()`` must happen **before** the containment check: it expands symlinks and
    ``..``, and without that step both ``/workspace/pub/../../etc/passwd`` and a symlink
    pointing outside the root would pass the check.
    """
    if root is None:
        raise FileServingError(403, "this session has no workspace root; file serving disabled")
    path = raw.strip()
    if not path:
        raise FileServingError(400, "path is required")

    target = anyio.Path(path)
    resolved = await target.resolve()
    root_resolved = await anyio.Path(root).resolve()
    root_s, file_s = _norm(str(root_resolved)), _norm(str(resolved))
    if not (file_s == root_s or file_s.startswith(root_s + os.sep)):
        raise FileServingError(403, f"path outside workspace root: {path!r}")

    # The existence check comes after the containment check: answer "you should not be asking
    # about this path" before "it does not exist", so the existence of files outside the root
    # is not leaked to the caller.
    if not await resolved.exists():
        raise FileServingError(404, f"not found: {path!r}")
    if not await resolved.is_file():
        raise FileServingError(400, f"not a file: {path!r}")
    if (await resolved.stat()).st_size > MAX_FILE_BYTES:
        raise FileServingError(413, f"file exceeds {MAX_FILE_BYTES} bytes: {path!r}")

    if _in_private_space(resolved_str=file_s, root=_norm(str(root_resolved))):
        raise FileServingError(403, f"private file not served: {path!r}")
    return Path(resolved)


def _in_private_space(*, resolved_str: str, root: str) -> bool:
    """Whether the already-resolved *resolved_str* falls inside ``.private`` under the root.

    Unconditional: it does not depend on any allow-list being configured.
    """
    rel = resolved_str[len(root) :].lstrip(os.sep) if resolved_str.startswith(root) else resolved_str
    return _norm(PRIVATE_DIRNAME) in Path(rel).parts


# Deliberate: the gate refuses more than "outside the workspace" (a missing file, a directory,
# an oversized file and the private space are refused too, see ``resolve_within_root``), so the
# text names the condition that was not met instead of one of the reasons.
_SEND_REFUSAL = "[not sent: not a sendable file inside this session workspace]"


def _incomplete_send_suffix(tail: str) -> str:
    """Return a trailing incomplete ``[SEND:`` so it is not emitted early."""
    idx = tail.rfind("[")
    if idx < 0:
        return ""
    frag = tail[idx:]
    if "]" in frag or "\n" in frag:
        return ""
    body = frag[1:].lstrip(" \t")
    if not body:
        return frag
    lower = body.lower()
    if ":" in lower:
        head = lower.split(":", 1)[0].strip()
        return frag if head == "send" or (head != "" and "send".startswith(head)) else ""
    token = lower.strip()
    return frag if "send".startswith(token) or token.startswith("send") else ""


async def send_path_allowed(raw: str, root: Path | None) -> bool:
    """Whether *raw* may leave this session as a file.

    The session workspace is the only root. A path the model wrote is not an
    authorization record, and a missing workspace refuses every send.
    """
    try:
        await resolve_within_root(raw, root)
    except FileServingError:
        return False
    return True


class OutboundSendGate:
    """Strip ``[SEND:]`` markers that are not files inside the session workspace.

    Markers can arrive split across streamed chunks. An incomplete marker is
    held until it closes or ``flush`` runs. Authorized markers pass through
    unchanged so the channel scanner still sees them.
    """

    def __init__(self, root: Path | None) -> None:
        self._root = root
        self._buf = ""

    async def feed(self, text: str) -> str:
        data = self._buf + text
        self._buf = ""
        out: list[str] = []
        pos = 0
        for match in SEND_RE.finditer(data):
            out.append(data[pos : match.start()])
            path = match.group(1).strip()
            if not path or await send_path_allowed(path, self._root):
                out.append(match.group(0))
            else:
                logger.warning(f"Refusing [SEND:] outside workspace: {path!r}")
                out.append(_SEND_REFUSAL)
            pos = match.end()
        tail = data[pos:]
        hold = _incomplete_send_suffix(tail)
        if hold:
            out.append(tail[: len(tail) - len(hold)])
            self._buf = hold
        else:
            out.append(tail)
        return "".join(out)

    async def flush(self) -> str:
        rest = self._buf
        self._buf = ""
        return rest


async def authorize_send_text(text: str, root: Path | None) -> str:
    """Authorize every complete ``[SEND:]`` in *text*."""
    gate = OutboundSendGate(root)
    return await gate.feed(text) + await gate.flush()
