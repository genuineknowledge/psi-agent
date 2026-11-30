"""Heading convention for a failed turn's receipt: Session appends it, Channel strips duplicates.

The heading is the only anchor both sides share. :func:`split` recognizes it in every
supported language because the producing and consuming processes may run in
different languages.
"""

from __future__ import annotations

from psi_agent.i18n import SUPPORTED_LANGUAGES, language_from_env, t

_HEADING_KEY = "receipt.heading"
_SEPARATOR = "\n\n"

RECEIPT_HEADINGS: tuple[str, ...] = tuple(dict.fromkeys(t(_HEADING_KEY, code) for code in SUPPORTED_LANGUAGES))
RECEIPT_HEADING = t(_HEADING_KEY)


def heading(language: str | None = None) -> str:
    """The receipt heading for *language* (default: the process language)."""
    return t(_HEADING_KEY, language or language_from_env())


def append(text: str, receipt: str) -> str:
    """Attach the receipt after a failure message; returns ``text`` unchanged when there is no receipt."""
    body = (text or "").rstrip()
    block = (receipt or "").strip()
    if not block:
        return text
    if not body:
        return block
    return f"{body}{_SEPARATOR}{block}"


def split(text: str) -> tuple[str, str]:
    """Split into ``(failure message, receipt)``; ``(text, "")`` when no receipt is found.

    Only a heading appended at the end counts (``rfind``): the failure message may
    be partial model output that happens to contain the heading.
    """
    if not text:
        return "", ""
    for head in RECEIPT_HEADINGS:
        if text.startswith(head):
            return "", text
    idx = max(text.rfind(_SEPARATOR + head) for head in RECEIPT_HEADINGS)
    if idx < 0:
        return text, ""
    return text[:idx].rstrip(), text[idx + len(_SEPARATOR) :]


def strip(text: str) -> str:
    """Drop the trailing receipt and keep only the failure message."""
    return split(text)[0]


__all__ = ["RECEIPT_HEADING", "RECEIPT_HEADINGS", "append", "heading", "split", "strip"]
