"""Shared data models, rules and helpers for the Method runtime."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType
from typing import Literal


def _validate_token_count(value: int | None, name: str) -> None:
    """Validate an optional non-negative token count."""

    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer or None")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")


@dataclass(frozen=True, slots=True)
class AgentConfig:
    """Immutable run configuration of an Agent; raises ValueError without a non-empty system_prompt."""

    name: str
    system_prompt: str | None = None
    model: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    thinking_budget_tokens: int | None = None
    engine: str | None = None
    tools: tuple[str, ...] = ()
    max_turns: int | None = None
    context_schema: tuple[str, ...] | None = None
    api_base: str | None = None
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        """Validate the name and freeze iterable settings so the runtime configuration stays stable."""
        object.__setattr__(self, "name", assert_safe_name(self.name))
        if not self.system_prompt:
            raise ValueError("AgentConfig requires a non-empty system_prompt")
        object.__setattr__(self, "tools", tuple(self.tools))
        if self.context_schema is not None:
            object.__setattr__(self, "context_schema", tuple(self.context_schema))


def _with_agent_defaults(
    config: AgentConfig,
    *,
    max_tokens: int,
    temperature: float,
) -> AgentConfig:
    """Resolve operation-specific defaults without losing explicit values."""

    return replace(
        config,
        max_tokens=max_tokens if config.max_tokens is None else config.max_tokens,
        temperature=temperature if config.temperature is None else config.temperature,
    )


@dataclass(frozen=True, slots=True)
class AgentInvocation:
    """The prompt and optional context of one Agent call."""

    prompt: str
    context: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        """Copy the context read-only so later caller changes do not alter the request."""
        if self.context is not None:
            object.__setattr__(
                self,
                "context",
                MappingProxyType(dict(self.context)),
            )


@dataclass(frozen=True, slots=True)
class SessionResult:
    """Text returned by a session, with optional token usage."""

    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None

    def __post_init__(self) -> None:
        """Reject values that cannot be represented as portable JSON counts."""

        _validate_token_count(self.input_tokens, "input_tokens")
        _validate_token_count(self.output_tokens, "output_tokens")


type SessionRunner = Callable[
    [AgentConfig, AgentInvocation],
    Awaitable[SessionResult | str],
]


@dataclass(frozen=True, slots=True)
class PipelineStep:
    """One async pipeline step with a readable label."""

    fn: Callable[[object], Awaitable[object]]
    label: str | None = None


@dataclass(frozen=True, slots=True)
class RegexRule:
    """Static rule: the target field must match a regular expression."""

    pattern: str | re.Pattern[str]
    on: str
    kind: Literal["regex"] = field(default="regex", init=False)


@dataclass(frozen=True, slots=True)
class ContainsRule:
    """Static rule: the target field must contain the given text."""

    needle: str
    on: str
    kind: Literal["contains"] = field(default="contains", init=False)


@dataclass(frozen=True, slots=True)
class EqualsRule:
    """Static rule: the target field must equal the given text."""

    expected: str
    on: str
    kind: Literal["equals"] = field(default="equals", init=False)


@dataclass(frozen=True, slots=True)
class RangeRule:
    """Numeric range rule; raises TypeError or ValueError unless the bounds are comparable."""

    value: float
    minimum: float | None = None
    maximum: float | None = None
    kind: Literal["range"] = field(default="range", init=False)

    def __post_init__(self) -> None:
        """Reject booleans and invalid bounds so the range is comparable."""
        if isinstance(self.value, bool) or not isinstance(self.value, int | float):
            raise TypeError("RangeRule value must be numeric")
        if self.minimum is not None and (isinstance(self.minimum, bool) or not isinstance(self.minimum, int | float)):
            raise TypeError("RangeRule minimum must be numeric")
        if self.maximum is not None and (isinstance(self.maximum, bool) or not isinstance(self.maximum, int | float)):
            raise TypeError("RangeRule maximum must be numeric")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("RangeRule minimum must be <= maximum")


@dataclass(frozen=True, slots=True)
class PredicateRule:
    """Static rule decided by a sync or async predicate."""

    fn: Callable[[], Awaitable[bool] | bool]
    kind: Literal["predicate"] = field(default="predicate", init=False)


type StaticRule = RegexRule | ContainsRule | EqualsRule | RangeRule | PredicateRule


@dataclass(frozen=True, slots=True)
class AgentHandle:
    """A registered Agent and its immutable configuration."""

    name: str
    config: AgentConfig
    kind: Literal["agent"] = field(default="agent", init=False)


@dataclass(frozen=True, slots=True)
class ServiceParam:
    """One parameter a service handle accepts."""

    name: str
    description: str | None = None
    required: bool = True


@dataclass(frozen=True, slots=True)
class ServiceHandle:
    """A service with its parameter schema and optional description."""

    name: str
    params: tuple[ServiceParam, ...] = ()
    description: str | None = None
    kind: Literal["service"] = field(default="service", init=False)

    def __post_init__(self) -> None:
        """Freeze the parameter sequence so the service declaration stays immutable."""
        object.__setattr__(self, "params", tuple(self.params))


@dataclass(frozen=True, slots=True)
class BlockHandle:
    """A reusable flow block with an optional description."""

    name: str
    description: str | None = None
    kind: Literal["block"] = field(default="block", init=False)


@dataclass(frozen=True, slots=True)
class ExecResult:
    """A command's output, status, duration and truncation."""

    stdout: str
    raw: str
    exit_code: int
    duration_ms: float
    stderr: str = ""
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class RunResult:
    """A flow run's id, directory and final state."""

    run_id: str
    run_dir: str
    status: Literal["ok", "error"]


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Call count and optional input and output token counts."""

    calls: int
    input: int | None
    output: int | None

    def __post_init__(self) -> None:
        """Keep persisted token usage within the non-negative integer domain."""

        if isinstance(self.calls, bool) or not isinstance(self.calls, int):
            raise TypeError("calls must be an integer")
        if self.calls < 0:
            raise ValueError("calls must be non-negative")
        _validate_token_count(self.input, "input")
        _validate_token_count(self.output, "output")


@dataclass(frozen=True, slots=True)
class TokenSummary:
    """Usage grouped by user calls and framework calls, with a flat total of both."""

    user: TokenUsage
    internal: TokenUsage
    calls: int
    input: int | None
    output: int | None


type TraceStatus = Literal["running", "ok", "error", "cancelled"]
type TraceKind = Literal[
    "run",
    "session",
    "call",
    "parallel",
    "if",
    "ifBranch",
    "forEach",
    "iteration",
    "evaluate",
    "choice",
    "choiceBranch",
    "loop",
    "pipeline",
    "pipelineStep",
    "retry",
    "block",
    "exec",
    "input",
]


@dataclass(slots=True)
class ExecutionTrace:
    """An execution-tree node; children and metadata are copies isolated from caller input."""

    trace_id: str
    kind: TraceKind
    label: str
    started_at: str
    status: TraceStatus = "running"
    finished_at: str | None = None
    duration_ms: float | None = None
    input_summary: str | None = None
    output_summary: str | None = None
    children: tuple[ExecutionTrace, ...] = ()
    tokens: TokenUsage | None = None
    cached: bool = False
    metadata: dict[str, object] = field(default_factory=dict)
    error: str | None = None

    def __post_init__(self) -> None:
        """Copy mutable input and freeze the children so later outside changes do not leak in."""
        self.children = tuple(self.children)
        self.metadata = dict(self.metadata)

    def to_dict(self) -> dict[str, object]:
        """Convert the execution tree to plain, serializable dicts recursively."""
        tokens = None
        if self.tokens is not None:
            tokens = {
                "calls": self.tokens.calls,
                "input": self.tokens.input,
                "output": self.tokens.output,
            }
        return {
            "trace_id": self.trace_id,
            "kind": self.kind,
            "label": self.label,
            "started_at": self.started_at,
            "status": self.status,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "input_summary": self.input_summary,
            "output_summary": self.output_summary,
            "children": [child.to_dict() for child in self.children],
            "tokens": tokens,
            "cached": self.cached,
            "metadata": dict(self.metadata),
            "error": self.error,
        }


_WINDOWS_RESERVED_NAME = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)",
    re.IGNORECASE,
)
_WINDOWS_UNSAFE_CHARACTERS = frozenset('<>:"/\\|?*')


def assert_safe_name(name: str) -> str:
    """A cross-platform safe NFC name; raises ValueError when naming rules are broken."""

    if not isinstance(name, str) or not name:
        raise ValueError("name must be a non-empty string")

    # Normalize equivalent Unicode forms first, so one name cannot map to different files.
    normalized = unicodedata.normalize("NFC", name)
    # Reject paths, control characters and Windows reserved names; names become run directories and ids.
    if normalized == "." or ".." in normalized:
        raise ValueError(f'name "{name}" must not contain ".."')
    if any(
        character in _WINDOWS_UNSAFE_CHARACTERS or unicodedata.category(character)[0] in {"C", "Z"}
        for character in normalized
    ):
        raise ValueError(f'name "{name}" contains an unsafe character')
    if _WINDOWS_RESERVED_NAME.match(normalized):
        raise ValueError(f'name "{name}" is a Windows reserved device name')
    if normalized.endswith((".", " ")):
        raise ValueError(f'name "{name}" must not end with a period or space')
    return normalized


def aggregate_tokens(root: ExecutionTrace) -> TokenSummary:
    """Sum uncached tokens recursively, split into user and internal by call owner."""

    user_calls = 0
    user_input: int | None = 0
    user_output: int | None = 0
    internal_calls = 0
    internal_input: int | None = 0
    internal_output: int | None = 0

    def visit(node: ExecutionTrace) -> None:
        """Depth-first sum of one node's billable usage and its children's."""
        nonlocal user_calls, user_input, user_output
        nonlocal internal_calls, internal_input, internal_output
        if node.tokens is not None and not node.cached:
            owner = node.metadata.get("evaluator_agent")
            if owner is None:
                owner = node.metadata.get("evaluator")
            if owner is None:
                owner = node.metadata.get("agent", "")
            is_internal = isinstance(owner, str) and owner.startswith("__")
            if is_internal:
                internal_calls += 1
                internal_input = (
                    None if internal_input is None or node.tokens.input is None else internal_input + node.tokens.input
                )
                internal_output = (
                    None
                    if internal_output is None or node.tokens.output is None
                    else internal_output + node.tokens.output
                )
            else:
                user_calls += 1
                user_input = None if user_input is None or node.tokens.input is None else user_input + node.tokens.input
                user_output = (
                    None if user_output is None or node.tokens.output is None else user_output + node.tokens.output
                )
        # Children can nest and hold their own calls, so the whole tree is walked.
        for child in node.children:
            visit(child)

    visit(root)
    user = TokenUsage(calls=user_calls, input=user_input, output=user_output)
    internal = TokenUsage(
        calls=internal_calls,
        input=internal_input,
        output=internal_output,
    )
    return TokenSummary(
        user=user,
        internal=internal,
        calls=user.calls + internal.calls,
        input=(None if user.input is None or internal.input is None else user.input + internal.input),
        output=(None if user.output is None or internal.output is None else user.output + internal.output),
    )


def format_token_count(count: int | None) -> str:
    """Format a token count as compact human-readable text."""
    if count is None:
        return "unknown"
    if count < 1_000:
        return str(count)
    if count < 1_000_000:
        value = Decimal.from_float(float(count) / 1_000).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return f"{value}k"
    value = Decimal.from_float(float(count) / 1_000_000).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{value}M"
