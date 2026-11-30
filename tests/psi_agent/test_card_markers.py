"""``is_silent_reply``: the single check for "this turn needs no reply".

``NO_REPLY`` is an **internal sentinel**: the model uses it to say it has nothing to say, and every channel, including
the web app, should swallow it. It must be recognized precisely. Too wide and answers that merely mention the token are
swallowed (the model prints the literal when explaining it, pasting config or writing test cases); too narrow
and a whole screen of ``NO_REPLY`` leaks to the user (the web page opens an empty turn whose bubble is full of
``NO_REPLY``).

Three boundaries, each matching a real input:

* the whole text is only the sentinel (surrounding whitespace/newlines allowed): silent;
* it sits mid-sentence or has other text around it: **not** silent, shown as is;
* different case (``no_reply``): not silent, that is human text and not the sentinel.
"""

from __future__ import annotations

import pytest

from psi_agent._card_markers import SILENT_REPLY, is_silent_reply


def test_the_token_is_the_documented_literal() -> None:
    """The sentinel literal itself: every channel reuses it, so changing one character breaks both."""
    assert SILENT_REPLY == "NO_REPLY"


@pytest.mark.parametrize(
    "text",
    [
        "NO_REPLY",
        " NO_REPLY ",
        "\nNO_REPLY\n",
        "  \n\t NO_REPLY \t\n  ",
    ],
)
def test_whole_reply_is_silent_even_with_surrounding_whitespace(text: str) -> None:
    """The whole text (after trimming whitespace) is the sentinel, including the newline models often add."""
    assert is_silent_reply(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "NO_REPLY 另外还有一句话",
        "前缀 NO_REPLY",
        "前缀 NO_REPLY 后缀",
        "NO_REPLYX",
        "XNO_REPLY",
        # A different case is human text, not the sentinel.
        "no_reply",
        "No_Reply",
        # Empty or whitespace-only is never "silent": it means nothing was said and takes the other fallback
        # (empty turn).
        "",
        "   \n\t ",
    ],
)
def test_anything_else_is_not_silent(text: str) -> None:
    """A substring does **not** count as silent: too wide would swallow a normal answer whole."""
    assert is_silent_reply(text) is False
