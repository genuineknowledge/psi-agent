"""The ``NO_REPLY`` silent-reply token, shared by every layer that shows replies.

A turn whose whole reply is ``NO_REPLY`` needs no answer; channels in
``suppress_silent_reply`` mode and the Gateway's web view both swallow it. A
private copy on each side drifts, and then one surface stays silent while
another sends a bare "NO_REPLY" into a chat. One definition here, imported by
every side.
"""

from __future__ import annotations

# In ``suppress_silent_reply`` mode the channel swallows this token as "no
# reply needed".
SILENT_REPLY = "NO_REPLY"


def is_silent_reply(text: str) -> bool:
    """A turn needs no reply only when the **whole** reply is ``NO_REPLY``.

    The test is deliberately on the **whole** text (strict equality after
    ``strip()``), not substring containment: when the model mentions this token
    inside a normal answer (explaining why a cyber pet stays silent, pasting a
    config snippet, writing a test case) it must still be displayed as usual.
    Conversely, leading and trailing whitespace or newlines do not count as
    content -- ``"\\nNO_REPLY\\n"`` is silent too.

    Pulled out into its own function rather than each layer writing
    ``text.strip() == SILENT_REPLY``: this is the one shared check, so every
    caller treats a ``NO_REPLY``-only turn the same way. Separate copies drift
    apart, and then one surface stays silent while another shows ``NO_REPLY``
    as text.
    """
    return text.strip() == SILENT_REPLY
