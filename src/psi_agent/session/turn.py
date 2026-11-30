"""State and pure helpers for one ``SessionAgent.run`` turn.

A turn is a sequence of rounds; each round assembles one request, streams one
model reply, and either dispatches the requested tools or commits the answer.
The steps themselves are ``SessionAgent`` methods (they need its registries);
this module holds what they pass between each other.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from psi_agent.session.effect_reminder import Reminder
from psi_agent.session.history_display import THINKING_MS_KEY, with_kind
from psi_agent.session.protocol import AgentRunResult, AgentRunStatus, AgentStopCause, ModelUsage
from psi_agent.session.tool_convergence import ToolCallConvergence


@dataclass
class TurnMetrics:
    """Inputs to the single ``turn`` metrics row, accumulated across rounds."""

    turn_index: int
    t0: float = field(default_factory=time.monotonic)
    ttft_s: float | None = None
    req_bytes: int | None = None
    tools_exposed: int | None = None
    tools_activated: int | None = None
    tools_total: int | None = None
    tool_calls: int = 0
    budget_overruns: int = 0
    max_over_budget_chars: int = 0
    tool_schema_chars: int = 0
    tools_fingerprint: str = ""
    prompt_chars: int = 0
    fixed_cost_chars: int = 0
    usage: ModelUsage | None = None
    had_error_chunk: bool = False
    stop_cause: AgentStopCause | None = None
    exc: BaseException | None = None


@dataclass
class RoundState:
    """What one streamed model reply produced."""

    content: str = ""
    reasoning: str = ""
    tool_call_parts: dict[int, dict[str, Any]] = field(default_factory=dict)
    finish_reason: str | None = None
    compaction_needed: bool = False
    compaction_prompt_tokens: int = 0
    compaction_threshold: int = 0
    cache_logged: bool = False

    def add_tool_call_deltas(self, deltas: list[dict[str, Any]]) -> None:
        """Merge streamed tool-call fragments by ``index``: ``id`` / ``name`` take the
        latest non-empty value, ``arguments`` concatenate."""
        for tc in deltas:
            idx = tc.get("index", 0)
            acc = self.tool_call_parts.setdefault(
                idx,
                {"id": tc.get("id", ""), "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if tc.get("id"):
                acc["id"] = tc["id"]
            func = tc.get("function", {})
            if func.get("name"):
                acc["function"]["name"] = func["name"]
            if func.get("arguments"):
                acc["function"]["arguments"] += func["arguments"]

    def tool_calls(self) -> list[dict[str, Any]]:
        return [self.tool_call_parts[i] for i in sorted(self.tool_call_parts)]


@dataclass(frozen=True)
class ToolCall:
    """One requested call, decoded; ``argument_error`` is set instead of raising."""

    call_id: str
    name: str
    args: dict[str, Any]
    argument_error: str | None = None


def parse_tool_call(tc: dict[str, Any]) -> ToolCall:
    func_info = tc.get("function", {})
    name = func_info.get("name", "")
    raw_args = func_info.get("arguments", "{}")
    try:
        args = json.loads(raw_args)
    except (json.JSONDecodeError, TypeError):
        logger.warning(f"Failed to parse tool call arguments: {raw_args[:1000]!r}")
        return ToolCall(tc.get("id", ""), name, {}, f"Error: Tool '{name}' arguments must be valid JSON")
    if not isinstance(args, dict):
        logger.warning(f"Tool arguments is not a dict: {type(args).__name__}")
        return ToolCall(tc.get("id", ""), name, {}, f"Error: Tool '{name}' arguments must be a JSON object")
    return ToolCall(tc.get("id", ""), name, args)


def assistant_message(content: str, reasoning: str, tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant"}
    if content:
        msg["content"] = content
    if tool_calls:
        msg["tool_calls"] = tool_calls
    if reasoning:
        msg["reasoning"] = reasoning
    return msg


@dataclass
class TurnState:
    """Everything the steps of one turn share."""

    kind: str
    start: int
    reminder: Reminder | None
    request_params: dict[str, Any]
    after_turn_message: dict[str, Any]
    metrics: TurnMetrics
    on_result: Callable[[AgentRunResult], None] | None = None
    started: float = field(default_factory=time.monotonic)
    convergence: ToolCallConvergence = field(default_factory=ToolCallConvergence)
    model_turns: int = 0
    round: RoundState = field(default_factory=RoundState)

    def with_thinking_ms(self, msg: dict[str, Any]) -> dict[str, Any]:
        return msg | {THINKING_MS_KEY: max(0, int((time.monotonic() - self.started) * 1000))}

    def row(self, msg: dict[str, Any]) -> dict[str, Any]:
        """An assistant row stamped with this turn's thinking time and kind."""
        return with_kind(self.with_thinking_ms(msg), self.kind)

    def finish(
        self,
        status: AgentRunStatus,
        stop_cause: AgentStopCause,
        model_finish_reason: str | None,
        *,
        uncertain_effects: bool = False,
    ) -> None:
        self.metrics.stop_cause = stop_cause
        if self.on_result is not None:
            self.on_result(
                AgentRunResult(
                    status=status,
                    stop_cause=stop_cause,
                    model_finish_reason=model_finish_reason,
                    model_turns=self.model_turns,
                    uncertain_effects=uncertain_effects,
                )
            )
