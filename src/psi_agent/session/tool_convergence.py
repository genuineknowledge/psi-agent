"""Stop a tool from being re-called forever, and tell the model why.

A search tool could be called many times in a row with reworded keywords
until the upstream refuses with a quota error.  Nothing in the loop is broken: every
call is well-formed, every result is an honest "no matches", and the model
does the only thing it can with that -- try different wording.  The missing
piece is not a cap on calls; it is that **an empty result and an exhausted
search look identical to the model**.

So the fix is a statement, not a silence.  Past the threshold the call is not
dispatched, and the string that takes its place says so: which tool, how many
attempts, that this particular call did **not** run, and what to do instead.
A blank result here would be actively worse than no limit at all -- the model
would read it as "still nothing" and reword once more, which is the exact loop
being closed.  This is the same reasoning
`history_display.truncate_tool_result` already records for truncation: a cut
that does not announce itself gets answered from partial data.

Three refusal counters, because the runaway patterns have three shapes, plus one
**observe-only** counter for a fourth shape (no refuse yet):

- **Consecutive futility, keyed by tool name.**  Rewording defeats any
  argument-keyed counter -- that is what "many calls with reworded terms" means.
  Only the tool name is stable across the retries, so that is the key.
- **Verbatim repetition, keyed by tool name and arguments.**  Re-issuing a call
  that already ran cannot produce a new answer; here the arguments are the
  point, and the count is kept whether or not the result was productive.
- **Call-surface errors, keyed to the turn.**  ``Tool not found`` / illegal
  JSON args / ``unexpected keyword`` while *inventing* names in a plausible
  prefix family (``browser_*`` and friends) resets every per-tool streak; a
  turn-level counter is what stops that family of idle loops.
- **Retry-after-info, keyed by tool name (record only).**  A non-empty /
  non-error result came back, then the model called the **same** tool again.
  That is the implicit "prior result was not enough" signal.  Legitimate
  polling looks the same, so this counter does **not** refuse yet -- it only
  logs and exposes :meth:`ToolCallConvergence.retry_after_info_count` for a
  future gate.

**Scope is one turn.**  The tracker is created per `run()` and dies with it, so
counters cannot leak between unrelated questions -- and a user who follows up
with "try again" gets a real attempt rather than a refusal inherited from
earlier.  What this does *not* cover is a model that spreads the same futile
search across many turns; that volume is `max_tool_rounds`' account, not this
module's.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

UNPRODUCTIVE_LIMIT = 5
"""Consecutive empty / failed results from one tool before its next call is refused.

Above the useful range of retrying and well below a runaway.  Rewording a query
a few times is ordinary research behaviour and stays untouched; the runaway
pathology runs to hundreds of calls.  The limit counts *consecutive* futility, so a tool that
starts producing results gets a clean slate (see
:meth:`ToolCallConvergence.record`).  Five is an interim value
(raised from 4 when REPEAT was tightened to 3); revisit with live distributions.
"""

REPEAT_LIMIT = 3
"""Identical (tool, arguments) attempts allowed before the next one is refused.

Higher than a bare 1, deliberately: a repeat is not always pointless.  Tools
here poll external state (a shared document that is being edited, a background
process that is still running, meeting transcripts still generating), so a
couple of identical calls can legitimately return something new.  Three is
enough headroom for that; a fourth identical call is treated as a stuck process
or a model that is not reading prior results.
"""

CALL_SURFACE_ERROR_LIMIT = 2
"""Turn-level cap on *call-surface* failures (wrong tool name / invalid args).

Unlike :data:`UNPRODUCTIVE_LIMIT`, this counter is **not** keyed by tool name:
inventing ``<prefix>_user_get`` then ``<prefix>_user_search`` would otherwise
reset every streak.  Two such failures in one turn are enough evidence the model is
guessing names or parameters; further calls are refused until it re-reads the
live ``tools`` list / schema (see :data:`CALL_SURFACE_NOTICE`).
"""

# No RETRY_AFTER_INFO_LIMIT yet: counting only.  Polling and "non-empty but
# useless" retries share this shape; a refuse threshold needs a separate design.

REFUSAL_PREFIX = "[Call not executed]"
"""Sentinel opening refusal notices, so a notice can be recognized as one.

Serves the same purpose as ``history_display._TRUNCATION_MARKER``: a string this
module produced must be identifiable when it comes back, because it travels as
an ordinary tool result and is indistinguishable from one by shape.  Two
consumers -- :func:`is_refusal_notice` (which keeps refusals out of the
counters) and operators grepping histories for refused calls.
"""

UNPRODUCTIVE_NOTICE = (
    f"{REFUSAL_PREFIX} Tool {{name}} returned nothing usable {{count}} times in a row "
    "(empty results or failures), so this call was not sent and there is no new data below. "
    "This does not mean another search came up empty: the system stopped calling this tool, "
    "and no further call to it will run this turn, so rewording the query again only spins. "
    "Use another tool or another source, or tell the user nothing was found and ask for more specific leads."
)
"""Sent in place of a refused call after repeated futility.

Every clause is load-bearing.  "not executed" and "was not actually sent" keep the
model from reading this as another empty hit; "this does not mean another search
also came up empty" names the wrong inference explicitly, because that inference
is what produces the runaway; "no further call to it will run this turn" states the
actual scope of the gate (a refused call is never recorded, so nothing can clear the
streak before the turn ends) instead of predicting what a search would return, which
the gate cannot know; and the last sentence gives the two exits that exist
-- change source, or report back -- so the model is not left to invent a third by
rewording again.
"""

REPEAT_NOTICE = (
    f"{REFUSAL_PREFIX} {{name}} was already called {{count}} times with exactly these arguments, "
    "so this call was not sent. These arguments will not run again this turn; the earlier results "
    "are still in the history above, so use them, or try different arguments or another tool."
)
"""Sent in place of a refused verbatim repeat.

States the limit and its scope (this argument set, the rest of this turn) and does
**not** claim the result would be the same: :data:`REPEAT_LIMIT` exists precisely
because some tools poll external state, so "same arguments, same answer" is false
for them.  Points at the earlier results rather than describing them: they are
still in the history the model is reading, so restating them here would spend
budget to say something twice.
"""

#: Deployment-specific hint inserted into the call-surface notice.  The kernel
#: default is **empty**: which tool-name families a model tends to invent is a
#: property of the deployment's tool set, not something the kernel can guess.
#: A deployment injects its own sentence through this variable;
#: the notice reads correctly without it (see :data:`CALL_SURFACE_NOTICE`).
DOMAIN_HINTS_ENV = "PSI_TOOL_CONVERGENCE_DOMAIN_HINTS"
DEFAULT_DOMAIN_HINTS = ""


def domain_hints_from_env() -> str:
    """The deployment's hint, normalized to end with ``"; "`` when non-empty.

    ``.strip()`` is deliberate (an env value picked up from a shell / compose
    file carries stray whitespace), but the hint is interpolated **mid-sentence**
    in :data:`CALL_SURFACE_NOTICE`, so stripping alone would glue it to the next
    clause (``…);browser MCP …`` with the separating space eaten).  Re-appending
    the separator here keeps the rendered notice byte-identical whether the
    value arrives with or without its trailing ``"; "``.
    """
    raw = os.environ.get(DOMAIN_HINTS_ENV)
    hint = DEFAULT_DOMAIN_HINTS if raw is None else raw.strip()
    if not hint:
        return ""
    return hint if hint.endswith("; ") else f"{hint.rstrip('; ')}; "


CALL_SURFACE_NOTICE = (
    f"{REFUSAL_PREFIX} {{count}} calls this turn failed because the **tool name does not exist or the "
    "arguments are invalid** (Tool not found / arguments not a JSON object / unexpected keyword, etc.). "
    "This call was not sent, and no further tool call will run this turn, including correct ones; "
    "the next user message starts a new turn. "
    "Stop calling tools: check the exact tool and parameter names against this request's tools list and "
    "the target tool's parameter schema (or the skill's parameter table), tell the user where you are "
    "stuck, or leave the call for the next turn; "
    "{domain_hints}"
    "browser MCP names go through browser_call; "
    "subagents use only subagent_plan / subagent_wait / subagent_chat. "
    "If still unsure, next turn start with tool_search (if available) or the documented entry point "
    "instead of retrying."
)
"""Turn-level stop after guessed tool names / bad parameters.

Must not read as another empty search hit: it names the failure class and the
recovery action (re-scan the live tool list), which is what stops prefix-family
invention loops that per-tool futility cannot see.

It also says the block covers **every** later call this turn, valid ones included
(:meth:`ToolCallConvergence.refusal_for` returns this notice whatever the name), so
the recovery it describes happens in the user's next turn.  An earlier wording said
"check the names, then call again", which invited a call the gate would refuse.
"""

_EMPTY_JSON_HINTS = ("items", "data", "results", "records", "files", "entities", "matches")
"""Keys whose empty list marks a structurally empty payload.

Tools here answer in JSON, so "no matches" usually arrives as a populated
envelope wrapping an empty collection -- `{"ok": true, "items": []}` is not an
empty string and would pass any length check.
"""

# The Chinese phrases match tool output, not text the kernel writes.
_NO_RESULT_MARKERS = (
    "未找到",
    "没有找到",
    "没有查到",
    "查询无结果",
    "无匹配",
    "no results",
    "no matches",
    "not found",
)
"""Prose forms of the same thing, for tools that answer in text rather than JSON.

Matched case-insensitively against the whole result.  Kept short on purpose: a
loose marker list would classify a real answer that merely *mentions* one of
these phrases as futile, and refusing a working tool is worse than allowing one
extra retry.
"""

_CALL_SURFACE_PARAM_MARKERS = (
    "unexpected keyword",
    "required keyword",
    "missing",
    "got an unexpected",
    "takes no arguments",
    "required positional",
    "arguments must be",
)


def _args_key(args: dict[str, Any]) -> str:
    """Order-independent identity for an argument set.

    `sort_keys` because the model emits JSON objects whose key order varies
    between otherwise identical calls; without it, the same query reordered
    would count as a fresh attempt and the repeat counter would never fire.
    """
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        # Unserializable arguments are rare and never worth failing a turn over;
        # falling back to ``repr`` keeps the key stable within the process.
        return repr(sorted(args.items(), key=lambda kv: kv[0]))


def is_refusal_notice(result: str) -> bool:
    """Whether this string is one of this module's own notices."""
    return result.lstrip().startswith(REFUSAL_PREFIX)


def is_call_surface_error(result: str) -> bool:
    """Whether the failure is a wrong tool name or illegal / mismatched args.

    Distinct from "the tool ran and found nothing": recovery is re-reading the
    live tool list / schema, not rewording a query.  Matched against the strings
    ``SessionAgent`` actually writes for not-found, empty name, bad JSON args,
    and common ``TypeError`` shapes from ``func(**args)``.
    """
    text = result.strip()
    if not text:
        return False
    lowered = text.casefold()
    if "tool '" in lowered and "not found" in lowered:
        return True
    if "empty tool call name" in lowered:
        return True
    if "arguments must be" in lowered:
        return True
    if lowered.startswith("error executing tool"):
        return any(marker in lowered for marker in _CALL_SURFACE_PARAM_MARKERS)
    return False


def is_unproductive_result(result: str) -> bool:
    """Whether a tool result carries no usable data.

    Deliberately covers both "it worked and found nothing" and "it did not
    work": from the caller's side they are the same event -- another attempt
    that moved nothing forward -- and the runaway is driven by the retrying,
    not by which of the two happened.
    """
    text = result.strip()
    if not text:
        return True
    lowered = text.casefold()
    if lowered.startswith("error"):
        return True
    if any(marker in lowered for marker in _NO_RESULT_MARKERS):
        return True
    return _is_empty_json_payload(text)


def _is_empty_json_payload(text: str) -> bool:
    """True for JSON that parses to an empty container or an empty envelope."""
    if not text.startswith(("{", "[")):
        return False
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return False
    if isinstance(parsed, list):
        return not parsed
    if not isinstance(parsed, dict):
        return False
    # ``total: 0`` is checked before the hint keys: a tool can report a count
    # without echoing the (empty) collection at all.
    if parsed.get("total") == 0 or parsed.get("count") == 0:
        return True
    for key in _EMPTY_JSON_HINTS:
        if key in parsed:
            value = parsed[key]
            if isinstance(value, (list, dict)) and not value:
                return True
    return False


@dataclass
class ToolCallConvergence:
    """Per-turn memory of what has already been tried, and to what effect."""

    unproductive_limit: int = UNPRODUCTIVE_LIMIT
    repeat_limit: int = REPEAT_LIMIT
    call_surface_error_limit: int = CALL_SURFACE_ERROR_LIMIT
    domain_hints: str = field(default_factory=domain_hints_from_env)
    _unproductive: dict[str, int] = field(default_factory=dict)
    _attempts: dict[tuple[str, str], int] = field(default_factory=dict)
    _call_surface_errors: int = 0
    _last_had_info: dict[str, bool] = field(default_factory=dict)
    """Whether the latest recorded result for this tool name carried usable data.

    ``True`` after a productive (non-unproductive) result; ``False`` after empty /
    error / call-surface.  Used only to detect the next same-name call.
    """
    _retry_after_info: dict[str, int] = field(default_factory=dict)
    """How often the model re-invoked this tool after a prior info-bearing result.

    Incremented in :meth:`refusal_for` (the moment of "calling it again"), not in
    :meth:`record`, so parallel same-wave calls do not count each other.
    """

    def retry_after_info_count(self, name: str) -> int:
        """Observe-only: same-tool re-calls after a non-empty prior result."""
        return self._retry_after_info.get(name, 0)

    def refusal_for(self, name: str, args: dict[str, Any]) -> str | None:
        """The notice to return instead of dispatching, or ``None`` to dispatch.

        Order: call-surface (turn-level) → futility → verbatim repeat.  Call-surface
        is checked even when ``name`` is empty so a blank tool call after two
        not-found failures still gets the recovery notice.

        Before those checks, a same-name call after an info-bearing result bumps
        :meth:`retry_after_info_count` (log only; does not refuse).
        """
        if name and self._last_had_info.get(name):
            self._retry_after_info[name] = self._retry_after_info.get(name, 0) + 1
            logger.info(f"retry-after-info tool={name!r} count={self._retry_after_info[name]}")
        if self._call_surface_errors >= self.call_surface_error_limit:
            logger.warning(f"Refusing tool call ({name!r}): {self._call_surface_errors} call-surface errors this turn")
            return CALL_SURFACE_NOTICE.format(count=self._call_surface_errors, domain_hints=self.domain_hints)
        if not name:
            return None
        futile = self._unproductive.get(name, 0)
        if futile >= self.unproductive_limit:
            logger.warning(f"Refusing tool call ({name!r}): {futile} consecutive unproductive results")
            return UNPRODUCTIVE_NOTICE.format(name=name, count=futile)
        attempts = self._attempts.get((name, _args_key(args)), 0)
        if attempts >= self.repeat_limit:
            logger.warning(f"Refusing tool call ({name!r}): identical arguments already tried {attempts} times")
            return REPEAT_NOTICE.format(name=name, count=attempts)
        return None

    def record(self, name: str, args: dict[str, Any], result: str) -> None:
        """Fold one outcome into the counters.

        Call for every finished slot (including argument-parse failures that
        never dispatched).  Only *dispatched* productive/unproductive paths
        update the per-tool futility and repeat maps; call-surface errors always
        bump the turn-level counter.  Productive vs empty also updates
        ``_last_had_info`` for the retry-after-info observer.

        Refusals are never recorded (see :func:`is_refusal_notice`).
        """
        if is_refusal_notice(result):
            return
        if is_call_surface_error(result):
            self._call_surface_errors += 1
            # Still count toward per-name futility when we have a name: same wrong
            # tool called four times should trip that gate too.
            if name:
                self._unproductive[name] = self._unproductive.get(name, 0) + 1
                key = (name, _args_key(args))
                self._attempts[key] = self._attempts.get(key, 0) + 1
                self._last_had_info[name] = False
            return
        if not name:
            return
        key = (name, _args_key(args))
        self._attempts[key] = self._attempts.get(key, 0) + 1
        if is_unproductive_result(result):
            self._unproductive[name] = self._unproductive.get(name, 0) + 1
            self._last_had_info[name] = False
        else:
            # A productive result proves the tool and this query shape work, so
            # the futility streak is over.  The counter measures a *streak*, not
            # lifetime volume -- lifetime volume is bounded by max_tool_rounds.
            self._unproductive.pop(name, None)
            self._last_had_info[name] = True
