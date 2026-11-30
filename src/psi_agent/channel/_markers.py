"""File-transfer marker protocol between Channel and Session.

Pure (transport-free) encode/decode for the ``[RECV:/path]`` (input) and
``[SEND:/path]`` (output) markers exchanged over the message content. Kept
separate from ``ChannelCore`` so the wire protocol has a single authoritative
definition and can be unit-tested without any HTTP/SSE machinery.
"""

from __future__ import annotations

from loguru import logger

from psi_agent._send_markers import SEND_RE, iter_send_paths
from psi_agent.channel._types import FileChunk, InputChunk, TextChunk

# ``SEND_RE`` / ``iter_send_paths`` are defined in ``psi_agent._send_markers`` — the
# Session-side Gateway projection needs them too, and keeping them in this module would make
# the Session import a private Channel module. They are re-exported here so the existing
# import paths keep working.
__all__ = ["RECV_MARKER", "SEND_RE", "SendMarkerScanner", "encode_input", "iter_send_paths"]

RECV_MARKER = "[RECV:{path}]"


def encode_input(chunks: list[InputChunk]) -> str:
    """Encode input chunks into a single user-message string.

    ``FileChunk`` becomes a ``[RECV:/path]`` marker (the Session reads the file);
    ``TextChunk`` contributes its text verbatim. Other chunk kinds are ignored.
    """
    parts: list[str] = []
    for chunk in chunks:
        if isinstance(chunk, FileChunk):
            marker = RECV_MARKER.format(path=chunk.path)
            logger.debug(f"FileChunk → {marker}")
            parts.append(marker)
        elif isinstance(chunk, TextChunk):
            parts.append(chunk.text)
    return "\n".join(parts)


def _pending_marker_start(text: str) -> int:
    """Offset in ``text`` from which a *still-pending* marker could begin.

    Everything before the returned offset can never participate in a future match,
    so a streaming scanner may drop it as settled. Returning ``len(text)`` means
    nothing is pending and the whole fragment is settled.

    Why this is computed rather than a constant ``KEEP`` tail: ``SEND_RE``'s path
    class ``[^\\]\\n]*?`` is **unbounded**, so an unclosed ``[SEND:/very/long/path``
    can be arbitrarily long and any fixed window would eventually drop its opening
    ``[`` and lose the marker once it closes. What *is* bounded is where a match can
    still start — and that is exact, not a guess:

    * A match must start at ``[``, so only the last ``[`` can still be pending (an
      earlier one whose marker already closed was consumed by the match loop, and
      an earlier one that is still open cannot close before the later one does).
    * Neither ``\\s*`` nor the path class matches ``\\n``, so no match can span a
      newline. A ``[`` before the final newline can therefore never close.

    Hence: the last ``[`` after the final newline. When there is no such ``[`` at
    all, nothing is pending and the whole fragment is settled — note this must
    return ``len(text)`` and *not* the newline offset, or a marker-free stream
    (the common case, and the one the quadratic bug hit) would keep re-scanning
    its entire last line on every ``feed()``.
    """
    tail_start = text.rfind("\n") + 1  # 0 when there is no newline
    bracket = text.rfind("[", tail_start)
    return len(text) if bracket < 0 else bracket


class SendMarkerScanner:
    """Incrementally scans streamed output content for ``[SEND:/path]`` markers.

    Stateful across ``feed()`` calls so a marker split over multiple SSE deltas
    is still detected; each distinct path yields a ``FileChunk`` only once.
    """

    def __init__(self) -> None:
        # Only the *pending* tail is retained — the part of the stream that could
        # still be the opening of an unclosed marker. Settled text is dropped, so
        # the buffer stays bounded no matter how long the reply runs. Keeping the
        # whole stream here instead would make every ``feed()`` pay an O(n) string
        # copy, which is the same quadratic shape as re-scanning it.
        self._pending = ""
        self._scanned = 0  # chars dropped as settled; total consumed = + len(_pending)
        self._emitted: set[str] = set()

    def feed(self, text: str) -> list[FileChunk]:
        """Append a new content fragment, return newly-detected ``FileChunk``s."""
        out: list[FileChunk] = []
        buffer = self._pending + text
        settled = 0
        for path, match_end in iter_send_paths(buffer):
            if path not in self._emitted:
                logger.debug(f"[SEND] detected → FileChunk({path})")
                out.append(FileChunk(path))
                self._emitted.add(path)
            settled = match_end
        settled = max(settled, _pending_marker_start(buffer))
        self._pending = buffer[settled:]
        self._scanned += settled
        return out
