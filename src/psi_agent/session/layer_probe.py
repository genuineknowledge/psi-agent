"""The layer-source probe -- which root each kind of content actually came
from, one line per kind.

**Read-only**: this module takes no part in lookup and changes no load result,
it only reports what already happened. It exists because the most dangerous
failure mode of multi-root content loading is not an error but **silently
seeing only one layer** -- after three content roots are configured, skills /
triggers / systems / config still read a single directory, with no error, counts
that look normal, and the feature apparently working. Such a failure has no
check to speak of; it can only be inferred backwards from behaviour, and
inferring backwards at runtime means something has already gone wrong.

The same shape has bitten before:

* ``_collect_skill_dirs`` swallowed exceptions with
  ``contextlib.suppress(OSError)``, returning an empty list when a layer was
  read-only or unreadable, which is completely indistinguishable from "that
  layer never had any content".
* ``read_manifest`` returned ``None`` with no log line when the manifest did not
  exist, so "the manifest never arrived" silently fell back to exposing
  everything, and the only clue was one number on an unrelated info line.

So the point of the check here is not "is the total right" but **being able to
tell "a layer is empty" apart from "a layer does not exist"**. That is why
``roots_declared`` and ``roots_seen`` are reported separately: 3 declared but
only 1 seen means the layering never took effect; 3 declared, 3 seen, and two of
them counting 0 means those two layers genuinely have no content. The first is a
defect and the second is a fact, and merging them into one number makes them
impossible to tell apart again.

The shape matches ``agent.py``'s ``tools_exposed=NN of NN`` line: a single line,
``key=value``, greppable, with the numbers right after the prefix, so that
"grep and count after a release" is the check itself, with no extra tooling.
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

# One uniform log prefix, ``layer_source``: when verifying a release, grepping
# a single word pulls out all four kinds of content at once, instead of having
# to remember four different wordings.
_PREFIX = "layer_source"


def report(
    kind: str,
    *,
    roots_declared: int,
    per_root: list[tuple[str, int]],
    chosen: str = "",
) -> None:
    """Report the layer sources for the *kind* of content.

    *roots_declared* is how many roots were **declared**; *per_root* is the
    ``(layer name, entry count)`` pairs actually **seen**. Keeping the two apart
    is the entire point of this module -- see the module docstring: 3 declared
    with 1 seen means the layering never took effect, while 3 declared with 3
    seen and two of them at 0 means those two layers have no content, and
    collapsing that into one number makes them indistinguishable.

    *chosen* is for single-valued content (systems / config, the kind where the
    question is "who won" rather than "how many were merged") and gives the name
    of the layer actually in effect; leave it empty for content with merge
    semantics.

    It deliberately neither raises nor validates: the probe itself must never
    become a new source of failure. Whether the numbers are right is for the
    person reading the log to judge; this only reports them faithfully.
    """
    seen = len(per_root)
    total = sum(count for _, count in per_root)
    detail = " ".join(f"{name}={count}" for name, count in per_root) or "(none)"
    tail = f" chosen={chosen}" if chosen else ""
    logger.info(f"{_PREFIX} {kind}: {total} from {seen} of {roots_declared} roots [{detail}]{tail}")


def root_name(path: Path | str, declared: dict[str, Path] | None = None) -> str:
    """The layer name for *path*; falls back to the directory name when it
    cannot be identified.

    The identity is the layer name, not the path -- the same convention as
    ``content_roots.ContentRoot.layer_id`` (the same content mounted at a
    different path is still the same layer). *declared* gives the known layer
    name to path mapping; in a single-root world (no content root declared at
    all) pass None, and it falls back to the directory name, which keeps the log
    readable.
    """
    target = Path(str(path))
    for name, root in (declared or {}).items():
        if Path(str(root)) == target or Path(str(root)) in target.parents:
            return name
    return target.name or str(target)
