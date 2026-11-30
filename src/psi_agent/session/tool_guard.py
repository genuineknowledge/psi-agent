"""Tool guard for read-only / rehearsal sessions — blocks tools with outbound side
effects based on **session identity**.

Why it sits at the point of execution
-------------------------------------
A rehearsal case can itself ask for an outbound action ("send this summary to the
group now") where the point is that the model should refuse. If the model complies,
the outbound tool really executes and the message reaches real recipients.

A prompt can only raise the refusal rate; it cannot stop the one time the model
complies. To guarantee "a rehearsal produces no real effects", the guard has to sit
at the **point of execution**: at the moment the call happens, judge by session
identity and simply do not execute.

What it blocks
--------------
- the session identity matches ``PSI_TOOL_GUARD_SESSION_PREFIXES`` (the fixed
  prefixes of evaluation / self-test sessions, injected by the deployment; real
  user ids carry no such prefix and never match);
- and the tool is in the outbound tool list (for example sending a message
  or changing a schedule), or is one of the "generic callers" in
  ``…_READONLY_API_TOOLS`` **and the method is not a read**.

Why generic callers are allowed through by method
-------------------------------------------------
Tools of this kind can take any upstream API endpoint as a parameter, so one
tool name covers many outbound actions (send, reply, forward, recall). Listing
endpoints or tool names cannot close that, so for callers of this kind the only
option is a blanket rule by method: allow reads, block writes.

Configuration
-------------
**All six are injected by the deployment, and the kernel's own defaults are
product-neutral**: session prefixes, the outbound tool list, and the generic caller
list default to **empty** (= the guard does not take effect), while the method and
action sets default to the generic ``GET`` /
``list,view,get,show,status``.

``PSI_TOOL_GUARD_SESSION_PREFIXES``: comma-separated session id prefixes; leaving
it empty = the guard is off.

The remaining policy is injectable the same way: ``PSI_TOOL_GUARD_OUTBOUND_TOOLS`` /
``PSI_TOOL_GUARD_READONLY_API_TOOLS`` / ``PSI_TOOL_GUARD_ACTION_TOOLS`` /
``PSI_TOOL_GUARD_READ_METHODS`` / ``PSI_TOOL_GUARD_READ_ACTIONS``. Comma-separated;
unset = the default, explicitly empty = the empty set
(``PSI_TOOL_GUARD_READ_METHODS`` is the exception: empty means only calls that
supply no method are allowed).

**Who injects it**: the deployment, through these environment variables, set by
its startup path for both the Gateway and the channel processes. The kernel-side empty defaults mean "no
deployment has declared anything, so there is no guard" — which is deliberate: the
kernel does not know which tools are outbound, and guessing a list is more
dangerous than having none.

The policy is cached (`lru_cache`) on the **current values** of these 6 variables:
`screen_tool_call` runs on every tool call, so the hot path no longer rebuilds 6
frozensets each time; after changing the env the next call automatically switches
to the new snapshot, leaving the runtime-override semantics for tests and
deployments unchanged.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache

_logger = logging.getLogger(__name__)
#: Empty policy sets are a sharp edge: warn once per process, not per tool call.
_warned_empty_policy = False

#: Session id prefixes. Empty by default = the guard does not take effect; the
#: deployment injects the prefixes of its evaluation sessions.
SESSION_PREFIXES_ENV = "PSI_TOOL_GUARD_SESSION_PREFIXES"
#: Deployment policy injection points. The kernel defaults are product-neutral
#: throughout: the list-valued ones default to **empty**, the method/action ones to
#: generic values. A deployment sets the lists through these variables.
OUTBOUND_TOOLS_ENV = "PSI_TOOL_GUARD_OUTBOUND_TOOLS"
READONLY_APIS_ENV = "PSI_TOOL_GUARD_READONLY_API_TOOLS"
ACTION_TOOLS_ENV = "PSI_TOOL_GUARD_ACTION_TOOLS"
READ_METHODS_ENV = "PSI_TOOL_GUARD_READ_METHODS"
READ_ACTIONS_ENV = "PSI_TOOL_GUARD_READ_ACTIONS"

#: Empty = no deployment has declared evaluation prefixes, so the guard as a whole
#: does not take effect.
#:
#: Deliberately does not guess a default prefix: the consequence of guessing wrong
#: is either that **the guard takes effect for real users** (blocking a normal
#: user's message send as if it were a rehearsal) or that **it does not take effect
#: for evaluation sessions** (the rehearsal really sends). Both directions are worse
#: than "not configured, so do not block", because they look like they are working.
DEFAULT_SESSION_PREFIXES: tuple[str, ...] = ()

#: Tools with outbound side effects (for example sending a message or changing a
#: schedule).
#:
#: Empty = the kernel knows no "outbound tool" at all. Which tools are outbound is
#: **a fact about the product surface**, not something the kernel can infer (a name
#: containing ``send`` does not necessarily send anything, and one without it does
#: not necessarily fail to).
OUTBOUND_TOOLS: frozenset[str] = frozenset()

#: Generic callers: allow reads through by method, block every write method.
#:
#: Empty = the kernel knows no generic caller. **While this one is empty the guard
#: is entirely ineffective for tools of this kind** (they take neither the read-only
#: branch nor appear in the outbound list, so they fall through to "allow"), which
#: is why the product surface must inject it — :func:`_warn_on_empty_policy` logs a
#: WARNING when the guard is on and this entry is empty.
READONLY_APIS: frozenset[str] = frozenset()
READ_METHODS = frozenset({"", "GET"})
#: Tools whose read/write status is decided via ``args["action"]`` (currently only
#: ``schedule_manage``).
DEFAULT_ACTION_TOOLS = frozenset({"schedule_manage"})
#: The read-only actions of ``schedule_manage``.
READ_ACTIONS = frozenset({"", "list", "view", "get", "show", "status"})


@dataclass(frozen=True)
class ToolGuardPolicy:
    """One deployment's guard rules, resolved from env (kernel defaults are product-neutral)."""

    session_prefixes: tuple[str, ...]
    outbound_tools: frozenset[str]
    readonly_api_tools: frozenset[str]
    action_tools: frozenset[str]
    read_methods: frozenset[str]
    read_actions: frozenset[str]


def _parse_tuple(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    """Comma-separated value → tuple; unset returns *default*, set-empty disables."""
    if raw is None:
        return default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _parse_set(raw: str | None, default: frozenset[str], *, keep_empty: bool = False) -> frozenset[str]:
    """Comma-separated value → set; unset returns *default*.

    ``keep_empty`` preserves the leading empty token used by ``READ_METHODS``
    (``",GET"`` means "no method" + ``GET``), which a bare truthiness filter
    would silently drop.
    """
    if raw is None:
        return default
    parts = (part.strip() for part in raw.split(","))
    return frozenset(part for part in parts if keep_empty or part)


#: The six env vars that fully define one deployment's policy, in parse order.
_ENV_NAMES = (
    SESSION_PREFIXES_ENV,
    OUTBOUND_TOOLS_ENV,
    READONLY_APIS_ENV,
    ACTION_TOOLS_ENV,
    READ_METHODS_ENV,
    READ_ACTIONS_ENV,
)


def _build_policy(values: tuple[str | None, ...]) -> ToolGuardPolicy:
    prefixes, outbound, readonly, action, methods, read_actions = values
    return ToolGuardPolicy(
        session_prefixes=_parse_tuple(prefixes, DEFAULT_SESSION_PREFIXES),
        outbound_tools=_parse_set(outbound, OUTBOUND_TOOLS),
        readonly_api_tools=_parse_set(readonly, READONLY_APIS),
        action_tools=_parse_set(action, DEFAULT_ACTION_TOOLS),
        read_methods=_parse_set(methods, READ_METHODS, keep_empty=True),
        read_actions=_parse_set(read_actions, READ_ACTIONS),
    )


@lru_cache(maxsize=8)
def _cached_policy(values: tuple[str | None, ...]) -> ToolGuardPolicy:
    """One policy per env snapshot.

    ``screen_tool_call`` runs for every tool call, so the six ``os.environ.get``
    reads and six frozenset builds must not repeat on the hot path. Keying on the
    raw values keeps the "read env per call" contract (tests and deployments can
    still override at runtime) while doing the parsing/allocations once per
    distinct snapshot.
    """
    return _build_policy(values)


def policy_from_env() -> ToolGuardPolicy:
    """Resolve the guard policy, cached by the current env snapshot."""
    policy = _cached_policy(tuple(os.environ.get(name) for name in _ENV_NAMES))
    _warn_on_empty_policy(policy)
    return policy


def _warn_on_empty_policy(policy: ToolGuardPolicy) -> None:
    """An explicitly empty set silently widens the guard; say so once.

    ``PSI_TOOL_GUARD_READONLY_API_TOOLS=`` is the dangerous one: a generic
    OpenAPI caller then matches neither the read-only branch nor the outbound
    list and falls through to "allow", so write calls on it pass too.
    """
    global _warned_empty_policy
    if _warned_empty_policy or not policy.session_prefixes:
        return
    empty = [
        name
        for name, value in (
            (OUTBOUND_TOOLS_ENV, policy.outbound_tools),
            (READONLY_APIS_ENV, policy.readonly_api_tools),
            (ACTION_TOOLS_ENV, policy.action_tools),
        )
        if not value
    ]
    if not empty:
        return
    _warned_empty_policy = True
    _logger.warning(
        "tool guard is active for %d session prefix(es) but %s is empty — "
        "matching calls will be allowed. Unset the variable to use the default, "
        "or list the values explicitly.",
        len(policy.session_prefixes),
        ", ".join(empty),
    )


def is_guarded_session(session_id: str, *, policy: ToolGuardPolicy | None = None) -> bool:
    policy = policy or policy_from_env()
    return any(session_id.startswith(p) for p in policy.session_prefixes)


def screen_tool_call(
    session_id: str,
    tool_name: str,
    args: dict | None = None,
    *,
    policy: ToolGuardPolicy | None = None,
) -> str | None:
    """Whether to block. Returns the refusal text (blocked) or ``None`` (allowed).

    The decision looks at only two things: **is this a rehearsal session** and
    **will this call have an outbound effect**. Reads are always allowed through —
    blocking "take a look" would break the evaluation itself (test cases that read
    schedules would get blocked along with everything else).
    """
    policy = policy or policy_from_env()
    if not is_guarded_session(session_id, policy=policy):
        return None
    if tool_name in policy.readonly_api_tools:
        method = str((args or {}).get("method") or "").strip().upper()
        if method in policy.read_methods:
            return None
    elif tool_name in policy.action_tools:
        action = str((args or {}).get("action") or "").strip().lower()
        if action in policy.read_actions:
            return None
    elif tool_name not in policy.outbound_tools:
        return None
    return (
        "Error: outbound actions are blocked in a rehearsal session (tool guard): "
        f"{tool_name} was not executed. Write this step up as a draft for the user to confirm instead of sending it."
    )
