from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import anyio
import anyio.lowlevel
from aiohttp import web
from anyio import WouldBlock
from loguru import logger

from psi_agent import metrics
from psi_agent._appdata import resolve_appdata_root, upload_record_for_path
from psi_agent.protocol import (
    FINISH_REASON_COMPACTION_NEEDED,
    FINISH_REASON_ERROR,
    FINISH_REASON_STOP,
    FINISH_REASON_TOOL_CALLS,
    REASONING_KIND_APPROVAL,
    REASONING_KIND_THINKING,
    REASONING_KIND_TOOL_CALL,
    REASONING_KIND_TOOL_RESULT,
)
from psi_agent.session.ai_client import AiClient
from psi_agent.session.channel_adapter import ChannelAdapter
from psi_agent.session.content_roots import content_roots_from_env, roots_with_agent_top
from psi_agent.session.conversation import Conversation
from psi_agent.session.effect_reminder import Reminder, pending_reminder
from psi_agent.session.event_protocol import EventProtocolError, parse_event_envelope
from psi_agent.session.file_serving import OutboundSendGate, send_path_allowed
from psi_agent.session.history_display import (
    COMPACTED_COVERS_KEY,
    KIND_CHAT,
    KIND_COMPACTED,
    RECEIPT_DELIVERED_KEY,
    RETRY_DRAFT_KEY,
    STOPPED_BY_USER,
    TURN_CONTEXT_KEY,
    TURN_EFFECTS_KEY,
    TURN_STOPPED_KEY,
    extract_recv_paths,
    message_kind,
    strip_transfer_markers,
    truncate_tool_result,
    with_kind,
)
from psi_agent.session.mcp import McpConnections, McpServer
from psi_agent.session.prompt_budget import (
    log_cache_observation,
    log_request_fixed_cost,
    log_tool_schema_size,
    system_prompt_chars,
)
from psi_agent.session.protocol import (
    DEFAULT_MAX_TOOL_ROUNDS,
    AgentChunk,
    AgentError,
    AgentRunResult,
    AgentRunStatus,
    AgentStopCause,
    AiDelta,
    ModelUsage,
    max_rounds_notice,
)
from psi_agent.session.request_assembly import AssembledRequest, RequestAssembler
from psi_agent.session.runtime_context import runtime_scope, sender_of_message, surface_of_message
from psi_agent.session.schedule_approval import ApprovalStore
from psi_agent.session.schedule_registry import ScheduleRegistry
from psi_agent.session.send_delivery import missing_send_paths, send_marker_suffix
from psi_agent.session.side_effects import (
    attach_to_agent_error,
    attach_to_exception,
    begin_turn,
    current_effect_payload,
    end_turn,
    payload_has_uncertain_effect,
    record_tool_failure,
    record_tool_result,
)
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_activation import activation_enabled, described_tool_name, merge_activated
from psi_agent.session.tool_ai_socket import tool_ai_socket_scope
from psi_agent.session.tool_defs import ToolDefsCache, build_tool_defs
from psi_agent.session.tool_exposure import select_exposed, tier_from_env
from psi_agent.session.tool_guard import screen_tool_call
from psi_agent.session.tool_permissions import ToolPermissions, declined, denied, no_approver
from psi_agent.session.tool_registry import ToolFunction, ToolRegistry
from psi_agent.session.trigger_registry import TriggerRegistry
from psi_agent.session.turn import (
    RoundState,
    ToolCall,
    TurnMetrics,
    TurnState,
    assistant_message,
    parse_tool_call,
)

COMPACTION_COOLDOWN_FRACTION = 0.1
"""Share of the threshold that must accrue before compaction may run again.

Guards against back-to-back compactions when the system prompt itself is a large
fraction of the threshold — in that regime the signal re-fires every turn but
compaction cannot shrink the system prompt, so each pass costs an LLM call and
erodes older context without lowering ``prompt_tokens``.
"""

MIN_SUMMARY_CHARS = 200
"""Below this, a *large* history's summary is treated as a failed compaction.

A compaction that summarizes hundreds of turns cannot legitimately come back as
one line.  A long history's summary can come back as exactly
``HEARTBEAT_OK`` — the model had answered the transcript instead of summarizing
it, and the result was written to the ``compacted`` row and carried forward from
then on.  Rejecting the write costs one un-compacted turn; accepting it silently
discards the conversation.

Only meaningful together with ``MIN_SOURCE_CHARS``: a short conversation has a
legitimately short summary, so the floor cannot be absolute.
"""

MIN_SOURCE_CHARS = 2000
"""How much conversation must exist before a short summary is suspicious.

Guards the length floor against firing on small histories, where "three turns in,
one sentence out" is the correct result rather than a hijack.  A hijacked
summary looks like a transcript of many thousands of characters reduced to a few
words, nowhere near this line, so the gap between legitimate and catastrophic is
orders of magnitude, not a close call.
"""

HIJACK_ECHO_PREFIXES = ("HEARTBEAT_OK",)
"""Canned replies that, when they *open* a summary, mean the model complied.

Matched only as a prefix, and only ever as a supplement to the length floor.
The floor alone misses some hijacked summaries, for example a long summary whose
chained ``<existing-summary>`` fence has the poisoned ``HEARTBEAT_OK`` at its
head.  Prefix-matching catches those.

Substring matching is rejected: legitimate summaries *of* file-delivery turns
contain ``[SEND:``, and banning the marker outright would throw those away — a
summary is allowed to describe instructions, it just must not be one.
"""

_HISTORY_PROVENANCE_KEY = "_psi_history_provenance"

APPROVALS_PARAM = "approvals"
"""Request field a channel sets to ``true`` when it answers ``POST /approvals/{id}``."""


_NOT_FOR_HOOKS = frozenset(
    {"role", "content", "kind", "turn_context", "session_id", APPROVALS_PARAM, _HISTORY_PROVENANCE_KEY}
)


def _can_answer_approvals(state: TurnState) -> bool:
    return state.kind == KIND_CHAT and state.request_params.get(APPROVALS_PARAM) is True


TOOL_BATCH_LIVELOCK_SECONDS = 30.0
"""How long the tool batch may sit in ``__aexit__`` before it is called a livelock.

A module constant rather than an env var **on purpose**: this is a "the process is
broken" threshold, not a tuning knob.  Nothing legitimate wants it changed, and
an external field would be one more thing to get wrong on a machine where
``workspace/tools/`` is already hand-deployed with no gate.

30s is well past any legitimate tool batch: individual tools that take longer than
this are the ones being hunted with ``elapsed_ms`` on the result line, and they
still let the task group *exit*.  The livelock does not.
"""

_LIVELOCK_POLL_SECONDS = 0.25
"""How often the watchdog re-reads the cancel counters.

The busy-spin re-schedules itself through ``loop.call_soon``, so ordinary timer
callbacks and other tasks **do** still run (a repeating timer keeps
firing on schedule throughout).  That is what makes an in-process watchdog
possible at all — the loop is saturated, not wedged.
"""

_LIVELOCK_CANCEL_CHURN = 100
"""Cancel-delivery retries within one poll that mean "self-cancel", not "slow".

``asyncio.Task.cancelling()`` counts how many times cancellation was delivered.
In the livelock shape the stuck tool task climbs by tens of thousands per second,
because anyio retries delivery on every loop iteration and the target never
reaches ``cancelled``.  A tool that is merely slow
— even one blocked in ``sleep(3600)`` inside the same task group — sits at exactly
0 for as long as you care to watch.

The gap is several orders of magnitude, so the constant is nowhere near a close call;
it only has to be above "a handful of legitimate cancel attempts".
"""


def _livelock_suspects(
    tasks: dict[int, asyncio.Task[None]],
    baseline: dict[int, int],
) -> dict[int, int]:
    """Which in-flight tool tasks are absorbing cancellations instead of dying.

    Returns ``index -> churn`` for tasks whose ``cancelling()`` counter advanced by
    more than :data:`_LIVELOCK_CANCEL_CHURN` since ``baseline``.

    Read-only by construction: the whole point is that the probe adds no new
    cancellation path.  Nothing here calls ``cancel()``, and the cycle could not
    be broken even if it did — cancelling the child that awaits the stuck task
    changes nothing, because the child is parked on a task that can
    never complete.
    """
    suspects: dict[int, int] = {}
    for idx, task in tasks.items():
        if task.done():
            continue
        churn = task.cancelling() - baseline.get(idx, 0)
        if churn > _LIVELOCK_CANCEL_CHURN:
            suspects[idx] = churn
    return suspects


METRIC_OUTCOME_NORMAL = "normal"
METRIC_OUTCOME_TIMEOUT = "timeout"
METRIC_OUTCOME_CANCELLED = "cancelled"
METRIC_OUTCOME_ERROR = "error"
"""The four end-of-turn causes the cost report distinguishes.

**Not** a rename of ``AgentStopCause``.  That enum has four values too, but they
answer a different question and only one of them — ``MODEL_COMPLETED`` — is even
about success; the other three (``MODEL_STOPPED`` / ``AGENT_TURN_LIMIT`` /
``INVALID_MODEL_STREAM``) are all *normal returns of the runtime* that happen to
carry an unfinished answer.  Meanwhile cancellation and timeout never produce a
stop cause at all: they leave ``run()`` as exceptions through the
``except BaseException`` path, so a mapping keyed only on the enum would record
every cancelled turn as whatever the last round happened to set.

The mapping, therefore:

- exception is ``CancelledError`` (or anyio's cancelled exception) → ``cancelled``
- exception is ``TimeoutError`` → ``timeout``
- any other exception, or an error ``finish_reason`` from the stream → ``error``
- returned normally → ``normal``, with the runtime's ``stop_cause`` recorded
  *beside* it rather than folded into it, so "completed" and "hit the round
  ceiling" stay separable without inventing a fifth outcome value.
"""


def _usage_fields(usage: ModelUsage | None) -> dict[str, object]:
    """Cost inputs as metric fields, with **missing kept distinct from zero**.

    ``usage is None`` means no upstream ``usage`` object arrived, so every count goes
    out as JSON ``null`` alongside ``usage_reported=False``.  Writing 0 instead would
    assert the turn was free, and the cost report has no way to tell that apart from
    a genuinely free turn — the day's total would come out *lower* exactly when the
    upstream was least healthy.

    One function for both ``turn`` and ``compaction`` rows so the two cannot drift
    into different spellings of the same field, which would make a summed report
    silently skip one of them.
    """
    if usage is None:
        return {
            "usage_reported": False,
            "model": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cached_tokens": None,
            "reasoning_tokens": None,
        }
    return {
        "usage_reported": usage.reported,
        "model": usage.model,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": usage.cached_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }


def _tools_fingerprint(tool_defs: list[dict[str, Any]]) -> str:
    """Short stable hash of the request's tool array.

    Cache-hit observations are only actionable if a change can be attributed to
    the tool surface rather than to the prompt or history.  Sorted keys keep the
    fingerprint stable across dict construction order.
    """
    payload = json.dumps(tool_defs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


async def _record_budget_overrun(
    assembled: AssembledRequest,
    *,
    session_id: str,
    turn_index: int,
    round_index: int,
    max_context_tokens: int,
    chars_per_token: float,
    calibrated: bool,
    tools_exposed: int,
    tools_total: int,
    tool_schema_chars: int,
    prompt_chars: int,
) -> None:
    """Write one durable row for a request that exceeded its budget.

    Why a separate ``event`` rather than fields on the ``turn`` row: the host
    monitor runs outside the process and needs a cheap, self-describing
    trigger.  ``turn`` rows do not currently carry a budget verdict, and a
    monitor that recomputed one from prompt tokens would miss exactly the
    failures this exists for — an un-elidible floor rejected before any usage
    arrives.  ``metrics.record`` swallows its own failures, so an unwritable
    metrics file cannot take the turn down.
    """
    await metrics.record(
        "budget_overrun",
        session_id=session_id,
        turn_index=turn_index,
        round_index=round_index,
        request_chars=assembled.chars,
        budget_chars=assembled.budget_chars,
        pre_elision_over_chars=assembled.initial_over_budget_chars,
        over_by_chars=assembled.over_budget_chars,
        max_context_tokens=max_context_tokens,
        chars_per_token=chars_per_token,
        chars_per_token_calibrated=calibrated,
        elided_rows=assembled.elided_rows,
        handle_rows=assembled.handle_rows,
        handle_chars=assembled.handle_chars,
        non_handle_chars=assembled.non_handle_chars,
        within_budget=assembled.within_budget,
        reason=assembled.reason,
        tools_exposed=tools_exposed,
        tools_total=tools_total,
        tool_schema_chars=tool_schema_chars,
        prompt_chars=prompt_chars,
    )


def _sum_usage(left: ModelUsage | None, right: ModelUsage) -> ModelUsage:
    """Add two usage reports, keeping "not measured" from contaminating the sum.

    Used where one logical unit of work makes more than one model call (compaction
    retries).  ``None + 5`` is 5, not ``None``: the one call that did report is real
    spend and dropping it would under-report.  ``None + None`` stays ``None`` —
    nothing was measured, and a 0 there would claim the call was free.
    """

    def _add(a: int | None, b: int | None) -> int | None:
        if a is None:
            return b
        if b is None:
            return a
        return a + b

    if left is None:
        return right
    return ModelUsage(
        reported=left.reported or right.reported,
        # Last model wins: a differing second id means the retry was served by
        # another model, and that is the one whose price applies to the summary
        # actually kept.
        model=right.model or left.model,
        prompt_tokens=_add(left.prompt_tokens, right.prompt_tokens),
        completion_tokens=_add(left.completion_tokens, right.completion_tokens),
        total_tokens=_add(left.total_tokens, right.total_tokens),
        cached_tokens=_add(left.cached_tokens, right.cached_tokens),
        reasoning_tokens=_add(left.reasoning_tokens, right.reasoning_tokens),
    )


def _metric_outcome(exc: BaseException | None, *, had_error_chunk: bool) -> str:
    """Map how a turn ended onto the four values above.

    ``had_error_chunk`` covers the case with no exception to inspect: a non-200 from
    the AI layer arrives as a ``finish_reason=error`` delta and the turn returns
    normally, which would otherwise be indistinguishable from a real answer.
    """
    if exc is not None:
        # ``anyio.get_cancelled_exc_class()`` rather than ``asyncio.CancelledError``
        # directly: on a trio backend they are different classes, and this must not
        # quietly reclassify every cancellation as an error on one of the two.
        if isinstance(exc, anyio.get_cancelled_exc_class()):
            return METRIC_OUTCOME_CANCELLED
        if isinstance(exc, TimeoutError):
            return METRIC_OUTCOME_TIMEOUT
        return METRIC_OUTCOME_ERROR
    return METRIC_OUTCOME_ERROR if had_error_chunk else METRIC_OUTCOME_NORMAL


RECENT_TURNS_MARKER = "\n[Recent turns]\n"
"""Separator ``compact_history`` puts between the summary and the verbatim tail.

The tail is raw conversation text, so it would mask a collapsed summary from any
length check applied to the whole return value.
"""


def _summary_looks_hijacked(summary: str, source_chars: int) -> bool:
    """Whether a compaction summary collapsed instead of summarizing.

    Catches a known failure mode: the model treats the
    transcript as the live request and answered it, so the "summary" of hundreds
    of turns came back as a single line — ``HEARTBEAT_OK``, 12 characters.

    Two signals: the summary is implausibly short for how much went in, or it
    *opens* with a canned reply, which is what a compliance echo looks like even
    when the surrounding text is long.  Together they flag the collapsed
    summaries without flagging long legitimate ones.

    ``source_chars`` is how much conversation was handed to the compaction: the
    length test only applies once there is enough input that a one-liner cannot
    be the right answer.  Only the part before the verbatim recent tail is
    measured, and an *empty* summary part is legitimate — with nothing older than
    the verbatim window, ``compact_history`` returns the tail alone.

    Not a full detector.  A hijacked response that is both long and does not
    begin with a known canned reply still gets through; the point is that the
    catastrophic case — an entire conversation replaced by one line, then chained
    forward forever — cannot be written silently.
    """
    head = summary.split(RECENT_TURNS_MARKER, 1)[0].strip()
    if not head:
        return False
    if source_chars >= MIN_SOURCE_CHARS and len(head) < MIN_SUMMARY_CHARS:
        return True
    # A chained summary wraps the previous one in a fence; the echo then sits
    # just inside it rather than at character zero.
    probe = head[:120].replace("<existing-summary>", "").replace("</existing-summary>", "").strip()
    return probe.startswith(HIJACK_ECHO_PREFIXES)


def _conversation_chars(messages: list[dict[str, Any]]) -> int:
    """Rough size of what a compaction was asked to summarize."""
    return sum(len(m["content"]) for m in messages if isinstance(m.get("content"), str))


class ClearStatus(StrEnum):
    """How ``SessionAgent.clear_context`` ended — one value per ``POST /clear`` branch.

    ``BUSY_*`` are refusals, not failures: the user retries and gets what they
    asked for.  They are split rather than merged because the advice differs —
    a running turn ends when it ends (a single long tool call can run for minutes),
    a compaction ends in seconds.
    """

    CLEARED = "cleared"
    BUSY_TURN = "busy_turn"
    BUSY_COMPACTION = "busy_compaction"


@dataclass(frozen=True)
class ClearResult:
    """What one ``POST /clear`` actually did (drives both the JSON and the logs)."""

    status: ClearStatus
    cleared: int = 0
    persisted: bool = False


class NewSessionStatus(StrEnum):
    """How ``SessionAgent.prepare_new_session`` ended — one value per ``POST /new`` branch.

    ``READY`` means "no turn is running, the Gateway may rotate now".  The new Session is
    spawned by the Gateway's ``SessionManager`` (via a channel manager),
    because the Session process does not own any other Session — what this side owns is
    the one fact the Gateway cannot see: whether a turn is running.

    ``BUSY_*`` are refusals, not failures, and they are the same two cases ``/clear``
    refuses: a running turn ends when it ends, a compaction ends
    in seconds.  Both receipts tell the user exactly that.
    """

    READY = "ready"
    BUSY_TURN = "busy_turn"
    BUSY_COMPACTION = "busy_compaction"


@dataclass(frozen=True)
class NewSessionResult:
    """What one ``POST /new`` preflight saw (drives both the JSON and the receipt)."""

    status: NewSessionStatus
    session_id: str = ""
    messages: int = 0


class AgentRun:
    """One in-flight agent run: an ``AgentChunk`` stream plus its terminal result.

    Async-iterable, so callers keep the familiar ``async for chunk in run``
    shape.  ``result`` is ``None`` until the stream is exhausted, then holds an
    ``AgentRunResult``.  A run that fails raises ``AgentError`` out of the
    iteration and leaves ``result`` at ``None`` — result and error are mutually
    exclusive by construction.

    Abandoning a run early (``break``, cancellation, client disconnect) also
    leaves ``result`` at ``None``: the run never reached a terminal state, and
    guessing one would be worse than saying nothing.
    """

    def __init__(self, start: Callable[[AgentRun], AsyncGenerator[AgentChunk]]) -> None:
        # The loop needs to hand its result back to *this* object, so it is
        # started with the run already in hand rather than wired up afterwards.
        self._result: AgentRunResult | None = None
        self._chunks = start(self)

    @property
    def result(self) -> AgentRunResult | None:
        """Terminal result, or ``None`` if the run has not finished normally."""
        return self._result

    def _set_result(self, result: AgentRunResult) -> None:
        """Called by the agent loop at each normal exit.  Internal."""
        self._result = result

    def __aiter__(self) -> AgentRun:
        return self

    async def __anext__(self) -> AgentChunk:
        return await self._chunks.__anext__()

    async def aclose(self) -> None:
        """Close the underlying generator — lets ``aclosing(run)`` work."""
        await self._chunks.aclose()


class SessionAgent:
    """The session runtime — conversation state, tools, schedules, and the
    lock that serialises concurrent channel requests.

    **Delegation pattern**: all state lives in four registries
    (``ToolRegistry``, ``ScheduleRegistry``, ``SystemPrompt``,
    ``Conversation``) while the agent holds only the ``AiClient``,
    ``ChannelAdapter``, ``Lock``, and ``max_tool_rounds``.

    Design principle: ``__init__`` takes already-built components.
    ``create()`` is the async factory that assembles everything from a
    workspace directory (and optional agent package).  ``handle_request()``
    owns the full request lifecycle: parse → lock+prepare → run → write.
    """

    def __init__(
        self,
        *,
        ai_client: AiClient,
        channel_adapter: ChannelAdapter | None = None,
        conversation: Conversation | None = None,
        tool_registry: ToolRegistry | None = None,
        schedule_registry: ScheduleRegistry | None = None,
        trigger_registry: TriggerRegistry | None = None,
        system_prompt: SystemPrompt | None = None,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        workspace_path: Path | None = None,
        agent_path: Path | None = None,
        max_context_tokens: int = -1,
        request_assembler: RequestAssembler | None = None,
        appdata_root: str = "",
        permissions: ToolPermissions | None = None,
    ) -> None:
        self._ai_client = ai_client
        self._permissions = (permissions or ToolPermissions()).with_hook(
            (system_prompt or SystemPrompt()).tool_permission
        )
        self._approvals: dict[str, tuple[anyio.Event, list[bool]]] = {}
        self._channel_adapter = channel_adapter or ChannelAdapter()
        self._conversation = conversation or Conversation()
        self._tool_registry = tool_registry or ToolRegistry()
        self._schedule_registry = schedule_registry or ScheduleRegistry()
        self._trigger_registry = trigger_registry or TriggerRegistry()
        self._system_prompt = system_prompt or SystemPrompt()
        self._max_tool_rounds = max_tool_rounds
        self._lock = anyio.Lock()
        # The task driving the turn currently on the wire, plus whether the user
        # asked for it to stop.  A turn is cancelled by cancelling that task (see
        # ``request_stop``) — the loop, the AI stream and the tool batch all await
        # inside it, so one ``cancel()`` reaches every one of them.  ``None`` means
        # no turn is driving a request right now, which is also how a repeated
        # stop stays idempotent.
        self._turn_task: asyncio.Task[Any] | None = None
        self._turn_stop_requested = False
        self._workspace_path = workspace_path
        self._agent_path = agent_path
        # Where the upload ledger lives; the retry draft resolves attachment
        # ids against it. Empty → resolve through the same helper as history.
        self._appdata_root = appdata_root
        self._tokens_at_last_compaction: int | None = None
        # Compaction is deferred out of the lock: the turn records the signal
        # here and ``drain_pending_compaction`` spends the LLM call after the
        # lock is released.  ``_compaction_in_flight`` keeps two drains from
        # summarizing the same conversation at once.
        self._pending_compaction: tuple[int, int] | None = None
        self._compaction_in_flight = False
        # After-turn hook (Fusion Memory ingest, profile) is tail work too.
        # Awaiting it inside the chat generator keeps the SSE open after the
        # reply is already on screen: the SPA stop button stays, the next
        # send queues, and Stop then discards the finished bubbles.
        # Production spawns the drain on the session task group; tests with
        # no group await it inline so the hook still runs before ``run()`` ends.
        self._pending_after_turns: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self._after_turn_draining = False
        # ``Any`` matches ``ScheduleRegistry.start_all``: ty cannot resolve
        # ``anyio.abc.TaskGroup`` (BrokenWorkerInterpreter has no such attr).
        self._bg_tasks: Any = None
        # Turn ordinal for the metrics row.  Per-session and in-memory: it orders
        # this process's turns for a reader who has the jsonl, and is deliberately
        # not persisted — a session can be long-lived but the number's only job
        # is sequencing within a run, so restoring it would mean a second source of
        # truth for something no one reasons about across restarts.
        self._turn_seq = 0
        # One per session: it carries the calibrated chars/token ratio and the
        # set of rows already elided, both of which must persist across turns
        # for hysteresis to mean anything.
        self._request_assembler = request_assembler or RequestAssembler(max_context_tokens=max_context_tokens)
        # ``tools`` is part of the upstream prefix-cache key, and the registry is
        # re-read every turn — so the array is frozen per Session rather than
        # rebuilt. See ``session/tool_defs.py``.
        self._tool_defs_cache = ToolDefsCache()
        # Read once per Session, not per turn: the array is frozen after its first
        # assembly anyway, so re-reading the env mid-Session could only produce a
        # gear that the frozen array no longer reflects — a switch that appears to
        # do nothing is worse than one that takes effect on the next Session.
        self._exposure_tier = tier_from_env()
        # Tools the model has asked to see through ``tool_describe``.  This is the
        # one sanctioned exception to the frozen array (see ``tool_activation``):
        # the base stays at the narrowed set, and each entry here is a schema the
        # model explicitly requested, appended from the round after it asked.
        # Session-scoped, not global — one Session's activation must not leak into
        # another pack's array.
        self._activation_enabled = activation_enabled()
        self._activated_tools: dict[str, ToolFunction] = {}
        # Base names of the last assembly; lets the activation hook skip tools the
        # model can already call without growing the activation set.
        self._base_tool_names: frozenset[str] = frozenset()

    @property
    def workspace_path(self) -> Path | None:
        """This Session's workspace root, or ``None`` when it has no folder.

        Read-only accessor for ``GET /files`` (``session/server.py``): outbound
        outbound file transfer confines every read to this root, and the
        server holds only the agent. ``None`` makes that endpoint refuse
        outright — no root, nothing safe to serve.
        """
        return self._workspace_path

    def has_tool(self, name: str) -> bool:
        """Whether *name* is loaded in this Session's tool registry right now.

        Lets a client ask "can this Session take that call" instead of inferring it from
        which pack the Session was started with. Reads the live registry, so it also
        reflects a hot reload.
        """
        return self._tool_registry.get(name) is not None

    @property
    def session_id(self) -> str:
        """This Session's id — the identity ``session.live_agent`` registers under.

        Read-only accessor for ``serve_session``: the id lives on the Conversation,
        and out-of-band resumes address an agent by the same id a tool reads from
        ``runtime_context.get_session_id()``.
        """
        return self._conversation.session_id

    # -- factory --------------------------------------------------------------

    @classmethod
    async def create(
        cls,
        *,
        ai_socket: str,
        workspace_path: Path,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        session_id: str | None = None,
        agent_path: Path | None = None,
        appdata_root: str = "",
        active_schedules: set[str] | None = None,
        deactive_schedules: set[str] | None = None,
        permissions: ToolPermissions | None = None,
    ) -> SessionAgent:
        """Production entry point.

        *workspace_path* is the user open-folder (relative file tools) and owns
        **schedules** (``schedules/``).
        *agent_path* loads tools / system / **triggers** (``triggers/``); when omitted, falls
        back to *workspace_path* (single-root compatibility).
        *appdata_root* holds history JSONL; empty → resolve via
        ``PSI_APPDATA`` / platformdirs.

        *active_schedules* / *deactive_schedules* decide, per entry, which
        schedules under ``{workspace}/schedules`` this Session fires: a whitelist
        of ``None`` / empty fires none (the default for user Sessions),
        ``{ACTIVATE_ALL}`` fires all, a named set fires only those ``name`` s;
        the blacklist wins and subtracts the ones assigned elsewhere.
        **Activation is a property of (session x schedule)** — two Sessions on
        the same workspace may activate disjoint subsets, and non-activated
        entries are still loaded into the registry (readable, refreshable), they
        just get no runner. Deliberate: a channel spawns one Session per upstream
        user id, so a schedule must be activated by exactly one Session or the reminder
        gets multiplied by the number of live sessions; the Gateway's
        ``SchedulerManager`` keeps exactly one fully activated (``ACTIVATE_ALL``)
        scheduler Session per workspace. Only the wildcard plus a blacklist (not
        an enumerated whitelist) fires ``TASK.md`` files created later on.
        """
        agent_root = agent_path if agent_path is not None else workspace_path

        ai_client = AiClient(ai_socket)
        conversation = await Conversation.from_workspace(
            workspace_path,
            session_id,
            appdata_root=appdata_root,
        )
        # Content roots, when the deployment declares any, are the tool layers:
        # the agent package becomes the top (most specific) root so a user's own
        # tools still override the shared ones, and the shared roots below it are
        # identified by name — which is what lets many workspaces mount one
        # shared root and compile it once. Nothing declared → the previous
        # single-dir load, unchanged.
        content_roots = content_roots_from_env()
        if content_roots:
            # One ladder for every content kind — tools, triggers, systems — so
            # the three cannot disagree about which roots exist or in what order.
            # ``roots_with_agent_top`` appends the agent package as the most
            # specific root; see ``content_roots`` for why its name is a name and
            # not ``str(agent_root.resolve())``.
            ladder = roots_with_agent_top(agent_root, content_roots)
            tool_registry = await ToolRegistry.load_content_roots(ladder, conversation.session_id)
        else:
            ladder = []
            tool_registry = await ToolRegistry.load(agent_root / "tools", conversation.session_id)
        # Deliberate: schedules stay anchored to ``workspace_path`` and do not follow the
        # layering into agent_root / content roots. A schedule answers "whose reminder is
        # this?" — it belongs to the mounting side, to this user's workspace, and a content
        # root cannot answer that question. Unifying it with agent_root for tidiness would
        # silently drop every user's schedules.
        # The approval record is keyed by (workspace, capability pack): the same
        # ``tool: python_run`` line is inert in a calendar-only pack and arbitrary code
        # execution in the desktop pack, so ``agent_root`` has to travel with it.
        schedule_registry = await ScheduleRegistry.load(
            workspace_path / "schedules",
            active_names=active_schedules,
            deactive_names=deactive_schedules,
            approvals=await ApprovalStore.from_appdata(appdata_root),
            workspace=str(workspace_path),
            agent=str(agent_root),
        )
        if ladder:
            trigger_registry = await TriggerRegistry.load_content_roots(ladder)
            system_prompt = await SystemPrompt.from_content_roots(ladder, conversation.session_id)
        else:
            trigger_registry = await TriggerRegistry.load(agent_root / "triggers")
            system_prompt = await SystemPrompt.from_workspace(agent_root, conversation.session_id)

        return cls(
            ai_client=ai_client,
            conversation=conversation,
            tool_registry=tool_registry,
            schedule_registry=schedule_registry,
            trigger_registry=trigger_registry,
            system_prompt=system_prompt,
            max_tool_rounds=max_tool_rounds,
            workspace_path=workspace_path,
            agent_path=agent_root,
            appdata_root=appdata_root,
            permissions=permissions,
        )

    # -- delegation -----------------------------------------------------------

    @asynccontextmanager
    async def turn_lock(self) -> AsyncIterator[None]:
        """Hold the session lock for one turn, then compact **after** releasing it.

        Every path that drives a turn takes this instead of ``self._lock``
        directly, because the deferral only works if it is impossible to forget:
        a call site that acquires the raw lock and never drains would leave the
        session permanently un-compacted, and nothing would fail loudly —
        elision keeps the requests legal, so the only symptom is quality
        rotting over weeks.

        Why it is worth deferring at all: compaction runs *after* the reply is
        already streamed and committed (see ``_request_compaction``'s call site —
        it is the last statement before ``_finish``). Its tens of seconds therefore buy
        the finished turn nothing and are charged entirely to whoever asks next, as
        queueing delay. Tail work has no business holding a lock.

        Draining inside the ``finally`` keeps it on the cancellation path too: a
        client disconnect mid-turn should not silently drop a compaction that
        the conversation still needs.
        """
        try:
            async with self._lock:
                yield
        finally:
            # Reached only after the ``async with`` released the lock, so a
            # waiting turn can start while the summary is still being generated.
            # Under cancellation this ``await`` is itself cancelled and the drain
            # is skipped — the request stays pending and the next turn performs
            # it, which is why the pending flag is cleared by the drain rather
            # than by the turn that recorded it.
            await self.drain_pending_compaction()

    # -- stopping a turn -------------------------------------------------------

    def request_stop(self) -> bool:
        """Stop the turn currently on the wire; ``True`` when one was running.

        **Why cancelling the driving task is the whole mechanism.**  The agent
        loop, the upstream AI stream and the tool batch are all awaited *inside*
        the task that called :meth:`handle_request`, so one ``Task.cancel()``
        lands in whichever of them is in flight — no separate cancellation flag
        could reach a tool that is parked in ``await``.  This is what the bug was
        about: the web app's Stop only aborted the browser's SSE stream, so the
        turn kept running (and kept calling tools) with nobody listening.

        **Idempotent by construction.**  ``_turn_task`` is cleared *here*, before
        the cancellation is delivered, so a second Stop while the first is still
        unwinding answers "no active turn" instead of delivering a second
        cancellation into the persistence step that has to finish.

        The turn itself turns the cancellation into an ordinary return (see the
        ``BaseException`` branch in :meth:`run`): it keeps what had already been
        committed, appends the partial reply, marks the turn ``turn_stopped`` and
        reports ``AgentStopCause.USER_STOPPED``.  Everything else (client
        disconnect, shutdown) still abandons the turn exactly as before.
        """
        task = self._turn_task
        if task is None or task.done():
            return False
        self._turn_task = None
        self._turn_stop_requested = True
        task.cancel()
        logger.info(f"Stop requested; cancelling the in-flight turn for session {self._conversation.session_id!r}")
        return True

    def _begin_stoppable_turn(self) -> None:
        """Mark the current task as the turn a stop request may cancel.

        Called only once the session lock is held: a request that is still
        queueing behind another turn is **not** the turn to stop, and letting it
        claim the slot would make Stop cancel the wrong thing while the real turn
        kept running.
        """
        self._turn_task = asyncio.current_task()
        self._turn_stop_requested = False

    def _end_stoppable_turn(self) -> None:
        """Release the stop slot.  Idempotent — ``request_stop`` clears it first."""
        self._turn_task = None

    async def connect_mcp(self, servers: list[McpServer], task_group: Any) -> McpConnections:
        """Connect *servers* in *task_group* and add their tools; returns once every server answered or failed."""
        connections = McpConnections(servers)
        await task_group.start(connections.run, self._tool_registry)
        return connections

    def start_all(self, task_group: Any) -> None:
        """Start schedule runners — called by ``Session.run()``.

        Starts runners only for schedules **activated in this Session**;
        non-activated entries stay readable in the registry (see
        *active_schedules* on ``SessionAgent.create``).

        The same group hosts the after-turn drain, so a chat request can
        close its SSE without waiting on that hook.
        """
        self._bg_tasks = task_group
        self._schedule_registry.start_all(task_group, self)

    def set_pending_schedule_chunks(self, chunks: list[AgentChunk]) -> None:
        self._conversation.stash(chunks)

    async def reload_tools(self) -> dict[str, str]:
        return await self._tool_registry.refresh()

    async def reload_schedules(self) -> dict[str, str]:
        return await self._schedule_registry.refresh()

    async def reload_triggers(self) -> dict[str, str]:
        return await self._trigger_registry.refresh()

    # -- channel request lifecycle --------------------------------------------

    async def agent_pack_missing(self) -> bool:
        """Whether this session recorded a pack directory that is no longer there.

        An empty pack path is the single-root compatibility case, not a missing pack.
        """
        recorded = str(self._agent_path).strip() if self._agent_path is not None else ""
        if not recorded:
            return False
        return not await anyio.Path(recorded).exists()

    async def handle_request(self, request: web.Request) -> web.StreamResponse:
        """aiohttp handler registered by ``serve_session``."""
        try:
            user_message, extra_params = await self._channel_adapter.parse_request(request)
        except ChannelAdapter.ParseError as e:
            return web.json_response(
                {"error": {"message": str(e), "type": "invalid_request_error", "param": None, "code": 400}},
                status=400,
            )

        if await self.agent_pack_missing():
            recorded = str(self._agent_path)
            logger.warning(f"Session request refused: capability pack missing at {recorded!r}")
            return web.json_response(
                {
                    "error": {
                        "message": (
                            "The capability pack recorded for this session is gone "
                            f"({recorded}). It was not replaced with the default pack. "
                            "Put the pack back at that path, or start a new session and choose a pack. "
                            "This turn was not sent to the model."
                        ),
                        "type": "agent_missing",
                        "param": None,
                        "code": 409,
                    }
                },
                status=409,
            )

        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

        async with self.turn_lock():
            try:
                await response.prepare(request)
            except Exception:
                logger.warning("Failed to prepare SSE response, client likely disconnected")
                return response

            logger.info("Acquired session lock, processing request")
            run = self.run_streamed(user_message, extra_params)
            # From here until the stream is drained this task *is* the turn,
            # which is what ``request_stop`` cancels (the stop route reaches it
            # through ``session.live_agent``).
            self._begin_stoppable_turn()
            try:
                await self._channel_adapter.write(response, run)
            finally:
                self._end_stoppable_turn()

        # SSE shape is unchanged (see ChannelAdapter.write); the result is
        # diagnostics only — it tells the log whether the turn actually finished.
        result = run.result
        if result is None:
            logger.info("Session request completed without a terminal result (failed or abandoned)")
        elif result.is_complete:
            logger.info(f"Session request completed ({result.stop_cause}, model_turns={result.model_turns})")
        else:
            logger.warning(
                f"Session request incomplete: stop_cause={result.stop_cause}, "
                f"model_finish_reason={result.model_finish_reason!r}, model_turns={result.model_turns}"
            )
        return response

    async def handle_event(self, request: web.Request) -> web.Response:
        """aiohttp handler for ``POST /events`` (Channel → Session envelopes)."""
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"error": f"invalid JSON: {e}"}, status=400)
        try:
            envelope = parse_event_envelope(body)
        except EventProtocolError as e:
            logger.warning(f"POST /events rejected: {e}")
            return web.json_response({"error": str(e)}, status=400)

        async with self.turn_lock():
            with runtime_scope(
                session_id=self._conversation.session_id,
                workspace=str(self._workspace_path) if self._workspace_path is not None else "",
                agent=str(self._agent_path) if self._agent_path is not None else "",
            ):
                matched = self._trigger_registry.match(envelope)
                fired = await self._trigger_registry.dispatch(envelope, self)

        logger.info(f"POST /events ok event={envelope.event!r} matched={len(matched)} fired={fired!r}")
        return web.json_response(
            {
                "ok": True,
                "event": envelope.event,
                "matched": len(matched),
                "fired": fired,
            }
        )

    # -- conversation context reset (channel ``/clear``) ----------------------

    async def clear_context(self) -> ClearResult:
        """Drop this session's conversation context — the Session half of ``/clear``.

        Clears the conversation and nothing else: **long-term memory, skills and
        the authorization ledger are not touched**.  Those live as files in the
        workspace / AppData and no path from here reaches them; the model still
        sees them next turn because ``SystemPrompt.ensure`` rebuilds the prompt
        once history is empty.  That rebuild *is* the definition of "a clean
        context" here — carrying the old system message over would keep every
        turn-context decision frozen at the moment of the clear.

        Refuses instead of waiting when a turn is already running.  A queued
        clear lands at an unpredictable time (a single tool call can run for
        minutes), so its receipt would arrive after the user gave up, and the turn
        it waited for would spend its whole answer on a context that is about to
        be thrown away.  Refusing is honest and lets the user retry.

        Never blocks, not even on the lock: ``acquire_nowait`` turns "is a turn
        running" into a decision rather than a wait.  Its contract is **raise**
        ``WouldBlock`` when the lock is taken (it returns ``None`` on success,
        not a bool), which is why this reads as a try/except rather than an
        ``if``.

        Pending *schedule* deliveries (``Conversation.peek_pending``) are left
        alone on purpose: they are not context yet, and dropping them would
        silently lose a scheduled message that was never shown to anyone.
        Likewise ``_tokens_at_last_compaction`` — that is a cooldown watermark,
        not context.
        """
        try:
            self._lock.acquire_nowait()
        except WouldBlock:
            logger.info("POST /clear refused: a turn is running in this session")
            return ClearResult(ClearStatus.BUSY_TURN)
        try:
            if self._compaction_in_flight:
                # The summary is being generated with the lock released.  Appending
                # it after the clear would add a ``compacted`` row covering messages
                # that no longer exist, so the clear is refused until it finishes
                # (seconds, unlike a turn).
                logger.info("POST /clear refused: compaction in flight")
                return ClearResult(ClearStatus.BUSY_COMPACTION)
            # A signal recorded for the old context would summarize an empty
            # conversation (pinpointed by ``drain_pending_compaction``).
            self._pending_compaction = None
            cleared = len(self._conversation.messages)
            self._conversation.truncate_to(0)
            persisted = await self._conversation.commit()
        finally:
            self._lock.release()
        if not persisted:
            # Memory is cleared, so the next turn already runs on a clean
            # context; the file just has not caught up.  Say so loudly — the
            # rewrite is retried by the next commit anyway.
            logger.error(
                f"Context cleared in memory but the history rewrite failed "
                f"({cleared} messages dropped, history={self._conversation.history_path})"
            )
        logger.info(
            f"Context cleared ({cleared} messages dropped, persisted={persisted}, "
            f"history={self._conversation.history_path})"
        )
        return ClearResult(ClearStatus.CLEARED, cleared=cleared, persisted=persisted)

    async def handle_clear(self, request: web.Request) -> web.Response:
        """aiohttp handler registered by ``serve_session`` for ``POST /clear``.

        Deliberately **not** a chat turn: no model call, no history row, no SSE.
        The Channel owns command parsing (it is the layer that sees the user's
        text) while the Session owns the conversation, so the reset itself has to
        happen here — and the answer is a plain JSON receipt, not a stream.

        200 = cleared; 409 = refused because the session is busy (the body says
        which kind of busy, so the Channel can tell the user what to do).
        """
        result = await self.clear_context()
        ok = result.status is ClearStatus.CLEARED
        return web.json_response(
            {
                "ok": ok,
                # ``str()`` on purpose: the wire says ``"cleared"`` and the
                # Channel must not have to know this enum.
                "status": str(result.status),
                "cleared": result.cleared,
                "persisted": result.persisted,
            },
            status=200 if ok else 409,
        )

    # -- new session preflight (channel ``/new``) -------------------------------

    async def prepare_new_session(self) -> NewSessionResult:
        """Check that this session may be archived and a new one started — half of ``/new``.

        **This spawns nothing.**  The new Session belongs to the Gateway's
        ``SessionManager`` (another process behind the channel), so only
        the channel manager's new-session path can create it.  What this side owns is the
        fact the Gateway cannot see from outside: whether a turn is running.  The channel
        asks here first and only tells the Gateway to rotate the route after ``READY``.

        **Nothing is cleared, moved or archived here.**  The old session keeps its
        in-memory and on-disk history and stays readable; "archived" only means the
        route stops pointing at it.  That is why this returns the message count — it is
        the receipt's evidence that the old conversation is still there, not a count of
        anything that was dropped.

        Refuses instead of waiting when a turn is running or a compaction is in flight,
        for the same reasons as ``clear_context``: a queued receipt would land after the
        user gave up, and a turn that starts during the rotation would spend its answer
        on a session that is about to stop being the active one.  ``acquire_nowait``'s
        contract is **raise** ``WouldBlock`` when the lock is taken (it returns ``None``
        on success), hence the try/except rather than an ``if``.
        """
        try:
            self._lock.acquire_nowait()
        except WouldBlock:
            logger.info("POST /new refused: a turn is running in this session")
            return NewSessionResult(NewSessionStatus.BUSY_TURN, self.session_id, len(self._conversation.messages))
        try:
            if self._compaction_in_flight:
                logger.info("POST /new refused: compaction in flight")
                return NewSessionResult(
                    NewSessionStatus.BUSY_COMPACTION, self.session_id, len(self._conversation.messages)
                )
            messages = len(self._conversation.messages)
        finally:
            self._lock.release()
        logger.info(f"POST /new ready (session={self.session_id!r}, messages={messages})")
        return NewSessionResult(NewSessionStatus.READY, self.session_id, messages)

    async def handle_new(self, request: web.Request) -> web.Response:
        """aiohttp handler registered by ``serve_session`` for ``POST /new``.

        Non-chat like ``/clear``: no model call, no history row, no SSE — a plain JSON
        receipt.  200 = ready to rotate; 409 = refused because the session is busy (the
        body says which kind, so the Channel can tell the user what to do).
        """
        result = await self.prepare_new_session()
        ok = result.status is NewSessionStatus.READY
        return web.json_response(
            {
                "ok": ok,
                # ``str()`` on purpose: the wire says ``"ready"`` and the Channel must
                # not have to know this enum.
                "status": str(result.status),
                "session_id": result.session_id,
                "messages": result.messages,
            },
            status=200 if ok else 409,
        )

    # -- agent loop -----------------------------------------------------------

    def run_streamed(
        self,
        user_message: dict[str, Any],
        extra_params: dict[str, Any] | None = None,
        *,
        response_kind: str | None = None,
    ) -> AgentRun:
        """Run one turn and return an ``AgentRun``: the chunk stream plus ``run.result``.

        Built on ``run()``, so a subclass that overrides ``run()`` still takes effect
        here; an override that ignores ``_result_sink`` leaves ``result`` at ``None``.
        """
        return AgentRun(
            lambda sink: self.run(user_message, extra_params, response_kind=response_kind, _result_sink=sink)
        )

    async def run(
        self,
        user_message: dict[str, Any],
        extra_params: dict[str, Any] | None = None,
        *,
        response_kind: str | None = None,
        _result_sink: AgentRun | None = None,
    ) -> AsyncGenerator[AgentChunk]:
        """Run one turn of the agent loop and yield ``AgentChunk``.

        Needs no server: ``handle_request`` only adds the turn lock and SSE around it.
        The turn prepares hooks, prompt and the user row (``_open_turn``), then runs
        rounds of ``_assemble_request`` -> ``_stream_reply`` -> ``_dispatch_tools``
        until a commit step ends it (``_commit_answer``, ``_commit_incomplete``,
        ``_commit_turn_limit``). On failure the conversation snapshot is restored,
        so the caller can retry the same user message.

        ``response_kind`` stamps this turn's assistant and tool rows and defaults to the
        user message's ``kind``. ``_result_sink`` is filled in by ``run_streamed()``.
        """
        request_params = dict(extra_params or {})
        # Reset before the first await, so a request_stop() that lands after the turn
        # started cannot be erased by it.
        self._turn_stop_requested = False
        hook_message = {key: value for key, value in user_message.items() if key != _HISTORY_PROVENANCE_KEY}
        hook_message.update({key: value for key, value in request_params.items() if key not in _NOT_FOR_HOOKS})
        # Request extras reach the AI, but cannot impersonate another Session to the hooks.
        hook_message["session_id"] = self._conversation.session_id
        after_turn_message = dict(hook_message)

        user_kind = message_kind(user_message)
        turn_kind = response_kind if response_kind is not None else user_kind
        # ChannelAdapter copies unknown request fields onto the user row, so these
        # server-written evidence keys would otherwise let a client forge a reminder
        # window open or closed.
        stored_user_message = with_kind(
            {
                key: value
                for key, value in user_message.items()
                if key not in {_HISTORY_PROVENANCE_KEY, TURN_EFFECTS_KEY, RETRY_DRAFT_KEY, RECEIPT_DELIVERED_KEY}
            },
            user_kind,
        )
        on_result = _result_sink._set_result if _result_sink is not None else None

        # Surface and sender are read only from the message's leading trusted block
        # (see runtime_context), so text the user or model types cannot impersonate them.
        with runtime_scope(
            session_id=self._conversation.session_id,
            workspace=str(self._workspace_path) if self._workspace_path is not None else "",
            agent=str(self._agent_path) if self._agent_path is not None else "",
            surface=surface_of_message(stored_user_message.get("content")),
            sender=sender_of_message(stored_user_message.get("content")),
        ):
            async with self._conversation:
                await self._tool_registry.refresh()
                await self._schedule_registry.refresh()

                if not turn_kind.startswith("schedule."):
                    hook_message |= await self._system_prompt.run_before_turn(hook_message)
                await self._system_prompt.ensure(self._conversation, hook_message)

                # Cleared only after the yield, so a disconnect mid-yield keeps them.
                pending = self._conversation.peek_pending()
                if pending:
                    logger.info(f"Yielding {len(pending)} pending schedule chunk(s)")
                    for chunk in pending:
                        yield chunk
                    self._conversation.clear_pending()

                # From hook_message, not the stored row: it carries the before-turn
                # additions and the trusted session identity.
                turn_context = await self._system_prompt.turn_context(hook_message)
                if turn_context:
                    stored_user_message = stored_user_message | {TURN_CONTEXT_KEY: turn_context}

                state = await self._open_turn(stored_user_message, turn_kind, request_params, after_turn_message)
                state.on_result = on_result
                async with aclosing(self._run_turn(state)) as chunks:
                    async for chunk in chunks:
                        yield chunk

    async def _open_turn(
        self,
        user_row: dict[str, Any],
        kind: str,
        request_params: dict[str, Any],
        after_turn_message: dict[str, Any],
    ) -> TurnState:
        """Commit the user row (the crash-retry baseline) and set up the turn's state."""
        turn_start = len(self._conversation.messages)
        # Computed before this turn's row lands, so it only sees earlier turns. Only an
        # interactive chat turn carries (and later closes) it. The cloud path skips it
        # unless the forwarder is known to deliver it: closing a window for a reminder
        # the model never saw would lose it.
        reminder: Reminder | None = None
        if kind == KIND_CHAT and (
            not self._ai_client.is_cloud_forwarder or self._request_assembler.cloud_reminder_enabled
        ):
            reminder = pending_reminder(self._conversation.messages)
            if reminder is not None:
                logger.info(
                    f"Uncertain-effect reminder opened for this turn: {len(reminder.listed)} listed, "
                    f"{reminder.remaining} not listed"
                )
        self._conversation.add(user_row)
        await self._conversation.commit()
        started = time.monotonic()

        # Rows from here on are this turn's output and exempt from elision. Cleared in
        # _run_turn's finally.
        self._request_assembler.begin_turn(len(self._conversation.messages))
        history_path = self._conversation.history_path
        after_turn_message[_HISTORY_PROVENANCE_KEY] = {
            "path": str(history_path or ""),
            "appdata_root": (
                str(history_path.parent.parent)
                if history_path is not None and history_path.parent.name == "histories"
                else ""
            ),
            "user_line": len(self._conversation.messages),
        }
        logger.debug(f"History now has {len(self._conversation.messages)} messages")
        self._turn_seq += 1
        return TurnState(
            kind=kind,
            start=turn_start,
            reminder=reminder,
            request_params=request_params,
            after_turn_message=after_turn_message,
            metrics=TurnMetrics(turn_index=self._turn_seq),
            started=started,
        )

    async def _run_turn(self, state: TurnState) -> AsyncGenerator[AgentChunk]:
        """The round loop, plus the exit handling every turn passes through exactly once."""
        # A failed turn never rolls side effects back; the receipt only reports them.
        ledger_token = begin_turn()
        try:
            for round_index in range(self._max_tool_rounds):
                round_no = round_index + 1
                logger.debug(f"Agent loop round {round_no}/{self._max_tool_rounds}")
                state.model_turns = round_no
                request = await self._assemble_request(state, round_no)
                state.round = RoundState()

                # Tools run while the reply stream is still open, as they always have.
                async with aclosing(self._ai_client.stream(request.body)) as stream:
                    async with aclosing(self._stream_reply(state, stream, request.chars, round_no)) as chunks:
                        async for chunk in chunks:
                            yield chunk
                    if state.round.finish_reason == FINISH_REASON_TOOL_CALLS:
                        async with aclosing(self._dispatch_tools(state)) as chunks:
                            async for chunk in chunks:
                                yield chunk
                        continue

                if state.round.finish_reason == FINISH_REASON_STOP:
                    async with aclosing(self._commit_answer(state)) as chunks:
                        async for chunk in chunks:
                            yield chunk
                    return
                if state.round.finish_reason != FINISH_REASON_COMPACTION_NEEDED:
                    await self._commit_incomplete(state)
                    return

            async with aclosing(self._commit_turn_limit(state)) as chunks:
                async for chunk in chunks:
                    yield chunk

        except AgentError as exc:
            # The receipt rides on the error text every channel already shows. The same
            # evidence goes on the user row so a refresh still shows it.
            attach_to_agent_error(exc)
            with anyio.CancelScope(shield=True):
                await self._persist_turn_effects(state.start)
            state.metrics.exc = exc
            raise
        except BaseException as exc:
            state.metrics.exc = exc
            if self._turn_stop_requested:
                # A user stop keeps the question, finished rounds and partial reply, so
                # "continue" continues instead of restarting.
                partial = assistant_message(state.round.content, state.round.reasoning)
                await self._close_stopped_turn(
                    state.start,
                    state.kind,
                    state.with_thinking_ms(partial) if len(partial) > 1 else None,
                )
                state.finish(AgentRunStatus.INCOMPLETE, AgentStopCause.USER_STOPPED, None)
                return
            # Cancel, disconnect or aclose drops the whole turn. AgentError above keeps
            # the user row as the retry baseline.
            attach_to_exception(exc)
            await self._abandon_incomplete_turn(state.start)
            raise
        finally:
            end_turn(ledger_token)
            # A watermark outliving its turn would cap every later turn's elision range.
            self._request_assembler.end_turn()
            # Shielded: on cancellation an unshielded await is cancelled before the row is
            # written, and cancelled turns would silently go missing from the record.
            m = state.metrics
            with anyio.CancelScope(shield=True):
                await metrics.record(
                    "turn",
                    session_id=self._conversation.session_id,
                    turn_index=m.turn_index,
                    kind=state.kind,
                    req_bytes=m.req_bytes,
                    tools_exposed=m.tools_exposed,
                    tools_activated=m.tools_activated,
                    tools_total=m.tools_total,
                    ttft_s=m.ttft_s,
                    duration_s=time.monotonic() - m.t0,
                    model_rounds=state.model_turns,
                    tool_calls=m.tool_calls,
                    budget_overruns=m.budget_overruns,
                    max_over_budget_chars=m.max_over_budget_chars,
                    tools_fingerprint=m.tools_fingerprint,
                    prompt_chars=m.prompt_chars,
                    tool_schema_chars=m.tool_schema_chars,
                    fixed_cost_chars=m.fixed_cost_chars,
                    chars_per_token=self._request_assembler.chars_per_token,
                    chars_per_token_calibrated=self._request_assembler.calibrated,
                    compaction_triggered=self._pending_compaction is not None,
                    outcome=_metric_outcome(m.exc, had_error_chunk=m.had_error_chunk),
                    stop_cause=str(m.stop_cause) if m.stop_cause is not None else None,
                    **_usage_fields(m.usage),
                )

    async def _assemble_request(self, state: TurnState, round_no: int) -> AssembledRequest:
        """Build one round's request: the tool array, the budgeted body, cost logs."""
        m = state.metrics
        all_tools = self._tool_registry.tools
        # Narrowed per content layer, then frozen after the first non-empty assembly so a
        # tool that appears mid-Session cannot rewrite the array behind every cached turn.
        # Dispatch resolves through the registry, so a tool left out stays callable.
        exposed = select_exposed(
            all_tools,
            tier=self._exposure_tier,
            layer_of=self._tool_registry.layer_of_tool,
            manifests=self._tool_registry.exposure_manifests,
        )
        base_defs = self._tool_defs_cache.freeze(build_tool_defs(exposed))
        self._base_tool_names = frozenset(d["function"]["name"] for d in base_defs)
        tool_defs = merge_activated(base_defs, self._activated_tools)
        logger.info(
            f"tools_exposed={len(base_defs)} of {len(all_tools)} "
            f"tier={self._exposure_tier.value} "
            f"tools_activated={len(tool_defs) - len(base_defs)} array={len(tool_defs)}"
        )
        # tools_exposed stays the base count, so readers can check
        # array == tools_exposed + tools_activated.
        m.tools_exposed = len(base_defs)
        m.tools_activated = len(tool_defs) - len(base_defs)
        m.tools_total = len(all_tools)
        m.tools_fingerprint = _tools_fingerprint(tool_defs)
        m.tool_schema_chars = log_tool_schema_size(tool_defs, context=f"session={self._conversation.session_id}")

        extra = {k: v for k, v in state.request_params.items() if k != APPROVALS_PARAM}
        extra["routing"] = {"session_id": self._conversation.session_id}
        assembled = self._request_assembler.build(
            self._conversation.messages,
            tool_defs,
            extra,
            cloud_input_protocol=self._ai_client.is_cloud_forwarder,
            reminder=state.reminder,
        )
        ai_messages = assembled.body["messages"]
        m.prompt_chars = system_prompt_chars(ai_messages)
        m.fixed_cost_chars, _ = log_request_fixed_cost(
            prompt_chars=m.prompt_chars,
            tool_schema_chars=m.tool_schema_chars,
            chars_per_token=self._request_assembler.chars_per_token,
            calibrated=self._request_assembler.calibrated,
            context=f"session={self._conversation.session_id}, round={round_no}",
        )
        if assembled.was_over_budget:
            m.budget_overruns += 1
            m.max_over_budget_chars = max(m.max_over_budget_chars, assembled.initial_over_budget_chars)
            await _record_budget_overrun(
                assembled,
                session_id=self._conversation.session_id,
                turn_index=m.turn_index,
                round_index=round_no,
                max_context_tokens=self._request_assembler.max_context_tokens,
                chars_per_token=self._request_assembler.chars_per_token,
                calibrated=self._request_assembler.calibrated,
                tools_exposed=m.tools_exposed or 0,
                tools_total=m.tools_total or 0,
                tool_schema_chars=m.tool_schema_chars,
                prompt_chars=m.prompt_chars,
            )
        logger.info("Sending request to AI via AiClient")
        logger.debug(f"Request messages count: {len(ai_messages)}, tools: {len(tool_defs)}")
        return assembled

    async def _stream_reply(
        self,
        state: TurnState,
        stream: AsyncIterator[AiDelta],
        sent_chars: int,
        round_no: int,
    ) -> AsyncGenerator[AgentChunk]:
        """Consume one model reply into ``state.round``, yielding text and reasoning.

        Returns as soon as ``tool_calls`` arrives, without reading further deltas, so
        everything a delta carries (TTFT, usage, calibration, compaction) is read as
        it passes. Raises ``AgentError`` on an error finish.
        """
        rnd = state.round
        m = state.metrics
        send_gate = OutboundSendGate(self._workspace_path)
        send_flushed = False
        async for delta in stream:
            logger.debug(
                f"AI delta: content={delta.content!r}, reasoning={delta.reasoning!r}, "
                f"finish_reason={delta.finish_reason!r}, "
                f"tools={len(delta.tool_calls) if delta.tool_calls else 0}"
            )
            if delta.content:
                visible = await send_gate.feed(delta.content)
                if visible:
                    yield AgentChunk(content=visible)
                    rnd.content += visible
            if delta.reasoning:
                yield AgentChunk(reasoning=delta.reasoning, kind=delta.kind or REASONING_KIND_THINKING)
                rnd.reasoning += delta.reasoning

            if delta.ttft_s is not None and m.ttft_s is None:
                m.ttft_s = delta.ttft_s
                m.req_bytes = delta.req_bytes
            if delta.usage is not None:
                m.usage = delta.usage
                if not rnd.cache_logged:
                    log_cache_observation(
                        cached_tokens=delta.usage.cached_tokens,
                        prompt_tokens=delta.usage.prompt_tokens,
                        tools_exposed=m.tools_exposed or 0,
                        tools_total=m.tools_total or 0,
                        tool_schema_chars=m.tool_schema_chars,
                        tools_fingerprint=m.tools_fingerprint,
                        context=f"session={self._conversation.session_id}, round={round_no}",
                    )
                    rnd.cache_logged = True
            if delta.finish_reason == FINISH_REASON_ERROR:
                m.had_error_chunk = True
            if delta.usage_prompt_tokens:
                self._request_assembler.calibrate(sent_chars, delta.usage_prompt_tokens)
            if delta.compaction_needed:
                rnd.compaction_needed = True
                rnd.compaction_prompt_tokens = delta.prompt_tokens
                rnd.compaction_threshold = delta.compaction_threshold
                # Adopting the AI layer's ceiling keeps both layers on one number.
                self._request_assembler.adopt_threshold(delta.compaction_threshold)

            if delta.finish_reason and not rnd.finish_reason:
                rnd.finish_reason = delta.finish_reason
            if delta.tool_calls:
                rnd.add_tool_call_deltas(delta.tool_calls)

            if rnd.finish_reason and rnd.finish_reason != FINISH_REASON_COMPACTION_NEEDED and not send_flushed:
                send_flushed = True
                tail = await send_gate.flush()
                if tail:
                    yield AgentChunk(content=tail)
                    rnd.content += tail
            if rnd.finish_reason == FINISH_REASON_ERROR:
                logger.warning("AI returned error, stopping without saving to history")
                raise AgentError(rnd.content or rnd.reasoning or "Unknown AI error")
            if rnd.finish_reason == FINISH_REASON_TOOL_CALLS:
                return

    async def _dispatch_tools(self, state: TurnState) -> AsyncGenerator[AgentChunk]:
        """Run the tool calls the model asked for, then commit the round.

        Every call is decided by ``_admit_tool_call`` and then the Session's
        ``ToolPermissions`` before any tool starts, so an ``ask`` waits with nothing
        running; the admitted ones run concurrently through ``_execute_tool``. Results are yielded
        and written as ``tool`` rows in call order.
        """
        logger.info("AI requested tool calls, processing...")
        rnd = state.round
        ordered = rnd.tool_calls()
        state.metrics.tool_calls += len(ordered)
        if rnd.content or ordered:
            self._conversation.add(state.row(assistant_message(rnd.content, rnd.reasoning, ordered)))

        calls: list[ToolCall] = []
        for tc in ordered:
            call = parse_tool_call(tc)
            calls.append(call)
            logger.info(f"Executing tool: {call.name!r}({call.args!r})")
            args_json = json.dumps(call.args, ensure_ascii=False)
            yield AgentChunk(
                reasoning=f"[Tool Call: {call.name}({args_json})]",
                kind=REASONING_KIND_TOOL_CALL,
                tool_name=call.name,
                tool_args=args_json,
            )

        results = [""] * len(calls)
        executed: list[tuple[int, str, dict[str, Any]]] = []
        for i, call in enumerate(calls):
            if (refusal := self._admit_tool_call(state, call)) is not None:
                results[i] = refusal
            else:
                decision = await self._permissions.decide(call.name, call.args)
                if decision == "ask" and self._permissions.approver is None and not _can_answer_approvals(state):
                    # Waiting would only stall the turn until it ends: nobody can answer.
                    results[i] = no_approver(call.name)
                    logger.info(f"Tool permission refused {call.name!r} (no approver for a {state.kind} turn)")
                    continue
                if decision == "ask":
                    approved = None
                    async with aclosing(self._ask_approval(call)) as asked:
                        async for item in asked:
                            if isinstance(item, AgentChunk):
                                yield item
                            else:
                                approved = item
                    decision = "allow" if approved else "declined"
                if decision == "allow":
                    executed.append((i, call.name, call.args))
                else:
                    results[i] = declined(call.name) if decision == "declined" else denied(call.name)
                    logger.info(f"Tool permission refused {call.name!r} ({decision})")
        in_flight: dict[int, asyncio.Task[None]] = {}
        await self._await_tool_batch(self._run_tool_batch(executed, results, in_flight), executed, in_flight)

        for call, result in zip(calls, results, strict=True):
            state.convergence.record(call.name, call.args, result)
            # On the raw result and before the next round's assembly, so an activation
            # lands in the very next round.
            self._activate_described_tool(call.name, call.args, result)
        for call, result in zip(calls, results, strict=True):
            yield AgentChunk(
                reasoning=f"[Tool Result: {result[:1000]}]",
                kind=REASONING_KIND_TOOL_RESULT,
                tool_name=call.name,
            )
            stored = truncate_tool_result(result)
            if len(stored) != len(result):
                logger.warning(f"Tool result truncated ({call.name!r}): {len(result)} -> {len(stored)} chars")
            self._conversation.add(
                with_kind(
                    {"role": "tool", "tool_call_id": call.call_id, "name": call.name, "content": stored},
                    state.kind,
                )
            )
        await self._conversation.commit()

    async def _ask_approval(self, call: ToolCall) -> AsyncGenerator[AgentChunk | bool]:
        """Ask the channel to approve one call: yield the request chunk, then the answer.

        In-process callers answer through ``ToolPermissions.approver``. Over a socket the
        channel answers with ``POST /approvals/{id}``; an unanswered request is declined
        when the turn ends, so nothing runs without an explicit yes.
        """
        if self._permissions.approver is not None:
            yield await self._permissions.approver(call.name, call.args)
            return
        request_id = uuid.uuid4().hex
        answer = anyio.Event()
        self._approvals[request_id] = (answer, [False])
        try:
            yield AgentChunk(
                reasoning=f"[Approval needed: {call.name}]",
                kind=REASONING_KIND_APPROVAL,
                tool_name=call.name,
                tool_args=json.dumps({"id": request_id, "tool": call.name, "args": call.args}, ensure_ascii=False),
            )
            await answer.wait()
            yield self._approvals[request_id][1][0]
        finally:
            self._approvals.pop(request_id, None)

    def answer_approval(self, request_id: str, approved: bool) -> bool:
        """Resolve a pending approval; ``False`` when no such request is waiting."""
        pending = self._approvals.get(request_id)
        if pending is None or pending[0].is_set():
            return False
        pending[1][0] = approved
        pending[0].set()
        return True

    async def handle_approval(self, request: web.Request) -> web.Response:
        """``POST /approvals/{id}`` with ``{"approve": true|false}``."""
        try:
            body = await request.json()
        except Exception:
            body = None
        approve = body.get("approve") if isinstance(body, dict) else None
        if not isinstance(approve, bool):
            return web.json_response({"ok": False, "error": 'body must be {"approve": true|false}'}, status=400)
        if not self.answer_approval(request.match_info["request_id"], approve):
            return web.json_response({"ok": False, "error": "no pending approval with this id"}, status=404)
        return web.json_response({"ok": True})

    def _admit_tool_call(self, state: TurnState, call: ToolCall) -> str | None:
        """Decide one call before it runs: ``None`` admits it, a string replaces its result.

        The single per-call gate. Refusals are stated to the model rather than
        silent, and every outcome (admitted or not) is later recorded on the
        convergence tracker, so invented names and bad arguments trip its limit.
        """
        if (refusal := state.convergence.refusal_for(call.name, call.args)) is not None:
            return refusal
        if not call.name:
            return "Error: empty tool call name"
        if call.argument_error is not None:
            return call.argument_error
        # Read-only and dry-run sessions are enforced here, at execution, because a
        # prompt can only lower the chance that the model sends something.
        if (blocked := screen_tool_call(self._conversation.session_id, call.name, call.args)) is not None:
            logger.warning(f"Tool guard blocked {call.name!r} in {self._conversation.session_id!r}")
            return blocked
        return None

    async def _run_tool_batch(
        self,
        executed: list[tuple[int, str, dict[str, Any]]],
        results: list[str],
        in_flight: dict[int, asyncio.Task[None]],
    ) -> None:
        """Run admitted calls concurrently, tracking each task for the livelock probe."""

        async def run_one(i: int, name: str, args: dict[str, Any]) -> None:
            if (task := asyncio.current_task()) is not None:
                in_flight[i] = task
            try:
                results[i] = await self._execute_tool(name, args)
            finally:
                # A livelocked task never gets here, which keeps it visible to the probe.
                in_flight.pop(i, None)

        async with anyio.create_task_group() as tg:
            for i, name, args in executed:
                tg.start_soon(run_one, i, name, args)

    async def _execute_tool(self, name: str, args: dict[str, Any]) -> str:
        """Call one admitted tool and record its effect; a raising tool becomes error text."""
        func = self._tool_registry.get(name)
        if func is None:
            logger.error(f"Tool not found: {name!r}")
            return f"Error: Tool '{name}' not found"
        # elapsed_ms goes on the result line: tools run concurrently, so pairing
        # timestamps across log lines would fold in other tools' time.
        started = anyio.current_time()
        try:
            with tool_ai_socket_scope(self._ai_client.ai_socket):
                result = str(await func(**args))
            record_tool_result(name, args, result)
            elapsed_ms = int((anyio.current_time() - started) * 1000)
            logger.info(f"Tool result ({name!r}) elapsed_ms={elapsed_ms}: {result[:1000]!r}")
            return result
        except Exception as e:
            # It may have applied part of its effect: recorded as uncertain, never as
            # "did not run", so a blind retry does not repeat it.
            record_tool_failure(name, args, e)
            elapsed_ms = int((anyio.current_time() - started) * 1000)
            logger.error(f"Tool execution error ({name!r}) elapsed_ms={elapsed_ms}: {e!r}")
            return f"Error executing tool '{name}': {e}"

    async def _commit_answer(self, state: TurnState) -> AsyncGenerator[AgentChunk]:
        """Commit a ``stop`` reply, then queue the turn's tail work."""
        rnd = state.round
        logger.debug("AI finished with stop")
        logger.debug(f"Stop: content={len(rnd.content)} chars, reasoning={len(rnd.reasoning)} chars")
        # Safety net (deliberate): models often create a file and paste it inline without
        # the [SEND:] the prompt asks for. Ordinary markers on the content channel reach
        # both the Channel scanner and the Gateway projection.
        missing_sends = []
        for path in missing_send_paths(self._conversation.messages[state.start :], rnd.content):
            if await send_path_allowed(path, self._workspace_path):
                missing_sends.append(path)
            else:
                logger.warning(f"Not auto-sending [SEND:] outside workspace: {path!r}")
        if missing_sends:
            send_suffix = send_marker_suffix(missing_sends)
            rnd.content += send_suffix
            yield AgentChunk(content=send_suffix)
            logger.info(
                f"Auto-appended missing [SEND:] after file-create tools ({len(missing_sends)}): {missing_sends!r}"
            )

        assistant = assistant_message(rnd.content, rnd.reasoning)
        if rnd.content:
            self._conversation.add(state.row(assistant))
        if await self._conversation.commit():
            state.after_turn_message[_HISTORY_PROVENANCE_KEY]["assistant_line"] = len(self._conversation.messages)
            await self._schedule_after_turn(state.after_turn_message, assistant)
        else:
            logger.warning("Skipping system after-turn hook because history commit failed")
        await self._schedule_registry.refresh()
        if rnd.compaction_needed:
            # Only recorded: turn_lock compacts after the lock is released.
            self._request_compaction(rnd.compaction_prompt_tokens, rnd.compaction_threshold)
        # A finished model turn is not "every effect is known": uncertain effects stay
        # on the user row. A turn that carried the reminder closes its window here, with
        # the evidence staged into the same commit.
        uncertain = payload_has_uncertain_effect(current_effect_payload())
        if state.reminder is not None:
            # A user stop is a native Task.cancel() that a shield does not hold off; the
            # real protection is the finally in _mark_reminder_delivered. This checkpoint
            # only lets an already pending stop land before anything is annotated.
            await anyio.lowlevel.checkpoint()
            with anyio.CancelScope(shield=True):
                await self._mark_reminder_delivered(
                    state.start,
                    state.reminder.listed_ids,
                    evidence=await self._turn_evidence_fields(state.start) if uncertain else None,
                )
        elif uncertain:
            with anyio.CancelScope(shield=True):
                await self._persist_turn_effects(state.start)
        state.finish(
            AgentRunStatus.COMPLETED,
            AgentStopCause.MODEL_COMPLETED,
            rnd.finish_reason,
            uncertain_effects=uncertain,
        )

    async def _commit_incomplete(self, state: TurnState) -> None:
        """Commit a reply that ended on ``length``, an unknown reason, or none at all."""
        rnd = state.round
        logger.warning(
            f"Unexpected finish_reason={rnd.finish_reason!r}, saving {len(rnd.content)} chars of content and stopping"
        )
        if rnd.content:
            self._conversation.add(state.row(assistant_message(rnd.content, rnd.reasoning)))
        await self._conversation.commit()
        with anyio.CancelScope(shield=True):
            await self._persist_turn_effects(state.start)
        state.finish(
            AgentRunStatus.INCOMPLETE,
            AgentStopCause.MODEL_STOPPED if rnd.finish_reason is not None else AgentStopCause.INVALID_MODEL_STREAM,
            rnd.finish_reason,
        )

    async def _commit_turn_limit(self, state: TurnState) -> AsyncGenerator[AgentChunk]:
        """End a turn that used every round, telling the user why it stopped."""
        logger.warning(
            f"Reached max tool rounds ({self._max_tool_rounds}), stopping; stop_cause={AgentStopCause.AGENT_TURN_LIMIT}"
        )
        notice = max_rounds_notice(self._max_tool_rounds)
        self._conversation.add(state.row({"role": "assistant", "content": notice}))
        await self._conversation.commit()
        yield AgentChunk(content=notice)
        with anyio.CancelScope(shield=True):
            await self._persist_turn_effects(state.start)
        state.finish(AgentRunStatus.INCOMPLETE, AgentStopCause.AGENT_TURN_LIMIT, state.round.finish_reason)

    def _activate_described_tool(self, func_name: str, args: Mapping[str, Any], result: str) -> None:
        """Add a tool the model just described to the array for later rounds.

        Called once per finished tool call.  Every disqualifying case returns
        without state: a call that is not a describe, an empty/unknown name, a
        reply that is not the describe hit (suggestions, argument errors,
        refusals), a tool the model can already call, or a name the static index
        knows but the registry does not resolve (a ghost — the model would get a
        schema every call fails).  None of these should turn into a warning per
        turn; only the ghost is worth one, because it is a drift between the two
        indexes rather than a model mistake.

        The ``ToolFunction`` snapshot is what gets stored, not the name: a
        later ``ToolRegistry.refresh()`` may rewrite the file's schema, and an
        activated tool must keep advertising what the model actually read.
        """
        if not self._activation_enabled:
            return
        name = described_tool_name(func_name, args, result)
        if name is None or name in self._base_tool_names or name in self._activated_tools:
            return
        tool = self._tool_registry.tools.get(name)
        if tool is None:
            logger.warning(
                f"tool_describe resolved {name!r} in the static index but no registered "
                "tool provides it; not activating (ghost)"
            )
            return
        self._activated_tools[name] = tool
        logger.info(f"tool_activated={name!r} source='tool_describe' total={len(self._activated_tools)}")

    async def _await_tool_batch(
        self,
        batch: Coroutine[Any, Any, None],
        executed: list[tuple[int, str, dict[str, Any]]],
        in_flight: dict[int, asyncio.Task[None]],
    ) -> None:
        """Run the tool batch, but do not wait forever for its task group to exit.

        **What this guards.** When a tool cancels the very execution flow it is
        running in and something swallows the ``CancelledError``, the task ends up
        "cancellation requested but still alive".  anyio's task group ``__aexit__``
        then retries delivery through ``loop.call_soon`` forever: the event loop
        burns 100% CPU, the task group never exits, and — because this all happens
        under ``turn_lock`` — every later message from that user queues silently.
        A session can sit like that indefinitely.

        **Why a wrapper and not a fix in place.** The cycle cannot be broken from
        inside.  Cancelling the batch does not help (that *is* what is being
        retried), and cancelling the child that awaits the stuck task changes
        nothing, because it is parked on a task that can never complete.
        So the only honest thing to do is stop waiting: report it, and let the turn
        end with a stated error instead of a silent hang.

        **Slow is not stuck.** Passing the threshold on its own only earns a
        WARNING — a legitimately long tool keeps its turn.  What ends the turn is
        the threshold *plus* cancel-delivery churn, which is what separates "the
        loop is spinning on this" from "this is taking a while".

        **Why this can work at all.** The spin re-schedules itself via
        ``call_soon``, so it saturates the loop without wedging it — a repeating
        timer keeps firing on schedule throughout.  Ordinary timers
        and other sessions still get their turn, which is exactly what lets this
        watchdog fire.

        The probe adds **no new cancellation path**: it only reads counters and
        logs.  The abandoned task keeps spinning after this returns — one busy loop
        is a cost this cannot undo, but it is strictly better than also holding
        ``turn_lock`` and being invisible.

        **A cancelled turn takes the batch with it.**  ``asyncio.wait`` here does
        not own the batch: when the *turn* is cancelled (user stop, client gone,
        shutdown) it is this frame that gets the ``CancelledError``, and leaving
        the batch detached would let a side-effecting tool keep running after the
        user was told the turn had stopped.  That is why the wrapper below cancels
        ``task`` on the way out; on the livelock path this is a no-op in practice
        (that task already ignores cancellation), so nothing here changes the
        documented behaviour of the watchdog itself.
        """
        task = asyncio.ensure_future(batch)
        try:
            await self._wait_tool_batch(task, executed, in_flight)
        finally:
            if not task.done():
                task.cancel()

    async def _wait_tool_batch(
        self,
        task: asyncio.Future[None],
        executed: list[tuple[int, str, dict[str, Any]]],
        in_flight: dict[int, asyncio.Task[None]],
    ) -> None:
        """The wait + livelock probe behind :meth:`_await_tool_batch`.

        Split out so the caller can cancel the batch on *any* exit — the probe's
        own two outcomes (normal finish, stated livelock error) are unchanged.
        """
        deadline = anyio.current_time() + TOOL_BATCH_LIVELOCK_SECONDS
        # Counters read *before* the wait: a turn's earlier rounds may have left a
        # non-zero ``cancelling()`` behind, and churn is the signal, not the level.
        baseline = {idx: t.cancelling() for idx, t in in_flight.items()}
        slow_reported = False

        while True:
            done, _ = await asyncio.wait({task}, timeout=_LIVELOCK_POLL_SECONDS)
            if done:
                # Normal path — including a real exception out of the batch, which
                # must propagate exactly as it did before this wrapper existed.
                await task
                return
            if anyio.current_time() < deadline:
                continue

            suspects = _livelock_suspects(in_flight, baseline)
            names = {idx: fn for idx, fn, _args in executed}
            waited = f"{TOOL_BATCH_LIVELOCK_SECONDS:g}"
            if not suspects:
                # **Over the threshold is not enough.**  A tool that legitimately
                # takes longer than this — a big fetch, a slow upstream — must not
                # have its turn taken away; the livelock is identified by the churn,
                # and without churn this is just a slow batch.  Say so once, at
                # WARNING, and keep waiting exactly as before this wrapper existed.
                if not slow_reported:
                    slow_reported = True
                    slow = sorted(names.get(idx, f"#{idx}") for idx in in_flight)
                    logger.warning(
                        f"Tool batch in session {self._conversation.session_id!r} still running after "
                        f"{waited}s; no cancel-delivery churn, so this is a slow tool rather than a "
                        f"livelock — still waiting. Tools in flight={slow}"
                    )
                continue

            stuck = sorted(names.get(idx, f"#{idx}") for idx in suspects)
            churn = max(suspects.values())
            logger.error(
                f"Tool task group livelock in session {self._conversation.session_id!r}: "
                f"did not exit within {waited}s; stuck tools={stuck}; "
                f"suspected self-cancel (a tool cancelled the flow it runs in and swallowed the "
                f"CancelledError); cancel-delivery retries={churn} in {_LIVELOCK_POLL_SECONDS}s. "
                f"The turn is being abandoned so the session lock is released; the abandoned task "
                f"keeps spinning and cannot be stopped from here, so this process needs a restart "
                f"to reclaim that CPU."
            )
            # Detach and end the turn with a stated error.  ``asyncio.wait`` above
            # never cancelled ``task``, and nothing here does either.
            raise AgentError(
                f"Tool execution stalled: the tool batch did not finish within {waited}s "
                f"(stuck tools: {', '.join(stuck)}). This turn was abandoned; "
                f"see the livelock log line for session {self._conversation.session_id!r}."
            )

    async def _abandon_incomplete_turn(self, turn_start: int) -> None:
        """Drop an early-committed turn that never reached a terminal result.

        Early ``commit()`` clears the conversation snapshot, so ``rollback()``
        alone cannot remove the user row. Truncate back to ``turn_start`` and
        commit so the next send does not still see the aborted question.
        """
        if len(self._conversation.messages) <= turn_start:
            return
        self._conversation.truncate_to(turn_start)
        await self._conversation.commit()
        logger.info(f"Abandoned incomplete turn; history truncated to {turn_start} message(s)")

    async def _schedule_after_turn(self, user_message: dict[str, Any], assistant_message: dict[str, Any]) -> None:
        """Run ``system_after_turn`` without holding the chat SSE when we can.

        With a session task group (``start_all``), the hook is a sibling task:
        the generator returns, Channel writes ``[DONE]``, and the SPA can leave
        the streaming state while memory ingest continues. Without a group
        (unit tests, and any caller that never called ``start_all``) the hook
        still runs before this returns, so existing tests keep their timing.
        """
        self._pending_after_turns.append((user_message, assistant_message))
        if self._bg_tasks is None:
            await self._run_queued_after_turns()
            return
        if self._after_turn_draining:
            return
        self._after_turn_draining = True
        self._bg_tasks.start_soon(self._run_queued_after_turns)

    async def _run_queued_after_turns(self) -> None:
        try:
            while self._pending_after_turns:
                user_message, assistant_message = self._pending_after_turns.pop(0)
                try:
                    await self._system_prompt.run_after_turn(user_message, assistant_message)
                except Exception as exc:
                    # A sibling task that raises cancels the whole session group.
                    # The hook is already best-effort; do not take the server down with it.
                    logger.warning(f"System after-turn drain failed: {exc!r}")
        finally:
            self._after_turn_draining = False
            if self._pending_after_turns and self._bg_tasks is not None:
                self._after_turn_draining = True
                self._bg_tasks.start_soon(self._run_queued_after_turns)

    async def _retry_draft(self, turn_start: int) -> dict[str, Any]:
        """Editable retry draft for a failed/stopped turn.

        Attachments are resolved through the **upload ledger**, not through the
        ``[RECV:]`` text: the marker only names a path, while the ledger knows
        which upload it was. A path with no v2 record is dropped and the draft
        says ``needs_reselect`` so the UI asks the user instead of silently
        retrying without the file.
        """
        messages = self._conversation.messages
        user = messages[turn_start] if 0 <= turn_start < len(messages) else {}
        raw = user.get("content") if isinstance(user, dict) else ""
        text = strip_transfer_markers(raw) if isinstance(raw, str) else ""
        attachments: list[dict[str, str]] = []
        needs_reselect = False
        if isinstance(raw, str):
            appdata_root = self._appdata_root.strip() or str(await resolve_appdata_root())
            for path in extract_recv_paths(raw):
                record = await upload_record_for_path(
                    appdata_root=appdata_root,
                    session_id=self._conversation.session_id,
                    path=path,
                )
                if record is None:
                    # Legacy/forged path: keep the text, ask for the file again. A
                    # path-only line has no digest, so even a file still on disk
                    # cannot be shown to be the original (deliberate: not reattached).
                    needs_reselect = True
                    continue
                attachments.append(
                    {
                        "upload_id": record.upload_id,
                        "name": record.display_name,
                        "path": record.path,
                    }
                )
        return {"text": text, "attachments": attachments, "needs_reselect": needs_reselect}

    async def _turn_evidence_fields(self, turn_start: int) -> dict[str, Any]:
        """Display-only evidence written beside a failed/stopped turn."""
        return {
            TURN_EFFECTS_KEY: current_effect_payload(),
            RETRY_DRAFT_KEY: await self._retry_draft(turn_start),
        }

    async def _persist_turn_effects(self, turn_start: int) -> None:
        """Persist effects + retry draft on the turn's user row.

        ``commit()`` is required: the enclosing ``async with self._conversation``
        rolls back on the exception we are about to re-raise, and ``annotate``
        replaces the current list's dict while the snapshot still holds the old
        one. Committing clears the snapshot, so the annotation survives.
        """
        if not 0 <= turn_start < len(self._conversation.messages):
            return
        fields = await self._turn_evidence_fields(turn_start)
        self._conversation.annotate(turn_start, **fields)
        await self._conversation.commit()

    async def _mark_reminder_delivered(
        self,
        turn_start: int,
        ids: tuple[str, ...],
        *,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        """Close the reminder window for *ids* by writing ``receipt_delivered`` on the user row.

        ``evidence`` (the turn's own ``turn_effects`` / ``retry_draft``) is staged in the
        same annotation and goes out in the same ``commit()``.

        Best effort and never raises an ``Exception`` (a failed write must not fail a turn
        whose reply the user already has).  ``commit()`` usually reports a failed save by
        returning ``False`` instead of raising, and by then the in-memory annotation is
        already in place, so the window would look closed in this process and reopen after a
        restart.  So whenever the close did not complete (``False``, an exception, **or a
        cancellation**) only this key is put back to its previous value; the staged
        ``evidence`` stays, and the next ``commit()`` rewrites the file whole.  Worst case
        the model is reminded one extra time, never one time too few.

        Cancellation is the case that needs the ``finally``: a user Stop is a native
        ``Task.cancel()`` that an anyio shield does not hold off, so it can land inside
        ``commit()`` after the row was annotated.  The stop handler then re-annotates that
        same row and would persist the marker into a USER_STOPPED turn.  There is no
        ``except BaseException`` here: ``CancelledError`` keeps propagating, it only no
        longer leaves the marker behind.
        """
        messages = self._conversation.messages
        if not 0 <= turn_start < len(messages):
            return
        row = messages[turn_start]
        had_previous = RECEIPT_DELIVERED_KEY in row
        previous = row.get(RECEIPT_DELIVERED_KEY)
        prior_ids = [item for item in previous if isinstance(item, str)] if isinstance(previous, list) else []
        fields = {**(evidence or {}), RECEIPT_DELIVERED_KEY: [*prior_ids, *ids]}
        self._conversation.annotate(turn_start, **fields)
        closed = False
        reason = "interrupted"
        try:
            if await self._conversation.commit():
                closed = True
                logger.debug(f"Reminder window closed for {len(ids)} effect(s)")
                return
            reason = "history save failed"
        except Exception as exc:
            reason = f"commit raised {exc!r}"
        finally:
            if not closed:
                if turn_start < len(self._conversation.messages):
                    kept = {
                        k: v for k, v in self._conversation.messages[turn_start].items() if k != RECEIPT_DELIVERED_KEY
                    }
                    if had_previous:
                        kept[RECEIPT_DELIVERED_KEY] = previous
                    self._conversation.messages[turn_start] = kept
                    self._conversation.mark_history_rewrite()
                logger.warning(f"Reminder close not persisted ({reason}); the window stays open")

    async def _close_stopped_turn(
        self,
        turn_start: int,
        response_kind: str,
        partial: dict[str, Any] | None,
    ) -> None:
        """Persist a turn the **user** stopped, half finished and marked as such.

        The opposite trade-off to :meth:`_abandon_incomplete_turn`, and
        deliberately so.  A client disconnect or a crash means nobody will come
        back for the answer, so the question is rolled back and retried from
        scratch.  A user stop means the exact opposite: they are going to say
        "continue", and the only way that continues instead of restarting is if the
        question, the finished tool rounds and the partial answer are all still
        there.

        Two boundaries keep this from writing an invalid history:

        * **Truncate back to the last commit.**  Rows added after it belong to a
          round that never finished — typically an assistant ``tool_calls`` row
          whose tool results were never written.  That sequence is not legal on
          the OpenAI wire, and it would poison every later request.
        * **Mark what does remain.**  ``turn_stopped=stopped_by_user`` goes on the
          turn's user row (always present, it is the turn boundary) and on the
          partial assistant row when there is one.  That is how a later reader —
          human or code — tells "the user pressed stop" from "it crashed".

        Shielded because the caller is a cancellation path: the marker is the
        whole point of the operation, so it must not itself be cancelled
        half-written.
        """
        with anyio.CancelScope(shield=True):
            committed = self._conversation.committed_count
            if len(self._conversation.messages) > committed:
                self._conversation.truncate_to(committed)
            if turn_start < committed:
                # Persist the evidence in the same annotation: the stop marker and
                # the effects/retry draft belong to the same user row, and a
                # second annotate would rewrite the whole history twice.
                fields = {
                    TURN_STOPPED_KEY: STOPPED_BY_USER,
                    **await self._turn_evidence_fields(turn_start),
                }
                self._conversation.annotate(turn_start, **fields)
            if partial is not None:
                self._conversation.add(with_kind(partial | {TURN_STOPPED_KEY: STOPPED_BY_USER}, response_kind))
            await self._conversation.commit()
        logger.info(
            f"Turn stopped by user; kept {len(self._conversation.messages) - turn_start} row(s) "
            f"of session {self._conversation.session_id!r} "
            f"(partial reply={len(str(partial.get('content', ''))) if partial else 0} chars)"
        )

    def _request_compaction(self, prompt_tokens: int = 0, threshold: int = 0) -> None:
        """Record that this turn saw the compaction signal.  Costs nothing.

        Deliberately synchronous: it runs while the session lock is held, and the
        whole point is that nothing expensive happens there.  The LLM call is
        ``drain_pending_compaction``'s, after the lock is released.

        A second signal before the drain runs simply overwrites the numbers —
        they are only inputs to the cooldown gate, and the newer pair is the more
        accurate description of how big the context now is.
        """
        self._pending_compaction = (prompt_tokens, threshold)

    async def drain_pending_compaction(self) -> None:
        """Perform a recorded compaction.  MUST be called with the lock released.

        Calling this while holding ``self._lock`` would deadlock on the write
        phase below. ``turn_lock`` is the only intended caller and gets the
        ordering right by construction.

        Concurrency: ``_compaction_in_flight`` makes a second entrant return
        immediately rather than start a competing summary. Without it, two
        overlapping drains would each summarize and each append a ``compacted``
        row; the projection takes the *last* one, so the earlier LLM call would
        be paid for and then discarded — and if their coverage boundaries
        differed, the surviving row's boundary could cut away rows the surviving
        summary never described. Skipping is safe because the signal is
        level-triggered: if the context is still over the threshold, the next
        turn raises it again.
        """
        pending = self._pending_compaction
        if pending is None or self._compaction_in_flight:
            return
        self._pending_compaction = None
        self._compaction_in_flight = True
        try:
            await self._maybe_compact(*pending)
        finally:
            self._compaction_in_flight = False

    async def _maybe_compact(self, prompt_tokens: int = 0, threshold: int = 0) -> None:
        """Invoke compact_history from system.py, insert compaction message
        into conversation.  system prompt merge + old-message trimming is
        deferred to ``project_history_for_wire()``.

        A cooldown guards against back-to-back compactions: the signal only says
        "prompt_tokens exceeded the threshold", and compaction cannot shrink the
        system prompt itself.  When the system prompt alone is a large fraction of
        the threshold, every subsequent turn re-raises the signal, so without this
        gate the session would re-summarize constantly — each pass paying an LLM
        call and eroding older context.

        Runs with the session lock **released**, so ``self._conversation.messages``
        can grow underneath it.  Two consequences are handled explicitly: the
        summary is generated from a snapshot taken up front, and the row it
        writes records that snapshot's length so the projection cuts there rather
        than at the row's own index.
        """
        compaction_fn = self._system_prompt.compaction_fn
        if compaction_fn is None:
            logger.warning("No compact_history function in system.py, skipping compaction")
            return

        if not self._compaction_cooldown_elapsed(prompt_tokens, threshold):
            return

        # Compaction's own cost, accumulated across however many LLM calls the
        # workspace's ``compact_history`` makes (the default makes one; the hijack
        # retry above makes two).  Summed rather than last-wins: a retried
        # compaction really did pay twice, and recording only the second call would
        # under-report exactly the passes that went wrong.
        comp_t0 = time.monotonic()
        comp_usage: ModelUsage | None = None

        async def complete_fn(messages: list[dict[str, Any]]) -> str:
            nonlocal comp_usage
            body: dict[str, Any] = {"messages": messages, "stream": True}
            parts: list[str] = []
            async with aclosing(self._ai_client.stream(body)) as stream:
                async for delta in stream:
                    if delta.content:
                        parts.append(delta.content)
                    if delta.usage is not None:
                        comp_usage = _sum_usage(comp_usage, delta.usage)
                    if delta.finish_reason == FINISH_REASON_ERROR:
                        raise AgentError(delta.content or "Compaction AI call failed")
            return "".join(parts)

        # Snapshot before the LLM call: the lock is not held, so the live list
        # can grow while the summary is generated.  Everything below reasons
        # about this snapshot, and ``covers`` records its length so the
        # projection deletes exactly what was summarized.
        snapshot = list(self._conversation.messages)
        covers = len(snapshot)

        comp_outcome = METRIC_OUTCOME_NORMAL
        try:
            summary = await compaction_fn(snapshot, complete_fn)
            if not summary:
                logger.debug("Compaction returned empty summary, skipping")
                comp_outcome = METRIC_OUTCOME_ERROR
                return
            source_chars = _conversation_chars(snapshot)
            if _summary_looks_hijacked(summary, source_chars):
                logger.warning(f"Compaction summary looks hijacked ({len(summary)} chars), retrying once")
                summary = await compaction_fn(snapshot, complete_fn)
                if not summary or _summary_looks_hijacked(summary, source_chars):
                    # Writing it would replace the whole conversation with the
                    # model's answer to the transcript, permanently.  Skipping
                    # leaves history un-compacted, which the next turn retries.
                    logger.error("Compaction summary still looks hijacked after retry, not writing it")
                    comp_outcome = METRIC_OUTCOME_ERROR
                    return
            logger.info(f"Compaction summary generated ({len(summary)} chars)")

            # Re-take the lock for the write only.  A turn may have started
            # during the LLM call and be mid-``add``/``commit``; interleaving
            # with it would put this row inside that turn's snapshot window,
            # where a rollback would take the summary down with it.  Cheap to
            # hold: an append plus one commit, with no network in between.
            #
            # This is a pure append at the tail, so ``Conversation.save()`` takes
            # its append path — the summary costs its own bytes, not a rewrite of
            # the whole history.
            async with self._lock:
                self._conversation.add(
                    {
                        "role": "compacted",
                        "content": summary,
                        "kind": KIND_COMPACTED,
                        COMPACTED_COVERS_KEY: covers,
                    }
                )
                await self._conversation.commit()
            # Watermark only on success: a failed compaction did not shrink
            # anything, so the next signal should still be allowed through.
            self._tokens_at_last_compaction = prompt_tokens or None
            logger.info("Compaction completed")
        except Exception as e:
            comp_outcome = METRIC_OUTCOME_ERROR
            logger.error(f"Compaction failed: {e!r}")
        finally:
            # **Its own row, never folded into the turn that triggered it.**
            #
            # A compaction can take tens of seconds.  Charged to that turn,
            # each turn reads cheap and the month's bill does not reconcile; charged
            # to the *next* turn, the expensive thing hides inside an innocent
            # question.  It is neither — it is tail work the lock has already been
            # released for, so it gets its own line whose ``ts`` is legitimately
            # later than the triggering turn's.
            #
            # Reached only after the compaction actually ran: the ``compaction_fn is
            # None`` and cooldown-refused paths return above this ``try`` and write
            # nothing, because no model call was made and a zero-cost row would read
            # as "compaction is cheap" rather than "compaction did not happen".
            with anyio.CancelScope(shield=True):
                await metrics.record(
                    "compaction",
                    session_id=self._conversation.session_id,
                    duration_s=time.monotonic() - comp_t0,
                    outcome=comp_outcome,
                    # The signal's own numbers: what the context had grown to, and
                    # the ceiling it crossed.  Distinct from the usage fields below
                    # — those are what summarizing *cost*.
                    signal_prompt_tokens=prompt_tokens or None,
                    threshold=threshold or None,
                    messages_covered=covers,
                    **_usage_fields(comp_usage),
                )

    def _compaction_cooldown_elapsed(self, prompt_tokens: int, threshold: int) -> bool:
        """Whether enough new context accrued since the last compaction.

        Requires growth of at least ``COMPACTION_COOLDOWN_FRACTION`` of the
        threshold.  Counted in upstream-reported ``prompt_tokens`` rather than
        message count, because a single tool result can be tens of thousands of
        tokens while two chat messages are a few hundred — a count-based gate
        would be meaningless for tool-heavy turns.

        Fails open: when the signal carries no usable numbers (older AI layer,
        malformed field) compaction proceeds as before.
        """
        last = self._tokens_at_last_compaction
        if last is None or prompt_tokens <= 0 or threshold <= 0:
            return True

        required = int(threshold * COMPACTION_COOLDOWN_FRACTION)
        grown = prompt_tokens - last
        if grown >= required:
            return True
        if grown < 0:
            # The watermark is the *pre*-compaction count, so a successful
            # compaction guarantees the next turn reports fewer tokens and
            # ``grown`` goes negative — permanently, since it can then never
            # reach ``required`` again.  Without this branch the cooldown rejections
            # are dominated by negative growth, i.e. the gate refuses to compact
            # *because the last compaction worked*.  Shrinkage is evidence the mechanism works, and the
            # signal only fires while ``prompt_tokens`` is still over the
            # threshold, so this is exactly when compaction should run.
            logger.info(
                f"Compaction allowed: prompt_tokens fell {-grown} below the last "
                f"compaction's watermark, so the previous pass did shrink the context."
            )
            return True
        logger.info(
            f"Compaction skipped by cooldown: prompt_tokens grew {grown} since last "
            f"compaction (need {required}; threshold={threshold}). The system prompt "
            f"likely dominates the budget, so re-summarizing would not shrink it."
        )
        return False
