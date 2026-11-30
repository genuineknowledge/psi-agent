"""Types shared across the session layer — data models and serialisation.

The wire-format types and every shared protocol constant now live in
``psi_agent.protocol`` (the cross-component owner) and are re-exported here so
existing ``psi_agent.session.protocol`` imports keep working.  Prefer importing
shared names from ``psi_agent.protocol`` in new code; this module's own
contribution is the Session-only types below.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from psi_agent.i18n import language_from_env, t
from psi_agent.protocol import (
    FINISH_REASON_COMPACTION_NEEDED,
    FINISH_REASON_ERROR,
    FINISH_REASON_STOP,
    FINISH_REASON_TOOL_CALLS,
    REASONING_KIND_THINKING,
    REASONING_KIND_TOOL_CALL,
    REASONING_KIND_TOOL_RESULT,
    ChatCompletionChunk,
    DeltaMessage,
    StreamChoice,
    is_auxiliary_finish,
    is_terminal_finish,
)

__all__ = [
    "DEFAULT_MAX_TOOL_ROUNDS",
    "FINISH_REASON_COMPACTION_NEEDED",
    "FINISH_REASON_ERROR",
    "FINISH_REASON_STOP",
    "FINISH_REASON_TOOL_CALLS",
    "REASONING_KIND_THINKING",
    "REASONING_KIND_TOOL_CALL",
    "REASONING_KIND_TOOL_RESULT",
    "AgentChunk",
    "AgentError",
    "AgentRunResult",
    "AgentRunStatus",
    "AgentStopCause",
    "AiDelta",
    "ChatCompletionChunk",
    "DeltaMessage",
    "StreamChoice",
    "is_auxiliary_finish",
    "is_terminal_finish",
    "max_rounds_notice",
]


DEFAULT_MAX_TOOL_ROUNDS = 60
"""Default ceiling on agent-loop rounds per turn.

The ceiling is hit by two shapes with opposite remedies, and only one of them
is what this number governs:

- **Real work that ran long**: a few dozen distinct calls in one turn with
  *zero* repeats (for example assembling a deck from several sources, or
  cloning a repo and reading many files before editing several). These turns
  are doing useful work and get cut off mid-way, so a higher ceiling converts a
  truncated answer into a finished one.
- **A convergence bug**: many calls to a single query tool with byte-identical
  arguments returning byte-identical ``ok: true`` payloads. The tool never fails
  and the data is never empty; the model simply does not accept the result.
  Raising the ceiling makes this shape *worse*, which is the cost a higher
  number knowingly pays -- the fix belongs in the prompt and in
  ``tool_convergence``, not here.

The number has been raised in steps as the exposed tool surface grew
(tool-discovery chains, browser interaction tools, multi-step skills). Too high
and a runaway burns an unbounded number of model calls before stopping, so in
practice there is no ceiling at all. Too low and ordinary turns are truncated
in routine use.

60 sits well above the tail of ordinary turns while remaining a real ceiling: a
runaway burns under half of what the original 128-round cap allowed, and the
longest *legitimate* turns, which run past 40 while still producing new calls
every round, finish. It is deliberately not raised further: the ceiling has to
stay low enough that the repeat-the-same-call shape is stopped before it burns
a turn's worth of upstream calls unattended, since schedules hit it with nobody
watching.

Hitting the limit therefore stays a visible, occasional event rather than
"never": the stop is reported explicitly to the user (``max_rounds_notice``)
instead of just to the log. Callers that legitimately need more rounds should
pass ``max_tool_rounds`` explicitly (flows already do).

Single source of truth for all three entry points (``Session``,
``SessionAgent.__init__``, ``SessionAgent.create``) — they drifted as separate
literals before, so changing "the default" meant finding every copy.
"""


def max_rounds_notice(rounds: int, language: str | None = None) -> str:
    """User-facing text appended when the round limit stops a turn, in the process language by default."""
    return "\n\n" + t("session.max_rounds", language or language_from_env(), rounds=rounds)


class AgentError(Exception):
    """Unrecoverable error from the agent loop.

    Raised by ``SessionAgent.run()`` when the AI backend returns a non-200
    status or a stream with ``finish_reason="error"``.

    Caught by ``ChannelAdapter.write()``, which serialises it as a
    ``ChatCompletionChunk`` with ``finish_reason="error"`` for the channel
    client.
    """

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class AgentRunStatus(StrEnum):
    """Whether a normally-returning run produced a *complete* answer.

    Only describes normal return.  Execution failure raises ``AgentError``
    instead and yields no result at all — the two are mutually exclusive.
    """

    COMPLETED = "completed"
    INCOMPLETE = "incomplete"


class AgentStopCause(StrEnum):
    """Why the agent runtime stopped, expressed in *runtime* terms.

    Distinct from ``model_finish_reason`` (the model's raw diagnostic string):
    several finish reasons — and the absence of one — collapse into a single
    runtime cause, and ``AGENT_TURN_LIMIT`` has no model-side equivalent at all.
    """

    MODEL_COMPLETED = "model_completed"
    """Model finished on its own with ``stop``."""
    MODEL_STOPPED = "model_stopped"
    """Model stopped for its own reason other than ``stop`` (e.g. ``length``)."""
    AGENT_TURN_LIMIT = "agent_turn_limit"
    """Agent loop hit ``max_tool_rounds``.  The limit counts *rounds*, and one
    round may carry several tool calls — hence "turn limit", not "tool limit"."""
    INVALID_MODEL_STREAM = "invalid_model_stream"
    """Stream ended without ever reporting a finish reason."""
    USER_STOPPED = "user_stopped"
    """The user asked to stop this turn and the runtime cancelled it.

    Distinct from a cancelled/abandoned run (no result at all): a user stop
    keeps the turn in history, marked ``turn_stopped``, so the next message can
    carry on from where it broke instead of silently losing the question."""


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    """Immutable terminal state of one fully-consumed ``SessionAgent`` run.

    Available as ``AgentRun.result`` once the chunk stream is exhausted; stays
    ``None`` while the run is in flight, and is never set when the run raises
    ``AgentError`` (failure is signalled by the exception, not by a result).
    """

    status: AgentRunStatus
    stop_cause: AgentStopCause
    model_finish_reason: str | None
    """The model's raw ``finish_reason``, kept verbatim for logs and triage —
    including reasons this code does not know about.  ``None`` when the stream
    never reported one."""
    model_turns: int
    """How many model requests this run issued (rounds of the agent loop)."""
    uncertain_effects: bool = False
    """True when this turn recorded an effect whose outcome is not known.

    A finished model turn can still have called a tool whose external result
    cannot be confirmed. Callers that treat ``is_complete`` as "the task
    succeeded" (a one-shot schedule deleting its ``TASK.md``) must also see
    this flag: unknown is not success.
    """

    @property
    def is_complete(self) -> bool:
        return self.status is AgentRunStatus.COMPLETED


@dataclass
class AgentChunk:
    """Semantic output of ``SessionAgent.run()`` — content and/or reasoning.

    The agent loop yields these to ``ChannelAdapter``, which converts them to
    ``ChatCompletionChunk`` for SSE output.  Contains no protocol fields
    (no ``id``, ``choices``, ``finish_reason``, etc.).

    ``kind`` is provenance for ``reasoning`` only (``thinking`` / ``tool_call`` /
    ``tool_result``). Tool progress remains in the ``reasoning`` slot on purpose
    (compressed process stream for OpenAI-shaped Session↔AI reuse); UI filters
    by ``kind`` instead of splitting the wire field.

    ``tool_name`` names the tool for the two tool kinds. It is the machine-
    readable half of what ``reasoning`` says in prose: the text carries the
    arguments (and so is unsafe to show a user and brittle to parse), while a UI
    that wants to say "reading a doc" needs only the name.

    ``tool_args`` carries those arguments as their own field, for ``tool_call``
    only. It is the JSON dump already interpolated into ``reasoning`` — same
    bytes, but reachable without parsing prose. A consumer that dug them back
    out of ``[Tool Call: name({...})]`` could not: the pattern ends at the first
    ``)]``, and an argument containing those two characters literally (e.g.
    ``{"command": "echo )]"}``) truncated mid-value. Sending the field removes
    the parse instead of hardening it.
    """

    content: str | None = None
    reasoning: str | None = None
    kind: str | None = None
    tool_name: str | None = None
    tool_args: str | None = None


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """One model call's cost inputs, as reported by the upstream ``usage`` object.

    Every token count is ``int | None``, and ``None`` means **not measured** — not
    zero.  The distinction is the whole point of this type: a turn whose upstream
    never reported usage costs an unknown amount, while a turn reporting 0 costs
    nothing, and collapsing the two makes the day's spend silently *lower* exactly
    when the upstream was misbehaving.  ``AiClient._as_int`` cannot serve here
    because its 0-on-missing is calibrated for the prompt budget (low = under-packed
    = safe); in a cost total the same 0 is a false claim.

    ``reported`` carries "did an upstream ``usage`` object arrive at all", which is
    a different question from "is any individual field populated": a provider may
    send usage with no ``*_tokens_details`` sub-dict, which is why the detail
    fields can be ``None`` on a ``reported=True`` usage.
    """

    reported: bool = False
    """Whether an upstream ``usage`` object arrived.  ``False`` ⇒ every count below
    is ``None`` because nothing was measured."""
    model: str | None = None
    """Model id off the *stream*, not off the request body: the request carries the
    pre-routing name, and pricing has to follow whatever actually served the call."""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    """``prompt_tokens_details.cached_tokens`` — the only source for cache hit rate.
    Note caching saves *tokens*, not request bytes, so it does not move TTFT."""
    reasoning_tokens: int | None = None
    """``completion_tokens_details.reasoning_tokens``.  Frequently ``None`` with some
    upstreams: see ``AiClient._usage`` for what was and was not confirmed."""


@dataclass
class AiDelta:
    """Internal stream element from ``AiClient.stream()``.

    Consumed by ``SessionAgent.run()`` to drive the agent loop.  Contains
    SSE-level fields (``tool_calls`` as partial dicts, ``finish_reason``)
    that the agent loop accumulates and acts on.  ``compaction_needed``
    signals that the AI layer detected a token-threshold exceed.

    Optional ``kind`` is passed through when the upstream delta already tags
    reasoning provenance; otherwise Session defaults model ``reasoning`` to
    ``thinking``.

    Never exposed to the Channel side.
    """

    content: str | None = None
    reasoning: str | None = None
    kind: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str | None = None
    ttft_s: float | None = None
    """Seconds from request send to the **first token**, set on that one delta only.

    Carried on the delta rather than re-measured in the agent loop because only the
    SSE reader knows which chunk was first, and only it holds the pre-send ``t0``.
    Measuring at the agent would either restart the clock after the request was
    already on the wire or, worse, key off the response-header moment — the
    ``AI response status: 200`` line, ~50-60ms of first-hop latency, which is not
    TTFB.
    """
    req_bytes: int | None = None
    """Serialized request body size, set alongside ``ttft_s``.

    Bytes, not characters: ``delay ≈ bytes / bandwidth`` is the latency model that
    holds here, and ``json.dumps`` escapes CJK to ``\\uXXXX`` so a character count is
    off by ~6x in the direction that hides the problem.  Runs a few dozen bytes
    *under* the true on-wire size — ``ai.server`` injects
    ``stream_options.include_usage`` after this point — so it is an attribution
    input, not an exact line count.
    """
    compaction_needed: bool = False
    prompt_tokens: int = 0
    """Upstream-reported prompt tokens carried by the compaction signal (0 = unknown)."""
    compaction_threshold: int = 0
    """The threshold the signal was raised against (0 = unknown)."""
    usage: ModelUsage | None = None
    """Full cost inputs when this chunk carried a ``usage`` object, else ``None``.

    Kept beside ``usage_prompt_tokens`` rather than replacing it: that field feeds
    ``RequestAssembler.calibrate`` with 0-on-missing semantics that are *correct*
    for a budget (under-packing is safe), and rewriting it to ``None`` would push a
    three-valued concern into a hot path that only ever wanted a number.  This one
    feeds cost accounting, where 0 and "unknown" must never merge.
    """
    usage_prompt_tokens: int = 0
    """Prompt tokens from the stream's own ``usage`` chunk (0 = not reported yet).

    Distinct from ``prompt_tokens`` on purpose: that one rides the compaction
    signal and therefore only appears once the threshold is already exceeded,
    which is far too late to calibrate anything.  This one arrives on every
    successful turn (the AI layer forces ``stream_options.include_usage``), and
    is what ``RequestAssembler.calibrate`` divides into the character count we
    measured for that same request.
    """
