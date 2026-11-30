"""The one place that decides how big a request may be — and enforces it.

``session/agent.py`` assembles exactly one request body per model round, from
exactly two inputs: the projected history and the tool schemas.  Every token
this system spends flows through that spot, which is why the budget lives here
rather than anywhere else.

**What moved, and why it is not a new abstraction.**  ``max_context_tokens``
already existed; it was just enforced in the wrong place.  The AI layer
*observed* it (``ai/server.py``: compare ``usage.prompt_tokens`` against the
threshold, emit a signal) and the Session layer *reacted* to it after the fact
(``agent.py._maybe_compact``).  Reacting after the fact means the oversized
request was already sent — and if it was oversized enough to be rejected
outright, the stream never produced usage, so the signal never fired, so
nothing shrank, so the next turn rebuilt the same request.  That deadlock
survived restarts because the history was on disk; only hand-editing the
history file could break it.

:func:`RequestAssembler.build` closes that loop by construction: an oversized
request can no longer be *assembled*, so it can no longer be sent -- **unless the
un-elidible floor alone exceeds the budget** (below).

**Two levels of cost control, in strict priority order.**

1. **Elision** (here).  Drop the oldest, largest rows and leave a handle in
   their place.  Deterministic, pure local string work, zero upstream calls.  It
   brings the request under the budget whenever the part it cannot remove fits.
   That **floor** is everything elision does not remove: the system prompt, the
   tool schemas, the two most recent rows, rows this turn produced
   (:meth:`begin_turn`), rows with non-string content, rows below
   ``_MIN_ELIDIBLE_CHARS``, and one handle per elided row.
2. **Compaction** (``agent.py._maybe_compact``).  An LLM summarizes the
   history, preserving meaning.  Best-effort, can fail, takes ~18s and holds
   the session lock.

Level 1 owns correctness; level 2 only improves quality.  A failed compaction
no longer means deadlock — it means this turn's elision reads a little rougher.

**The floor is the one case this does not cover.**  When what elision cannot touch
is already larger than the budget, :meth:`RequestAssembler.build` returns
``within_budget=False`` / ``reason="floor_exceeds"``, logs an ERROR and **sends the
request anyway** (the alternative is refusing the turn).  Everything above that says
"cannot be sent" or "guarantee" holds only while ``within_budget`` is true; the fix
for ``floor_exceeds`` is raising ``max_context_tokens`` or shrinking the prompt and
tool set, not more elision.

**Why elision must be hysteretic — see :attr:`SHRINK_TARGET_FRACTION`.**  This
is the constraint that makes a naive implementation *worse* than doing nothing.

**Why characters, not tokens.**  Tokenizing means a tokenizer dependency, and a
per-provider one at that.  Instead the budget is denominated in characters and
the conversion ratio is calibrated from the upstream's own arithmetic: every
successful turn reports ``usage.prompt_tokens`` for a request whose character
count we just measured, so the ratio for the next turn is a division.  A single
hardcoded ratio could not work — Chinese-dense prompt text runs roughly
1.5 chars/token while ASCII JSON tool results run roughly 3.5-4, a spread of
more than 2x.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loguru import logger

from psi_agent.protocol import (
    DEFAULT_MAX_CONTEXT_TOKENS as _DEFAULT_MAX_CONTEXT_TOKENS,
)
from psi_agent.session.history_display import (
    ELISION_HANDLE_PREFIX,
    ELISION_HANDLE_TEMPLATE,
    compact_elision_handle,
    project_history_with_sources,
    render_sent_files_note,
)

if TYPE_CHECKING:
    from psi_agent.session.effect_reminder import Reminder

DEFAULT_MAX_CONTEXT_TOKENS = _DEFAULT_MAX_CONTEXT_TOKENS
"""Re-exported from ``psi_agent.protocol``, which owns the number.

Both layers read the same ``PSI_MAX_CONTEXT_TOKENS`` and now share the same
fallback: one budget observed in two places, not two budgets that can drift.
The AI layer keeps its own *reading* because it is the side that sees ``usage``;
this side is the one that can act before the fact.  Only the fallback is shared.

Kept as a module-level name because this module's callers and tests refer to it,
and because ``MIN_ADOPTABLE_TOKENS`` below is meaningful only in relation to it.
"""

MIN_ADOPTABLE_TOKENS = 150_000
"""Floor on ceilings learned from the AI layer, just above the fixed overhead.

``adopt_threshold`` exists so the two layers converge, but converging *down*
onto a number below the fixed overhead buys nothing: the request cannot be made
to fit, so every turn would elide everything and still report over budget.  Below
this floor the assembler keeps its own ceiling and says so, once.
"""

DEFAULT_CHARS_PER_TOKEN = 1.5
"""Ratio used before the first calibration lands.

Conservative means *low*, which is the counter-intuitive direction: the budget
is ``tokens x ratio`` characters, so a ratio below the truth under-fills the
request (safe) while a ratio above it overshoots the ceiling (the failure this
module exists to prevent).  1.5 sits just under the densest common content
(about 1.56 chars/token for Chinese prose), so the first turn cannot overshoot
no matter what the session contains.
"""

MIN_CHARS_PER_TOKEN = 1.0
MAX_CHARS_PER_TOKEN = 8.0
"""Clamp on calibrated ratios.

A single malformed ``usage`` (0 tokens for a large body, say) would otherwise
set a ratio that either freezes the session or blows the ceiling for every
later turn.  The band is wide enough to contain both extremes seen in practice
(about 1.56 and ~4.0) with room to spare, so a real ratio is never clipped.
"""

SHRINK_TARGET_FRACTION = 0.5
"""Once elision runs, shrink to this share of the budget — not to just-under it.

**This is the whole design, not a tuning knob.**  History is append-only, so
every turn leaves the prefix byte-identical and only grows the tail.  That is
why upstream prefix caching hits almost every prompt token on an unchanged
prefix, while changing only the tail costs only the tail.

Any shrink, however, rewrites the prefix — dropped rows are *old* rows — and
takes the entire cache with it.  So an implementation that trims just enough to
fit pays a full cache miss on *every* turn, which is strictly more expensive
than never trimming at all.  Trimming to half the budget instead pays that miss
once and then lets many subsequent turns grow on one stable prefix.

Put plainly: don't throw out one suitcase item a day — clear out half the trunk
once.

``agent.py``'s ``COMPACTION_COOLDOWN_FRACTION`` is the same instinct applied to
compaction, but counted in upstream-reported tokens (only available after the
fact) rather than at the assembly point.  This constant is where that instinct
belongs, because this is the layer that can act before sending.
"""

_HANDLE_PREFIX = ELISION_HANDLE_PREFIX
"""Sentinel that makes elision idempotent (re-exported for local readability).

Defined in ``history_display`` because that module also strips handles back out
for the user-visible projection, and two literals facing each other across a
layer boundary is how ``[SEND:]`` drifted into two disagreeing regexes.  Here a
drift would fail open: the strip would stop matching and the handle would reach
the user again.

Elision is re-applied on every turn (that is what makes it stick), so a row's
content is fed back through the same code path that produced it.  Without this
check the second pass would elide the handle itself, reporting an ever-shrinking
"original length" and losing the real one — the same decay
``_TRUNCATION_MARKER`` guards against in ``history_display``.
"""

# ``ELISION_HANDLE_TEMPLATE`` is defined alongside the prefix and the display
# strip in ``history_display``; imported above and re-exported here, because this
# is the module that applies it and the reasoning below is about applying it.
#
# Placeholder left where a row's content was.
#
# The row is never *removed*: an OpenAI ``tool`` row must stay paired with the
# ``tool_calls`` entry that requested it, and dropping either half makes the
# request malformed.  Equally important, the model must be told that something
# was dropped — a silent cut leaves it answering from data it believes complete,
# the same trap ``truncate_tool_result`` documents.  The handle names where the
# original still lives, so elision is recoverable rather than destructive.
#
# Deliberately terse, and that terseness is load-bearing rather than a style
# choice.  The handle is paid **once per elided row**, so a sentence explaining
# what a handle is and how to retrieve it — about 220 chars — turns into tens of kilobytes on exactly the histories
# that were already too big, and becomes an un-elidible floor of its own: a first
# run against a deliberately tight budget could not get under it no matter how
# many rows it elided.  That explanation belongs in the system prompt, where it is
# paid once.  Here only the two facts that vary per row are worth the bytes: how
# much was dropped, and the key to find it again.
#
# The handle is stripped from the *display* projection only
# (``history_display.strip_transfer_markers``); on the wire it must survive.

_ELIDIBLE_ROLES = frozenset({"tool", "user", "assistant"})
"""Roles elision may touch.  ``system`` is excluded on purpose.

The system prompt is not history — it is the instruction set, and gutting it
produces a model that has forgotten how to behave while still holding the
conversation.  It is also where compaction merges its summary, so eliding it
would discard exactly the text level 2 just paid an LLM call to produce.  When
the prompt alone exceeds the budget, elision reports that it could not comply
rather than pretending otherwise (see :meth:`RequestAssembler.build`).
"""

_MIN_ELIDIBLE_CHARS = 200
"""Don't bother eliding rows smaller than this.

The handle itself costs ~80 characters, so eliding a 100-char row saves almost
nothing while still invalidating the cache prefix and costing the model a piece
of context.  The floor keeps elision aimed at the rows that actually move the
number.
"""

HANDLE_MAX_CHARS_ENV = "PSI_ELISION_HANDLE_MAX_CHARS"
"""Character cap on the elision-handle floor.  ``0`` disables the cap."""

DEFAULT_MAX_HANDLE_CHARS = 20_000
"""Default cap on the total characters spent on elision handles in one request.

Handles are part of the *un-elidible* floor: every omitted row leaves one
behind, and a long session can accumulate hundreds.  The cap bounds that floor
without dropping rows.  Chosen as a round number well under 10% of a typical
budget (``max_context_tokens=150_000`` x ~1.5 chars/token ≈ 225_000 chars);
tune from real traffic, not from this comment.  ``0`` restores the old
unbounded behaviour without a code change.
"""

HANDLE_MAX_ROWS_ENV = "PSI_ELISION_HANDLE_MAX_ROWS"
"""Row-count cap on the handle floor.  ``0`` (default) disables it.

Kept separate from the character cap because only
*shortening* is implemented (it lowers characters, not row count).  A non-zero value is
reported as an overrun in metrics but cannot be enforced without merging whole
turns — deliberately deferred, because deleting rows also means re-basing
``psi_input.current_user_index`` and preserving tool-call pairing.
"""

DEFAULT_MAX_HANDLE_ROWS = 0
"""Off by default — see :data:`HANDLE_MAX_ROWS_ENV`."""

_KEEP_INDIVIDUAL_HANDLES = 20
"""Newest handles kept in full form; only older ones are shortened.

The newest handles are the ones the model is most likely to act on (the rows
just behind the live turn), so they keep the character count and sent-file
detail.  Shortening only the tail also keeps each turn's rewrite deterministic:
the same set of rows is selected on every later turn.
"""


@dataclass(frozen=True)
class AssembledRequest:
    """One request body, plus the accounting that proves it fits.

    ``chars`` is what the ratio calibration divides into ``prompt_tokens`` on
    the next turn, so it must be the size of the payload *as serialized for the
    wire* — not the sum of the message contents, which omits JSON structure,
    role keys, and the entire ``tools`` array.
    """

    body: dict[str, Any]
    chars: int
    budget_chars: int
    elided_rows: int
    """How many rows had their content replaced by a handle (0 = untouched)."""
    within_budget: bool
    """False only when the un-elidible floor (system prompt + tools) exceeds the
    budget.  Reported rather than raised: refusing to send would take a working
    session offline, and an overshoot the operator can see in the log is more
    useful than a hang."""

    was_over_budget: bool = False
    """Whether the payload was over budget *before* elision.

    The metrics record every such request, including the ones elision rescued, so
    the warnings behind them are not lost.  ``over_budget_chars`` alone is 0 for a
    rescued request and would make it vanish from the metrics.
    """

    initial_over_budget_chars: int = 0
    """How far past the budget the pre-elision payload was; ``0`` when it fit."""

    over_budget_chars: int = 0
    """How far past the budget the final payload is; ``0`` when elision rescued it."""

    handle_rows: int = 0
    """How many elision handles the final payload carries."""

    handle_chars: int = 0
    """Characters spent on those handles (content only, not JSON overhead)."""

    non_handle_chars: int = 0
    """Serialized payload characters that are not handle content.

    Derived as ``chars - handle_chars``; it therefore includes JSON keys,
    roles, the system prompt, tool schemas and every non-elided row.  It is an
    observation bucket, not a second budget.
    """

    reason: str = "within_budget"
    """``within_budget`` / ``elided`` / ``floor_exceeds`` — why this size."""


def payload_chars(body: dict[str, Any]) -> int:
    """Serialized size of a request body, in characters.

    ``separators`` matches what an HTTP client actually puts on the wire; the
    default ``json.dumps`` spacing would overstate every key by ~2 characters
    and quietly bias the calibrated ratio.  Mirrors ``log_tool_schema_size``
    for the same reason.
    """
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str))


def resolve_max_context_tokens(explicit: int = -1) -> int:
    """Token ceiling for this session: explicit, else env, else the default.

    ``-1`` means "resolve for me" and ``0`` means "no ceiling", matching
    ``ai.Ai.max_context_tokens`` exactly — the two layers read the same env var
    with the same sentinels so an operator setting it once affects both.
    """
    if explicit >= 0:
        return explicit
    raw = os.environ.get("PSI_MAX_CONTEXT_TOKENS", "").strip()
    if not raw:
        return DEFAULT_MAX_CONTEXT_TOKENS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(f"Invalid PSI_MAX_CONTEXT_TOKENS={raw!r}, using {DEFAULT_MAX_CONTEXT_TOKENS}")
        return DEFAULT_MAX_CONTEXT_TOKENS
    return value if value >= 0 else DEFAULT_MAX_CONTEXT_TOKENS


@dataclass
class RequestAssembler:
    """Owns the budget for one session's requests.

    Stateful for two reasons, both essential rather than incidental:

    * the calibrated chars/token ratio carries from one turn to the next, and
    * hysteresis needs to remember that it already shrank
      (:attr:`_elided_row_ids`), or every turn would re-decide from scratch and
      re-invalidate the cache prefix — the exact failure
      :attr:`SHRINK_TARGET_FRACTION` exists to prevent.

    One instance per session, held by ``SessionAgent``.
    """

    max_context_tokens: int = -1
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN
    calibrated: bool = False
    """Whether ``chars_per_token`` came from a real ``usage`` report yet."""

    cloud_reminder_enabled: bool = False
    """Whether the cloud input path hands the uncertain-effect reminder over.

    Off by default (刻意为之): on the ``cloud_input_protocol`` path the current user
    row stays byte-identical for the input checker, so the reminder can only travel in
    ``psi_input.reminder``.  The cloud path sends no reminder unless the upstream is
    known to pass that field to the model; enable this only then.
    """

    _turn_watermark: int | None = None
    """Index into the stored history at which the current turn's output begins.

    Set by ``agent.py`` right after this turn's user row lands, cleared in that
    turn's ``finally``.  ``None`` means no turn is in flight and nothing is
    exempt — the pre-existing behaviour, which is what non-turn callers get.

    Why a turn boundary rather than a time window: history rows carry no
    timestamp, and elapsed time is not the question anyway.  A 3-second turn is
    covered by any window but never had the problem; a runaway turn of dozens
    of rounds outruns any window worth setting.  The
    watermark asks the question that actually matters — "did this generator call
    produce this row?" — and gets an exact answer.

    See :meth:`begin_turn`.
    """

    _elided_row_ids: set[int] = field(default_factory=set)
    """Identity of rows already elided, by position-independent row identity.

    Keyed by ``id()`` of the stored dict, which is stable for as long as the
    ``Conversation`` holds it in memory — the same object the history list
    carries.  Sticky by design: a row elided last turn stays elided this turn,
    so the prefix the upstream cached remains valid instead of oscillating back
    and forth as the budget breathes.
    """

    def __post_init__(self) -> None:
        self.max_context_tokens = resolve_max_context_tokens(self.max_context_tokens)

    @property
    def budget_chars(self) -> int:
        """The character ceiling this turn.  ``0`` means unlimited."""
        if self.max_context_tokens <= 0:
            return 0
        return int(self.max_context_tokens * self.chars_per_token)

    def begin_turn(self, watermark: int) -> None:
        """Mark where this turn's own output starts in the stored history.

        ``watermark`` is ``len(conversation.messages)`` taken immediately after
        this turn's user row was added, so every row from that index onward was
        produced by the generator call now running.  Those rows are exempt from
        elision for the duration of the turn: they include the reply the user has
        not received yet, and eliding a reply before it is delivered makes the
        upstream believe nothing was said.

        Idempotent per turn, and deliberately last-write-wins: a re-entrant call
        can only move the boundary forward onto a newer turn, which is the
        correct answer if it ever happens.
        """
        self._turn_watermark = watermark

    def end_turn(self) -> None:
        """Drop the exemption.  Must run in the turn's ``finally``.

        The assembler is per *session* and outlives any single turn, while the
        watermark is per *turn*.  A turn that dies without clearing it — raised,
        cancelled, or out of tool rounds — would pin the exemption at its own
        index forever, and every later turn's elision range would be capped
        there.  The symptom is not a crash but a budget that slowly stops being
        enforceable, with nothing in the logs pointing at the cause, which is why
        this matters more than the happy path.
        """
        self._turn_watermark = None

    def calibrate(self, sent_chars: int, prompt_tokens: int) -> None:
        """Update the ratio from one completed turn's own numbers.

        Called with the character count we measured when assembling and the
        ``prompt_tokens`` the upstream reported for that same request, so the
        ratio is this session's real content measured by this provider's real
        tokenizer — no estimation, no dependency.

        Ignores unusable pairs (either side non-positive) and clamps the result:
        a single bad ``usage`` must not poison every later turn.
        """
        if sent_chars <= 0 or prompt_tokens <= 0:
            return
        ratio = sent_chars / prompt_tokens
        clamped = min(max(ratio, MIN_CHARS_PER_TOKEN), MAX_CHARS_PER_TOKEN)
        if clamped != ratio:
            logger.warning(
                f"Calibrated chars/token {ratio:.2f} out of band "
                f"[{MIN_CHARS_PER_TOKEN}, {MAX_CHARS_PER_TOKEN}], clamped to {clamped:.2f} "
                f"(sent_chars={sent_chars}, prompt_tokens={prompt_tokens})"
            )
        previous = self.chars_per_token
        self.chars_per_token = clamped
        self.calibrated = True
        logger.info(
            f"Budget ratio calibrated: {previous:.2f} -> {clamped:.2f} chars/token "
            f"({sent_chars} chars reported as {prompt_tokens} prompt tokens); "
            f"budget now {self.budget_chars} chars"
        )

    def adopt_threshold(self, threshold: int) -> None:
        """Take the ceiling the AI layer just reported, if it differs.

        Both layers read ``PSI_MAX_CONTEXT_TOKENS``, so normally they already
        agree and this is a no-op.  It matters for the deployment where only the
        AI side was configured (for example via the gateway's env): rather
        than silently enforcing a different budget than the one that will raise
        the compaction signal, this side defers to the number that is actually
        in force.
        """
        if threshold <= 0 or threshold == self.max_context_tokens:
            return
        if threshold < MIN_ADOPTABLE_TOKENS:
            logger.warning(
                f"Not adopting AI-layer context ceiling {threshold} tokens: it is below "
                f"{MIN_ADOPTABLE_TOKENS}, near or under this deployment's fixed overhead "
                f"(system prompt + tool schemas, which grows with the installed tool surface). Adopting it would make "
                f"every request unsatisfiable. Keeping {self.max_context_tokens}; raise "
                f"PSI_MAX_CONTEXT_TOKENS on the AI side to converge."
            )
            return
        logger.info(
            f"Adopting AI-layer context ceiling: {self.max_context_tokens} -> {threshold} tokens "
            f"(budget {int(threshold * self.chars_per_token)} chars)"
        )
        self.max_context_tokens = threshold

    def build(
        self,
        history: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        extra: dict[str, Any] | None = None,
        *,
        cloud_input_protocol: bool = False,
        reminder: Reminder | None = None,
    ) -> AssembledRequest:
        """Assemble one request body, shrunk to the budget when elision can do it.

        The result fits the budget (``within_budget=True``) unless the floor
        (see the module docstring) alone exceeds it.  In that case the body is
        still returned, ``within_budget`` is ``False``, ``reason`` is
        ``"floor_exceeds"`` and an ERROR is logged: the caller sends it anyway.

        Replaces the bare ``messages_for_ai(history)`` + dict-literal pair at
        the call site.  The projection still happens (via
        ``project_history_for_wire``); what is new is that the result is
        *measured* and, when necessary, *shrunk* before it can be sent.

        Order matters: rows already elided on an earlier turn are re-elided
        first (cache stability), and only then does fresh elision run, and only
        if the payload still exceeds the budget.

        ``reminder`` is request-local: on the ordinary path it is appended to a
        *copy* of the current user row's projected content, before elision and
        measurement so it counts toward the budget, and that row is exempt from
        elision for this request.  It is never written to the stored row.  On the cloud
        path the user content stays raw and the text goes to ``psi_input.reminder``
        only when :attr:`cloud_reminder_enabled`.
        """
        current_source: dict[str, Any] | None = None
        if cloud_input_protocol:
            watermark = self._turn_watermark
            if watermark is None or watermark <= 0 or watermark > len(history):
                raise ValueError("cloud input protocol requires an active current user turn")
            candidate = history[watermark - 1]
            if not isinstance(candidate, dict) or candidate.get("role") != "user":
                raise ValueError("cloud input protocol current turn is not a user message")
            current_source = candidate

        # The projection is the one place every request passes through, so the
        # dangling-tool-call repair lives there; it needs the session id only for
        # the WARNING that makes a persisted-history gap visible (see
        # ``history_display._repair_dangling_tool_calls``).
        routing = extra.get("routing") if extra else None
        raw_session_id = routing.get("session_id") if isinstance(routing, dict) else None
        paired = project_history_with_sources(
            history,
            omit_turn_context_source=current_source,
            session_id=raw_session_id if isinstance(raw_session_id, str) else "",
        )
        reminder_source: dict[str, Any] | None = None
        if reminder is not None and current_source is None:
            reminder_source = self._attach_reminder(paired, history, reminder)
        messages = [projected for projected, _ in paired]
        assembled_extra = dict(extra) if extra else {}
        if current_source is not None:
            current_index = next(
                (index for index, (_, source) in enumerate(paired) if source is current_source),
                None,
            )
            if current_index is None:
                raise ValueError("current user message is absent from cloud wire projection")
            assembled_extra["psi_input"] = {
                "version": 1,
                "kind": "conversation",
                "current_user_index": current_index,
                "turn_context": current_source.get("turn_context"),
            }
            if reminder is not None and self.cloud_reminder_enabled:
                assembled_extra["psi_input"]["reminder"] = reminder.render()
                # The raw user row is what the input checker reads, and what the reminder
                # is addressed to: budget pressure must not turn it into a handle.
                reminder_source = current_source
        exempt = self._exempt_row_ids(history)
        if reminder_source is not None:
            exempt = exempt | {id(reminder_source)}
        elided = self._reapply_sticky_elisions(paired)
        _, compacted_chars = self._compact_handles(paired)

        body = self._compose(messages, tools, assembled_extra)
        budget = self.budget_chars
        chars = payload_chars(body)
        # Restore what proactive handle compaction just removed: the budget
        # warning this event mirrors is about the payload *before* any shrink,
        # and a request rescued only by compaction must still be visible in the metrics.
        initial_over = max(chars + compacted_chars - budget, 0) if budget > 0 else 0
        if budget <= 0 or chars <= budget:
            return self._result(
                body=body,
                chars=chars,
                budget_chars=budget,
                elided_rows=elided,
                within_budget=True,
                was_over_budget=False,
                initial_over_budget_chars=0,
                reason="within_budget",
            )

        # Over budget: shrink hard, once, rather than shaving to just-fit.
        target = int(budget * SHRINK_TARGET_FRACTION)
        logger.warning(
            f"Request over budget: {chars} chars > {budget} "
            f"(max_context_tokens={self.max_context_tokens}, {self.chars_per_token:.2f} chars/token). "
            f"Eliding oldest/largest rows down to {target} chars ({SHRINK_TARGET_FRACTION:.0%} of budget) "
            f"so the shrunk prefix can serve many later turns instead of one."
        )
        elided += self._elide_until(paired, tools, assembled_extra, target, exempt)
        self._compact_handles(paired)

        body = self._compose(messages, tools, assembled_extra)
        chars = payload_chars(body)
        within = chars <= budget
        if not within:
            logger.error(
                f"Request still {chars} chars after eliding every elidible row (budget {budget}): "
                f"the un-elidible floor exceeds the budget — system prompt, tool schemas, the two "
                f"most recent rows, and one handle per elided row ({elided} of them). Elision cannot "
                f"fix this. Sending anyway — raise max_context_tokens or shrink the prompt / tool set."
            )
        else:
            logger.info(f"Request elided to {chars} chars, {elided} row(s) replaced by handles (budget {budget})")
        return self._result(
            body=body,
            chars=chars,
            budget_chars=budget,
            elided_rows=elided,
            within_budget=within,
            was_over_budget=True,
            initial_over_budget_chars=initial_over,
            reason="elided" if within else "floor_exceeds",
        )

    @staticmethod
    def _result(
        *,
        body: dict[str, Any],
        chars: int,
        budget_chars: int,
        elided_rows: int,
        within_budget: bool,
        was_over_budget: bool,
        initial_over_budget_chars: int,
        reason: str,
    ) -> AssembledRequest:
        """Build the result, including the observation buckets the metrics record.

        ``handle_chars`` counts handle *content*; ``non_handle_chars`` is the
        serialized payload minus that content, so it also carries JSON
        structure, the system prompt, tool schemas and every retained row.  The
        two are deliberately not a second budget — they exist so operators can
        tell which half of an oversized payload is actually growing.
        """
        handle_rows, handle_chars = RequestAssembler._handle_stats(body["messages"])
        return AssembledRequest(
            body=body,
            chars=chars,
            budget_chars=budget_chars,
            elided_rows=elided_rows,
            within_budget=within_budget,
            was_over_budget=was_over_budget,
            initial_over_budget_chars=initial_over_budget_chars,
            over_budget_chars=max(chars - budget_chars, 0) if budget_chars > 0 else 0,
            handle_rows=handle_rows,
            handle_chars=handle_chars,
            non_handle_chars=max(chars - handle_chars, 0),
            reason=reason,
        )

    @staticmethod
    def _handle_stats(messages: list[dict[str, Any]]) -> tuple[int, int]:
        """``(rows, content chars)`` of elision handles in a wire message list."""
        rows = 0
        chars = 0
        for message in messages:
            content = message.get("content")
            if isinstance(content, str) and content.startswith(_HANDLE_PREFIX):
                rows += 1
                chars += len(content)
        return rows, chars

    @staticmethod
    def _handle_limit(env_name: str, default: int) -> int:
        """Resolve a non-negative cap; invalid values fall back loudly."""
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            logger.warning(f"Invalid {env_name}={raw!r}, using {default}")
            return default
        if value < 0:
            logger.warning(f"{env_name}={value} is negative, treating as unlimited (0)")
            return 0
        return value

    def _compact_handles(self, paired: list[tuple[dict[str, Any], dict[str, Any] | None]]) -> tuple[int, int]:
        """Shorten old elision handles when the handle floor exceeds its cap.

        Only *shortening* happens here; rows are never removed.  That keeps tool
        pairing, ``psi_input.current_user_index`` and the message count intact,
        which is why this is the chosen strategy (see
        ``HANDLE_MAX_ROWS_ENV`` for what is deferred).

        Newest ``_KEEP_INDIVIDUAL_HANDLES`` handles keep the full format because
        they are the ones the live turn is most likely to use.  Rewriting is
        deterministic from oldest to newest, so the same history produces the
        same bytes on every later turn and the upstream prefix cache survives.

        Returns ``(handles shortened, content chars saved)``.  The caller adds
        the saved chars back when computing the pre-elision overshoot, so a
        request rescued only by this compaction is still recorded in the metrics.
        """
        max_chars = self._handle_limit(HANDLE_MAX_CHARS_ENV, DEFAULT_MAX_HANDLE_CHARS)
        max_rows = self._handle_limit(HANDLE_MAX_ROWS_ENV, DEFAULT_MAX_HANDLE_ROWS)
        if max_chars <= 0 and max_rows <= 0:
            return 0, 0

        handles = [
            (projected, content)
            for projected, _ in paired
            if isinstance(content := projected.get("content"), str) and content.startswith(_HANDLE_PREFIX)
        ]
        if not handles:
            return 0, 0

        rows = len(handles)
        chars = sum(len(content) for _, content in handles)
        if (max_chars <= 0 or chars <= max_chars) and (max_rows <= 0 or rows <= max_rows):
            return 0, 0

        if max_rows > 0 and rows > max_rows:
            # Shortening cannot lower the row count.  Say so rather than
            # claiming a cap that is not enforced; the metrics carry the real
            # number so the whole-turn merge can be scheduled from real data
            # instead of guessed.
            logger.warning(
                f"Elision handle rows {rows} exceed {HANDLE_MAX_ROWS_ENV}={max_rows}; "
                f"row merging is not implemented, only character shortening applies"
            )

        shortened = 0
        saved = 0
        preserve = {id(projected) for projected, _ in handles[-_KEEP_INDIVIDUAL_HANDLES:]}
        for projected, content in handles:
            if id(projected) in preserve:
                continue
            short = compact_elision_handle(content)
            if short == content:
                continue
            projected["content"] = short
            delta = len(content) - len(short)
            chars -= delta
            saved += delta
            shortened += 1
            if max_chars > 0 and chars <= max_chars:
                break
        return shortened, saved

    @staticmethod
    def _compose(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        extra: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build the body in the shape the AI layer expects.

        ``messages`` / ``tools`` / ``stream`` are pinned last-write-wins against
        ``extra`` so a stray ``messages`` key in request params cannot displace
        the payload the budget was just computed over — the same reason a call
        site would otherwise have to ``pop`` those three keys.
        """
        body: dict[str, Any] = {"messages": messages, "tools": tools, "stream": True}
        if extra:
            body |= {k: v for k, v in extra.items() if k not in ("messages", "tools", "stream")}
        return body

    def _reapply_sticky_elisions(
        self,
        paired: list[tuple[dict[str, Any], dict[str, Any] | None]],
    ) -> int:
        """Re-elide every row that was elided on an earlier turn.

        This is the half of hysteresis that is easy to leave out and impossible
        to notice by reading a single turn: without it the *next* turn projects
        the full row again, the payload grows back, elision fires again, and the
        prefix changes every turn — which is precisely the "full cache miss
        every turn" outcome that makes trimming worse than not trimming.
        """
        ordinals = self._role_ordinals(paired)
        count = 0
        for projected, source in paired:
            if source is None or id(source) not in self._elided_row_ids:
                continue
            content = projected.get("content")
            if not isinstance(content, str) or content.startswith(_HANDLE_PREFIX):
                continue
            projected["content"] = self._handle_for(projected, source, content, ordinals.get(id(source), 0))
            count += 1
        return count

    def _attach_reminder(
        self,
        paired: list[tuple[dict[str, Any], dict[str, Any] | None]],
        history: list[dict[str, Any]],
        reminder: Reminder,
    ) -> dict[str, Any] | None:
        """Append the reminder to the current user row's *projected* copy.

        Returns the source row it was attached to (so the caller can exempt it from
        elision), or ``None`` when there is no current user row to carry it.  The
        row is found by source identity at ``watermark - 1``, the same way the cloud
        path does, because projected indexes shift with compaction.  The projected
        dict is replaced by a fresh one, and a block list is replaced by a new list:
        the projection only shallow-copies the row, so editing either in place would
        edit the history the Conversation holds.
        """
        watermark = self._turn_watermark
        if watermark is None or watermark <= 0 or watermark > len(history):
            logger.warning("Reminder not attached: no active turn watermark")
            return None
        source = history[watermark - 1]
        if not isinstance(source, dict) or source.get("role") != "user":
            logger.warning("Reminder not attached: the turn's user row is not at the watermark")
            return None
        text = reminder.render()
        for index, (projected, candidate) in enumerate(paired):
            if candidate is not source:
                continue
            carried = dict(projected)
            content = projected.get("content")
            if isinstance(content, str):
                carried["content"] = f"{content}\n\n{text}"
            elif isinstance(content, list):
                carried["content"] = [*content, {"type": "text", "text": text}]
            else:
                logger.warning("Reminder not attached: unsupported user content shape")
                return None
            paired[index] = (carried, source)
            logger.debug(f"Reminder attached to the current user row ({len(reminder.listed)} listed)")
            return source
        logger.warning("Reminder not attached: the current user row is absent from the wire projection")
        return None

    def _exempt_row_ids(self, history: list[dict[str, Any]]) -> frozenset[int]:
        """Identities of the stored rows this turn produced.

        Resolved from stored rows rather than from positions in the projected
        list, because the two lists do not share an index space: the projection
        drops invalid legacy assistant rows and deletes the whole span before the
        last ``compacted``.  Comparing a stored-history watermark against a
        projected position would therefore exempt the wrong rows — and it would
        do so silently, exempting some arbitrary older row while leaving the
        undelivered reply elidible, i.e. reintroducing the bug while looking
        fixed.  ``id()`` is the same key hysteresis already uses.
        """
        watermark = self._turn_watermark
        if watermark is None:
            return frozenset()
        return frozenset(id(row) for row in history[watermark:] if isinstance(row, dict))

    def _elide_until(
        self,
        paired: list[tuple[dict[str, Any], dict[str, Any] | None]],
        tools: list[dict[str, Any]],
        extra: dict[str, Any] | None,
        target_chars: int,
        exempt: frozenset[int] = frozenset(),
    ) -> int:
        """Elide oldest-largest-first until the payload fits ``target_chars``.

        "Oldest and largest" rather than purely largest: age is what makes a row
        safe to lose (the model has already acted on it, and recent turns carry
        the live intent), while size is what makes eliding it worth the cache
        invalidation.  Ordering by size within the older half gets both without
        needing a weighting constant nobody could justify.

        Re-measures the whole body after each elision instead of subtracting
        estimated savings: the handle has its own length, JSON escaping makes
        the delta content-dependent, and the number this returns has to be the
        real one — it is what the ``within_budget`` verdict rests on.
        """
        candidates = self._elidible_candidates(paired, exempt)
        ordinals = self._role_ordinals(paired)
        count = 0
        for projected, source in candidates:
            if payload_chars(self._compose([p for p, _ in paired], tools, extra)) <= target_chars:
                break
            content = projected.get("content")
            if not isinstance(content, str):
                continue
            projected["content"] = self._handle_for(projected, source, content, ordinals.get(id(source), 0))
            self._elided_row_ids.add(id(source))
            count += 1
        return count

    @staticmethod
    def _elidible_candidates(
        paired: list[tuple[dict[str, Any], dict[str, Any] | None]],
        exempt: frozenset[int] = frozenset(),
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Elidible rows, oldest-half-largest-first.

        Excluded, each for its own reason:

        * ``system`` — the instruction set, and where compaction's summary
          lands (see ``_ELIDIBLE_ROLES``).
        * the last two rows — the current user turn and the assistant/tool
          exchange in flight.  Eliding what the model is answering *right now*
          would break the turn rather than trim it.
        * anything in ``exempt`` — rows this turn produced (see
          :meth:`begin_turn`).  The last-two guard was the only protection these
          had, and it stops covering them as soon as a third row lands: in a
          multi-round turn the assistant row from round 1 sits well inside
          ``paired[:-2]`` by round 3, behind several tool results.  Its content
          is output the user has not received yet, ``[SEND:]`` markers included.
        * rows already handled, and rows below ``_MIN_ELIDIBLE_CHARS``.
        * rows with non-string content (multimodal block lists): there is no
          single place to put a handle, and mangling the blocks is worse than
          keeping them.
        """
        if len(paired) <= 2:
            return []
        eligible: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
        for position, (projected, source) in enumerate(paired[:-2]):
            if source is None:
                continue
            if id(source) in exempt:
                continue
            if projected.get("role") not in _ELIDIBLE_ROLES:
                continue
            content = projected.get("content")
            # ``_MIN_ELIDIBLE_CHARS`` is what keeps already-elided rows out of
            # this list: a handle is ~40 chars, far under the floor, so it can
            # never be selected and re-elided.  An explicit ``_HANDLE_PREFIX``
            # check alongside this one would never fire, so no test could tell
            # it is there.  Kept as a comment instead of a dead branch — but note the coupling: if
            # the floor ever drops below the handle length, this needs the
            # explicit check back, and ``test_second_shrink_leaves_earlier_
            # handles_byte_identical`` is what will catch it.
            if not isinstance(content, str) or len(content) < _MIN_ELIDIBLE_CHARS:
                continue
            eligible.append((position, len(content), projected, source))

        # Oldest half first, biggest within it; then the newer half by size, so
        # a single enormous recent tool result is still reachable when the older
        # rows do not add up to the target.
        midpoint = max(len(eligible) // 2, 1)
        older = sorted(eligible[:midpoint], key=lambda e: -e[1])
        newer = sorted(eligible[midpoint:], key=lambda e: -e[1])
        return [(projected, source) for _, _, projected, source in older + newer]

    @staticmethod
    def _role_ordinals(paired: list[tuple[dict[str, Any], dict[str, Any] | None]]) -> dict[int, int]:
        """``id(row) -> this role's ordinal in the history (1-based)``.

        A handle has to point at one row in the history, and "which row" can only be defined
        by position. Using a memory address like ``id(row)`` as the handle is wrong: in a
        different process it points at something else, and after a restart it does not even
        point at the same row within the same conversation, so ``history_recall`` can only
        reject it and the model has no way to pull that row back — which shows up as a long
        task breaking off halfway, leaving the user to type "continue".

        Ordinals are counted **within a role** rather than as a global index: when rows of
        other roles are inserted into or swallowed from the history, a given row's ordinal
        stays the same, and it also survives compaction better.
        """
        counts: dict[str, int] = {}
        ordinals: dict[int, int] = {}
        for projected, source in paired:
            if source is None:
                continue
            role = str(projected.get("role", "?"))
            counts[role] = counts.get(role, 0) + 1
            ordinals[id(source)] = counts[role]
        return ordinals

    @staticmethod
    def _handle_for(projected: dict[str, Any], source: dict[str, Any], content: str, ordinal: int) -> str:
        """The placeholder text left in a row's place.

        Carries the original length and a handle so the model can tell the
        difference between "this was long and is retrievable" and "this was
        empty".  The handle is the tool call id where there is one (that is the
        identifier the model itself used to request the result) and otherwise
        the row's role plus its stored ordinal — enough to find the row in the
        session's history JSONL, which is where the original still is.

        Plus, *only* for a row that delivered files, the names it delivered.
        Without that, eliding last turn's assistant row leaves the model reading a
        transcript in which it never sent the document, so it re-sends it or
        denies having sent it — the cross-turn half of the bug whose same-turn
        half ``begin_turn``'s exemption closes.  The exemption cannot be widened
        to cover it: the span would have to reach back over a whole task, which
        has no bound, whereas elision is the one mechanism that actually enforces the budget.
        Conditional and capped because the handle is paid once per elided row —
        see ``ELISION_SENT_FILES_NOTE`` and ``render_sent_files_note``, which is
        also where the reason it never renders a scannable ``[SEND:]`` lives.

        Takes the content rather than its length because the note is decoded from
        the text being replaced; this is the last point at which it is still here.
        """
        role = str(projected.get("role", "?"))
        call_id = source.get("tool_call_id")
        handle = str(call_id) if isinstance(call_id, str) and call_id else f"{role}#{ordinal:06d}"
        name = source.get("name")
        label = f" ({name})" if isinstance(name, str) and name else ""
        return ELISION_HANDLE_TEMPLATE.format(
            kind=role,
            chars=len(content),
            label=label,
            sent=render_sent_files_note(content),
            handle=handle,
        )
