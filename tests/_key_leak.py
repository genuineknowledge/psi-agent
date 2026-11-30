"""Leak probe for synthetic provider keys.

The ``api_key_tail`` ruling keeps the last 4 characters of an own key on the wire, so
a plain ``marker not in text`` check is not enough: the tail of ``REVIEW-SYNTHETIC``
(``ETIC``) is itself a substring of it. The probe therefore asks a stricter question:
does *any* fragment longer than 4 characters appear? The full key is the longest such
fragment, so one scan covers both.
"""

from __future__ import annotations

TAIL_LEN = 4


def leaked_fragments(text: str, secret: str, *, longer_than: int = TAIL_LEN) -> list[str]:
    """Every distinct substring of *secret* longer than *longer_than* that occurs in *text*."""
    found: list[str] = []
    for length in range(longer_than + 1, len(secret) + 1):
        for start in range(len(secret) - length + 1):
            fragment = secret[start : start + length]
            if fragment in text and fragment not in found:
                found.append(fragment)
    return found
