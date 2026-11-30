from __future__ import annotations

import pytest

from psi_agent.channel._markers import SendMarkerScanner, encode_input, iter_send_paths
from psi_agent.channel._types import FileChunk, TextChunk


def test_encode_input_empty():
    assert encode_input([]) == ""


def test_encode_input_text_only():
    assert encode_input([TextChunk("hello")]) == "hello"


def test_encode_input_file_becomes_recv_marker():
    result = encode_input([FileChunk("/home/user/file.txt"), TextChunk("hello")])
    assert result == "[RECV:/home/user/file.txt]\nhello"


def test_encode_input_joins_with_newline():
    assert encode_input([TextChunk("a"), TextChunk("b")]) == "a\nb"


def test_scanner_no_marker_returns_empty():
    scanner = SendMarkerScanner()
    assert scanner.feed("just text, no markers") == []


def test_scanner_detects_send_marker():
    scanner = SendMarkerScanner()
    assert scanner.feed("Here is [SEND:/tmp/output.py] the file. more text") == [FileChunk("/tmp/output.py")]


def test_scanner_detects_spaced_send_marker():
    scanner = SendMarkerScanner()
    assert scanner.feed("Here is [ SEND:/tmp/output.py ] the file. more text") == [FileChunk("/tmp/output.py")]


def test_scanner_detects_lowercase_send_marker():
    scanner = SendMarkerScanner()
    assert scanner.feed("Here is [Send:/tmp/output.py] the file. more text") == [FileChunk("/tmp/output.py")]


def test_scanner_dedup_within_feed():
    scanner = SendMarkerScanner()
    assert scanner.feed("[SEND:/a.py] chunk1 [SEND:/a.py] chunk2") == [FileChunk("/a.py")]


def test_scanner_dedup_across_feeds():
    scanner = SendMarkerScanner()
    assert scanner.feed("[SEND:/a.py] first") == [FileChunk("/a.py")]
    assert scanner.feed("[SEND:/a.py] second") == []


def test_scanner_marker_split_across_feeds():
    scanner = SendMarkerScanner()
    assert scanner.feed("here is [SEND:/tm") == []
    assert scanner.feed("p/out.py] end") == [FileChunk("/tmp/out.py")]


def test_scanner_third_marker_after_trailing_text_regression():
    """A later marker must still be detected after an earlier feed left trailing text.

    The scan pointer must advance by ``base + match.end()`` (base = scan start),
    not ``orig_len + match.end()``; otherwise it overshoots by the trailing-text
    length and slices a subsequent marker mid-token, missing it.
    """
    scanner = SendMarkerScanner()
    assert scanner.feed("[SEND:/a.py]TAIL") == [FileChunk("/a.py")]
    assert scanner.feed("[SEND:/b.py]") == [FileChunk("/b.py")]
    assert scanner.feed("[SEND:/c.py]") == [FileChunk("/c.py")]


def test_scanner_marker_split_inside_keyword():
    """A split inside the literal ``[SEND:`` keyword must still be detected.

    The existing split test cuts inside the *path*, which survives even a scanner
    that retains only a short tail. Cutting between ``[SE`` and ``ND:`` is what
    actually exercises the lookbehind: the retained window must reach back to the
    ``[`` that opens the pending marker.
    """
    scanner = SendMarkerScanner()
    assert scanner.feed("report ready [SE") == []
    assert scanner.feed("ND:/tmp/r.pdf] done") == [FileChunk("/tmp/r.pdf")]


def test_scanner_marker_split_one_char_at_a_time():
    """Feeding a marker one character at a time must still yield the FileChunk."""
    scanner = SendMarkerScanner()
    out: list[FileChunk] = []
    for char in "prefix text [SEND:/tmp/drip.txt] suffix":
        out.extend(scanner.feed(char))
    assert out == [FileChunk("/tmp/drip.txt")]


def test_scanner_long_path_split_across_many_feeds():
    """A path longer than any fixed lookbehind window must survive splitting.

    ``SEND_RE``'s path class ``[^\\]\\n]*?`` is unbounded, so a scanner that keeps
    only a constant-size tail would drop the opening ``[`` of this marker and miss
    it. The retained window has to be derived from where a match can still begin,
    not from a guessed constant.
    """
    path = "/tmp/" + "d" * 4000 + ".bin"
    marker = f"[SEND:{path}]"
    scanner = SendMarkerScanner()
    out: list[FileChunk] = []
    for index in range(0, len(marker), 16):
        out.extend(scanner.feed(marker[index : index + 16]))
    assert out == [FileChunk(path)]


def test_scanner_scan_pointer_advances_without_markers():
    """No-marker streams must mark text as settled, not re-scan it every feed.

    Guards the quadratic-rescan defect: a scan pointer assigned only inside the
    match loop makes a plain reply stream re-scan the whole accumulated buffer
    on every ``feed()`` — O(n^2) in the number of deltas.
    """
    scanner = SendMarkerScanner()
    for _ in range(5):
        scanner.feed("x" * 32)
    assert scanner._scanned == 160
    assert scanner._pending == ""


def test_scanner_buffer_stays_bounded_as_stream_grows():
    """Retained buffer must not grow with stream length.

    This is the invariant that makes ``feed()`` linear overall: both the regex
    scan and the string copy are proportional to the retained tail, so the tail
    has to stay bounded while the stream does not.
    """
    scanner = SendMarkerScanner()
    for _ in range(50):
        scanner.feed("plain text with no markers at all. ")
    assert len(scanner._pending) <= 64, f"retained tail grew to {len(scanner._pending)}"
    assert scanner._scanned == 50 * len("plain text with no markers at all. ")


def test_scanner_buffer_bounded_even_with_stray_brackets():
    """A stray ``[`` in prose must not pin the buffer for the rest of the stream.

    ``[`` is ordinary prose (markdown links, code snippets), so treating every one
    as a possibly-pending marker would retain everything after the first bracket
    and re-create the quadratic behaviour on realistic model output.
    """
    scanner = SendMarkerScanner()
    for _ in range(200):
        scanner.feed("see [1] and [2] for details, plus some filler text. ")
    assert len(scanner._pending) <= 64, f"retained tail grew to {len(scanner._pending)}"


def test_scanner_ignores_empty_path_marker():
    """An empty ``[SEND:]`` is a model typo, not a transfer request.

    The channel does not filter empty FileChunk paths: a channel's ``_send_file`` would start an
    upload with an empty source path. So empty paths must be dropped at decode time.
    """
    scanner = SendMarkerScanner()
    assert scanner.feed("oops [SEND:] nothing here") == []


def test_scanner_ignores_whitespace_only_path_marker():
    scanner = SendMarkerScanner()
    assert scanner.feed("oops [ SEND:   ] nothing here") == []


def test_scanner_still_detects_real_path_after_empty_marker():
    """An empty marker must not consume the scan pointer; a later real marker is still found."""
    scanner = SendMarkerScanner()
    assert scanner.feed("[SEND:] then [SEND:/real.py] end") == [FileChunk("/real.py")]


def test_iter_send_paths_yields_path_and_match_end():
    text = "a [SEND:/x.py] b"
    assert list(iter_send_paths(text)) == [("/x.py", text.index("]") + 1)]


def test_iter_send_paths_skips_empty_and_keeps_order():
    paths = [path for path, _ in iter_send_paths("[SEND:/a] [SEND:] [SEND:/b]")]
    assert paths == ["/a", "/b"]


def test_iter_send_paths_unclosed_marker_does_not_swallow_next_line():
    """An unclosed ``[SEND:`` must not eat the real marker on a later line.

    The path class excludes ``\\n`` for this reason: with a newline-permissive
    class the first (unclosed) marker matches all the way to the ``]`` below,
    losing ``/tmp/report.pdf`` and handing ``_send_file`` a multi-line string.
    """
    text = "结果如下 [SEND: 写错了\n真正的文件是 [SEND:/tmp/report.pdf]"
    assert [path for path, _ in iter_send_paths(text)] == ["/tmp/report.pdf"]


# ── boundaries: where a marker can be cut, repeated, or left open ──────────────

_SPLIT_TEXT = "前文[SEND:/w/a b.pdf]后文"


@pytest.mark.parametrize("cut", range(len(_SPLIT_TEXT) + 1))
def test_marker_split_at_every_index(cut: int) -> None:
    """Cut the text at every offset into two feeds: exactly one ``FileChunk`` comes out.

    Covers a cut before ``[``, inside the keyword, between ``:`` and the path, inside the
    path (including the space in ``a b.pdf``), before ``]``, right after it, and both
    degenerate cuts (everything in one feed, an empty first or second feed).
    """
    scanner = SendMarkerScanner()
    out = [*scanner.feed(_SPLIT_TEXT[:cut]), *scanner.feed(_SPLIT_TEXT[cut:])]
    assert out == [FileChunk("/w/a b.pdf")]


@pytest.mark.parametrize("cut", range(len(_SPLIT_TEXT) + 1))
def test_marker_split_at_every_index_is_emitted_once_when_repeated(cut: int) -> None:
    """The same cut, with the marker sent a second time afterwards: still one ``FileChunk``."""
    scanner = SendMarkerScanner()
    out = [*scanner.feed(_SPLIT_TEXT[:cut]), *scanner.feed(_SPLIT_TEXT[cut:]), *scanner.feed(_SPLIT_TEXT)]
    assert out == [FileChunk("/w/a b.pdf")]


@pytest.mark.parametrize("cut", range(len("[SEND:/w/a.pdf][SEND:/w/b.pdf]") + 1))
def test_two_adjacent_markers_split_at_every_index(cut: int) -> None:
    """Two back-to-back markers cut anywhere: both come out, in order, each once."""
    text = "[SEND:/w/a.pdf][SEND:/w/b.pdf]"
    scanner = SendMarkerScanner()
    out = [*scanner.feed(text[:cut]), *scanner.feed(text[cut:])]
    assert out == [FileChunk("/w/a.pdf"), FileChunk("/w/b.pdf")]


def test_repeated_path_in_separate_feeds() -> None:
    """A path already emitted is not emitted again, however the repeat is delivered."""
    scanner = SendMarkerScanner()
    assert scanner.feed("first [SEND:/w/a.pdf] done") == [FileChunk("/w/a.pdf")]
    assert scanner.feed("again [SEND:/w/a.pdf] done") == []
    # The repeat arrives split across two feeds.
    assert scanner.feed("and [SEND:/w") == []
    assert scanner.feed("/a.pdf] once more") == []
    # Whitespace and case variants of the same marker are the same path.
    assert scanner.feed("[ send : /w/a.pdf ]") == []
    # A different path after the repeats is still new.
    assert scanner.feed("[SEND:/w/b.pdf]") == [FileChunk("/w/b.pdf")]
    assert scanner.feed("[SEND:/w/a.pdf][SEND:/w/b.pdf]") == []


def test_trailing_incomplete_marker_yields_no_file_chunk() -> None:
    """A stream that ends inside ``[SEND:/w/a`` produces no ``FileChunk``.

    The scanner only decodes; it has no flush and never turns an open marker into a file.
    The text itself is not the scanner's to keep or drop: ``ChannelCore`` forwards every
    content delta as text before and independent of scanning, so the unfinished marker
    reaches the user as plain text (pinned in ``test__core.py``).
    """
    scanner = SendMarkerScanner()
    assert scanner.feed("done. [SEND:/w/a") == []
    assert scanner.feed(" still going") == []
    assert scanner._pending.startswith("[SEND:/w/a"), "the open marker is held while it can still close"


def test_incomplete_marker_does_not_swallow_a_later_closed_one() -> None:
    """``[SEND:/w/a`` left open, then a newline, then a real marker: only the real one is a file."""
    scanner = SendMarkerScanner()
    assert scanner.feed("oops [SEND:/w/a") == []
    assert scanner.feed("\nreal [SEND:/w/b.pdf]") == [FileChunk("/w/b.pdf")]
