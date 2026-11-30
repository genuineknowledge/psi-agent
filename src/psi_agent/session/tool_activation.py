"""Turn a successful ``tool_describe`` into a real schema in the next round.

``tool_exposure`` narrows *discovery*: dispatch resolves any registered name
through ``ToolRegistry.get()``, so a tool left out of the ``tools`` array can
still run.  The model, however, picks functions from the array it was handed.
A ``tool_describe`` reply is text; it teaches the model a name without putting
that name in the function list.  With the narrowed array a model can work around
the target tool with ``read`` / ``bash`` even after describing exactly that tool,
while the same model calls the same tool first under the un-narrowed array.

So describe needs a second half.  This module owns the one sanctioned mutation
of the array: once a describe succeeds, the tool's schema is appended for the
rest of the Session.  It is a mutation on purpose, and it is the only one —
``ToolDefsCache`` freezes the base so a tool file appearing mid-Session cannot
rewrite the prefix, while activation moves the array exactly once per tool the
model explicitly asked to see.

The cost is one re-prefill per newly activated tool, paid on the next round.
The array starts at the narrowed size rather than the full surface, so what is
paid is proportional to what the model actually wanted to use — and because
activated names are appended in sorted order, a Session with a given set of
activations sends byte-identical arrays from then on.

Activation is keyed on ``tool_describe`` alone, not ``tool_search``: a search
returns up to 20 candidates (and sometimes none of them is the tool the
user needs), so activating its results would pull a list of
schemas in on speculation — the narrowing this feature exists to preserve.  A
describe is the model saying "this one".
"""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping
from typing import Any, Protocol

from loguru import logger

from psi_agent.session.tool_defs import build_tool_defs

ACTIVATION_ENV = "PSI_TOOL_ACTIVATION"
"""The outage switch.  Unset means on; ``off`` keeps the pre-activation
behaviour for comparison or rollback without a revert.  Same shape as
``PSI_TOOL_EXPOSURE``: a deployment-level property read once per Session."""

DESCRIBE_TOOL = "tool_describe"
"""The only function whose result can activate another one."""

_TRUTHY = frozenset({"1", "true", "on", "yes"})
_FALSY = frozenset({"0", "false", "off", "no"})


class _ToolLike(Protocol):
    name: str
    description: str
    parameters: dict[str, Any]


def activation_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether a successful describe may extend this Session's array.

    Unrecognised values warn and mean *on*, matching ``tier_from_env``: a typo
    in a deployment's env must not quietly disable the bridge this feature is.

    Read once per Session (``SessionAgent.__init__``), because the array it
    affects is itself assembled once and then held still; re-reading would
    produce a switch that appears to do nothing mid-Session.
    """
    source = os.environ if env is None else env
    raw = source.get(ACTIVATION_ENV, "").strip().lower()
    if not raw:
        return True
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    logger.warning(f"Unknown {ACTIVATION_ENV}={raw!r}; activating (valid: on, off)")
    return True


def described_tool_name(func_name: str, args: Mapping[str, Any], result: str) -> str | None:
    """The tool a ``tool_describe`` call successfully described, else ``None``.

    The reply's first line is the contract: the tool's own file emits
    ``Tool: <name>\\nFile: ...`` for a hit and ``(no tool named ...)`` for a miss.
    Matching on the prefix rather than ``name in result`` is deliberate — a
    not-found reply lists suggestions, and any of those names appearing in the
    text must not be read as a hit.

    If the reply names a different tool than the argument (a renamed tool, or a
    future format change), nothing is activated: the argument is what the model
    asked for, but the reply is what it was actually shown, and activating the
    wrong one would hand it a definition it never read.
    """
    if func_name != DESCRIBE_TOOL:
        return None
    name = str(args.get("name", "")).strip()
    if not name:
        return None
    if not result.startswith(f"Tool: {name}\n"):
        return None
    return name


def merge_activated(base: list[dict[str, Any]], activated: Mapping[str, _ToolLike]) -> list[dict[str, Any]]:
    """*base* followed by the schemas of every activated tool not already in it.

    Appended in name order, not request order: the array is part of the upstream
    prefix-cache key, and two rounds that activate the same set must serialise
    to the same bytes even if the model described them in another order.

    Deep-copied because ``build_tool_defs`` puts ``tool.parameters`` in by
    reference, and the request path owns and may edit the array it is handed
    (``ToolDefsCache`` makes the same copy for the same reason).  Without this,
    one round's edit would rewrite what every later round advertises.
    """
    base_names = {d["function"]["name"] for d in base}
    extra = [
        copy.deepcopy(build_tool_defs({name: activated[name]})[0])
        for name in sorted(activated)
        if name not in base_names
    ]
    return base + extra
