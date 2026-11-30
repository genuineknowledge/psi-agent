"""Tombstones -- the cross-layer convention for "this name is disabled in this
layer".

Layered lookup is nearest-wins (see ``content_roots``), so there is exactly one
way to "delete content in a read-only layer": put a **disable marker** with the
same name in a writable layer and let nearest-wins make it beat the copy
underneath. Actually deleting the file in the read-only layer raises ``OSError``
outright under a read-only mount, and "deleted, but the lower copy popped back
up" is an even worse shape -- the user sees the delete succeed while the content
is still in the prompt.

**Why its own module**: this single convention has four parties that need to
know it, spread across two packages -- ``trigger_registry`` (the src side
reading triggers), ``system._build_skills_index`` (the agent package reading the
skills index), pack code reading layered rule
files, and ``_content_layers`` (the agent package
writing them). Four separate copies of ``header.get("psi_deleted")`` will
eventually diverge on one of those branches, and the symptom of divergence is
"the tombstone does not take effect for one consumer" -- gone from the index but
the guardrail rule still enforced, silently, and wrong in the most expensive
direction.

**Why a key in the frontmatter rather than a ``.tombstone`` marker file**: a
tombstone has to travel exactly the same lookup path as the content, which is
the only way to guarantee that "the tombstone takes effect" and "an override
takes effect" are true or false together. A directory with the same name plus a
file with the same name (``SKILL.md`` / ``TRIGGER.md``) is naturally swallowed
by the existing nearest-wins merge, which hides the lower copy; a separate file
name instead requires every consumer to remember an **extra** tombstone check on
top of the merge, and missing one place gives you a silently broken consumer.
"""

from __future__ import annotations

from typing import Any

#: The frontmatter / YAML header key. It carries the ``psi_`` prefix because it
#: shares a namespace with the business fields users write: a generic name like
#: ``deleted`` could easily be used by some skill as its own field, and then a
#: perfectly ordinary piece of content would be mistaken for a tombstone and
#: disappear entirely.
TOMBSTONE_KEY = "psi_deleted"

#: The values that count as true. Deliberately narrowed to these rather than
#: Python truthiness: YAML parses a bare ``true`` into a bool, while the
#: hand-written ``key: value`` parser used for skills only ever produces
#: strings, and both sides have to reach the same answer.
_TRUE_TEXT = frozenset({"true", "1", "yes", "on"})


def is_tombstone(header: dict[str, Any] | None) -> bool:
    """Whether *header* marks the content as disabled.

    ``None``, a missing key, or a value outside the allow-list all mean "not a
    tombstone" -- that is, content is treated as content by default. The
    opposite default (treating anything unparseable as a tombstone) would make a
    skill with corrupt frontmatter vanish silently, and a corrupt frontmatter
    has already existed in git once.
    """
    if not header:
        return False
    value = header.get(TOMBSTONE_KEY)
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in _TRUE_TEXT
