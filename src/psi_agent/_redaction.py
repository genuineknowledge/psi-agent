"""Credential redaction for anything that gets logged or shown to a user.

An invalid configuration has to be redacted *before* it reaches the log.
``session/side_effects.py`` also redacts, for side-effect cards; the two pieces
that are not card-specific -- which key names look sensitive, and
which value shapes look like credentials -- live here so both callers share one
definition. Two copies would drift, and the copy that drifts is the one that leaks.

What this does **not** try to be: a guarantee. A key with an unguessable name holding a
value in no recognised shape still gets through. So secrets should be kept out of the
snapshot in the first place -- redaction is the backstop for the paths that
handle a config before anything has validated it.
"""

from __future__ import annotations

import re
from typing import Any

#: Placeholder written in place of a redacted value.
REDACTED = "<redacted>"

#: Key-name fragments that mark a value as not-for-logging. Matched as substrings against
#: the lowercased key, so ``provider_api_key`` and ``apiKey``-after-lowering both hit.
SENSITIVE_KEY_HINTS: tuple[str, ...] = (
    "secret",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "credential",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
)

#: Config-only key names, matched **exactly** rather than as substrings.
#:
#: ``token`` is not in the shared list above because the list is matched as a substring,
#: and ``token`` would then also hide counts such as ``max_context_tokens``. Side-effect
#: receipts hide every ``*token*`` key themselves (``session/side_effects.py``).
#:
#: And it is exact-match here because substring matching redacted
#: ``max_context_tokens: -1`` -- a plain integer with no secret in it. A hint list is a
#: guess about names, so the blunter the hint, the tighter the match has to be.
_CONFIG_ONLY_KEYS: frozenset[str] = frozenset({"token", "tokens"})

#: Value shapes that look like credentials regardless of the key they sit under -- for
#: free text (an exception message, a shell command) where there is no key to inspect.
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
    # The group is empty on purpose: there is no label to keep, but every pattern here
    # must expose group(1) because ``redact_text`` substitutes with it.
    re.compile(r"()\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)((?:access_|refresh_)?token\s*[=:]\s*)[^\s,;&]+"),
    re.compile(r"(?i)((?:secret|password|passwd|cookie|api[_-]?key)\s*[=:]\s*)[^\s,;&]+"),
)


def redact_text(text: str) -> str:
    """Strip credential-shaped fragments from free text.

    Each pattern keeps its leading group (``Bearer ``, ``token=``) so the reader can still
    tell *what* was removed, which is the difference between a log line that is useless
    and one that says "a token was here".
    """
    out = text
    for pattern in SECRET_VALUE_PATTERNS:
        out = pattern.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    return out


def is_sensitive_key(key: str) -> bool:
    """Whether a mapping key's *name* means its value must not be logged.

    Shared hints match as substrings; ``_CONFIG_ONLY_KEYS`` must match the whole name.
    """
    lowered = key.lower()
    if lowered in _CONFIG_ONLY_KEYS:
        return True
    return any(hint in lowered for hint in SENSITIVE_KEY_HINTS)


def redact_config(value: Any) -> Any:
    """Recursively copy *value*, replacing anything credential-shaped.

    Built for logging a config the program has just failed to make sense of, so it must
    cope with whatever YAML produced: nested mappings, lists, non-string keys, scalars.

    Keys are redacted by **name** and strings by **shape**, because a config fails on both
    paths -- ``api_key: sk-...`` is caught by the name, while a stray ``Bearer ...`` inside
    a ``base_url`` is caught by the shape.
    """
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            # Only a *string* under a sensitive name is a credential. Redacting the
            # others loses information for nothing: a bool or an int cannot hold a key,
            # and a nested mapping still needs walking rather than flattening.
            if isinstance(key, str) and is_sensitive_key(key) and isinstance(item, str):
                # Keep the key, drop the value: which field was wrong is the useful half
                # of the message, and it is not the secret half.
                out[key] = REDACTED
            else:
                out[key] = redact_config(item)
        return out
    if isinstance(value, (list, tuple)):
        redacted = [redact_config(item) for item in value]
        return tuple(redacted) if isinstance(value, tuple) else redacted
    if isinstance(value, str):
        return redact_text(value)
    return value
