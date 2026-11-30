"""Decoding of ``[SEND:/path]`` markers — shared by Channel and Session.

On the Channel side ``SendMarkerScanner`` decodes them from the stream into
``FileChunk``; on the Session side ``history_display.extract_send_paths()`` extracts
the same paths for the Gateway projection. Holding one regex on each
side lets them diverge (different capture patterns, empty paths filtered on one side
only) — for the consequences of that divergence see the two comments below.

Placed at the ``psi_agent`` top level (alongside ``_appdata`` / ``_sockets``) rather
than inside ``channel/``: this avoids making Session import a private Channel module
and creating a new dependency between the two components. ``channel/_markers.py``
re-exports both symbols, so existing import paths stay valid.

**The criterion is the distribution of the consumers, not "it looks like something
common".** This module's two consumers belong to the Channel and Session components
respectively, and putting it on either side would create a cross-component
dependency, so the top level is right. The counter-case: if a module's consumers all
fall inside one product surface's subtree, it should live in that subtree — hoisting
it would only add a gratuitous counter-example to the "the kernel does not know
about product surfaces" boundary, and the sharing gained in exchange is fake. By
this criterion a route-decision module was moved out of this directory into a
product surface subtree (all three of its consumers were inside that subtree).
"""

from __future__ import annotations

import re
from collections.abc import Iterator

# Accommodates the space-padded variant ``[ SEND:path ]`` that some models emit;
# an empty ``[SEND:]`` is filtered by ``iter_send_paths`` rather than blocked by the
# regex, so that both sides share one rule instead of each encoding it in their own
# regex.
#
# The path character class excludes both newlines and ``]``: a newline is never
# valid in a path, and allowing it would let an **unclosed** ``[SEND:`` swallow
# everything up to a ``]`` several lines later — losing the real path that follows
# and handing a string containing newlines to ``_send_file`` to upload.
SEND_RE = re.compile(r"\[\s*SEND\s*:\s*([^\]\n]*?)\s*\]", re.IGNORECASE)
# Same shape as SEND: the ``[RECV:/path]`` written by Channel's ``encode_input``,
# which Gateway's ``/history`` projects into the ``recvs`` of a user row (symmetric
# with the assistant's ``sends``).
RECV_RE = re.compile(r"\[\s*RECV\s*:\s*([^\]\n]*?)\s*\]", re.IGNORECASE)


def iter_send_paths(text: str) -> Iterator[tuple[str, int]]:
    """Yield the real paths inside ``[SEND:…]`` one by one as ``(path,
    match_end)``.

    Empty and whitespace-only paths are skipped: a bare ``[SEND:]`` is a model slip,
    not a transfer request. Letting it through would make Channel start an upload
    with an empty source path (neither ``_send_file`` has a guard) and would add an
    empty entry to the Gateway projection.

    ``match_end`` is the offset of the end of the marker, for streaming callers to
    advance their scan pointer without having to re-run the match.
    """
    for match in SEND_RE.finditer(text):
        path = match.group(1).strip()
        if path:
            yield path, match.end()


def iter_recv_paths(text: str) -> Iterator[tuple[str, int]]:
    """Yield the real paths inside ``[RECV:…]`` one by one as ``(path,
    match_end)``.

    Empty paths are skipped, same discipline as ``iter_send_paths``. Gateway uses it
    to project user uploads into ``recvs``, which is what lets the bubble chips be
    restored after a refresh or a session switch (the same display as DeepSeek).
    """
    for match in RECV_RE.finditer(text):
        path = match.group(1).strip()
        if path:
            yield path, match.end()
