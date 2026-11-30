"""Itemised accounting for the assembled system prompt.

The kernel logs one number for the whole prompt (``System prompt loaded``
/ ``System prompt rebuilt`` in ``system_prompt.py``). That number is the
fixed cost re-sent on **every** turn, so when it grows large the
only useful question is *which section* is paying for it — and a single
total cannot answer that.

This module is the answer. A workspace builder appends its prompt through
:class:`PromptBudget` instead of a bare ``list[str]``, and the resulting
:meth:`PromptBudget.render` output *is* the prompt — so the itemisation is
derived from the same list that produced the string, not from a parallel
tally that can silently drift out of sync with it.

Two deliberate choices, both learned the hard way in this repo:

* **Reconciliation is by construction, not by convention.** ``render()``
  joins exactly what ``breakdown()`` measures, and the join separators are
  their own line item. :attr:`PromptBreakdown.residual` is therefore
  always 0; it is reported anyway, and logged at WARNING when it is not,
  because a nonzero residual means this module has a bug and the numbers
  underneath it cannot be trusted.
* **The breakdown logs at INFO.** Production pins INFO (see
  ``_logging.setup_logging``), and the one number worth having must not
  hide behind DEBUG. It logs
  through loguru rather than stdlib ``logging`` on purpose: nothing in
  this project configures the stdlib root logger, so a stdlib
  ``logger.info`` from a workspace module is discarded before it reaches
  any sink.

Tool JSON schemas are **not** part of the prompt — they travel in the
request body's own ``tools`` array (see ``agent.py``). They are a real
per-turn fixed cost, but they do not belong in this total.  They are logged
separately by :func:`log_tool_schema_size`, and the request assembly point
logs one combined fixed-cost line via :func:`log_request_fixed_cost`.

Token estimates are **not** computed here from a hardcoded characters-per-token
ratio.  The only ratio this repo trusts is ``RequestAssembler.chars_per_token``,
calibrated from the upstream's own ``usage.prompt_tokens``; the combined line
uses it and labels whether it is calibrated yet.  ``chars // 4`` under-reports badly on Chinese-dense prompts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

# Sections below this share of the total are folded into one "other" line so
# the log stays one screen. They are still counted in full.
_SMALL_ITEM_SHARE = 0.005

_SEPARATOR_LABEL = "join separators (\\n)"


@dataclass(frozen=True)
class PromptItem:
    """One labelled contributor to the prompt, with its char count."""

    label: str
    chars: int
    # How many appended fragments carry this label — a section built from
    # several ``add`` calls (per-file bootstrap, say) is still one item.
    fragments: int = 1

    def share_of(self, total: int) -> float:
        return (self.chars / total) if total else 0.0


@dataclass(frozen=True)
class PromptBreakdown:
    """Itemised prompt cost. ``residual`` is 0 unless this module is wrong."""

    total: int
    items: tuple[PromptItem, ...]
    separators: int
    residual: int

    @property
    def accounted(self) -> int:
        return sum(item.chars for item in self.items) + self.separators

    def reconciles(self) -> bool:
        return self.residual == 0


@dataclass
class PromptBudget:
    """Collects labelled prompt fragments, renders them, and itemises them.

    Use it exactly where a ``list[str]`` of prompt parts would go::

        budget = PromptBudget()
        budget.add("identity (SOUL.md)", identity)
        budget.add("static: tool call style", "", TOOL_CALL_STYLE_SECTION)
        prompt = budget.render()
        budget.log(context="agent=<pack name>")

    Empty and blank fragments are kept, not dropped: the assembled prompt
    contains them, so dropping them here would break reconciliation.
    """

    separator: str = "\n"
    _parts: list[tuple[str, str]] = field(default_factory=list)

    def add(self, label: str, *texts: str) -> None:
        """Append one or more fragments, all attributed to ``label``.

        Passing several fragments mirrors the ``["", SECTION]`` idiom of the
        workspace builders: the blank spacer is charged to the section it
        introduces rather than to a catch-all.
        """
        for text in texts:
            self._parts.append((label, text))

    def add_if(self, condition: object, label: str, *texts: str | None) -> bool:
        """``add`` when ``condition`` is truthy. Returns whether it added.

        Conditionally-injected sections are the interesting ones for a
        trimming decision — this keeps the call site a single line so the
        condition stays readable next to the label.

        ``texts`` admits ``None`` because the usual call site passes the very
        value it just tested (``add_if(x := f(), label, "", x)``) and the
        builders that feed it return ``str | None``. A ``None`` only ever
        arrives on the falsy path, which returns before reaching ``add``.
        """
        if not condition:
            return False
        self.add(label, *(text for text in texts if text is not None))
        return True

    def render(self) -> str:
        """The assembled prompt. This is what ``breakdown()`` measures."""
        return self.separator.join(text for _, text in self._parts)

    def breakdown(self, actual: str | None = None) -> PromptBreakdown:
        """Itemise by label, preserving first-appearance order.

        ``actual`` is the prompt string as finally handed to the kernel. Pass
        it whenever the caller post-processes ``render()`` output — the whole
        point of the residual is to catch text that reached the model without
        passing through a labelled ``add``, and reconciling against our own
        ``render()`` could never catch that.
        """
        chars: dict[str, int] = {}
        fragments: dict[str, int] = {}
        for label, text in self._parts:
            chars[label] = chars.get(label, 0) + len(text)
            fragments[label] = fragments.get(label, 0) + 1

        items = tuple(PromptItem(label, chars[label], fragments[label]) for label in chars)
        separators = len(self.separator) * max(len(self._parts) - 1, 0)
        total = len(self.render() if actual is None else actual)
        return PromptBreakdown(
            total=total,
            items=items,
            separators=separators,
            residual=total - sum(item.chars for item in items) - separators,
        )

    def log(self, *, context: str = "", actual: str | None = None) -> PromptBreakdown:
        """Log the itemised breakdown at INFO and return it."""
        breakdown = self.breakdown(actual)
        log_breakdown(breakdown, context=context)
        return breakdown


def estimate_tokens(chars: int, chars_per_token: float) -> int | None:
    """Estimate tokens from characters and a measured chars/token ratio.

    ``chars_per_token`` is the same ratio ``RequestAssembler`` calibrates from
    ``sent_chars / prompt_tokens``.  Returns ``None`` when no usable ratio is
    available, rather than silently falling back to a fixed divisor: the old
    ``chars // 4`` was the misleading number this function replaces.
    """
    if chars <= 0:
        return 0
    if chars_per_token <= 0:
        return None
    return round(chars / chars_per_token)


def system_prompt_chars(messages: list[dict[str, Any]]) -> int:
    """Content length of the request's system message, or 0 when absent.

    Reads the already-projected request body rather than asking the workspace
    builder, so the number is measured on the same object the budget was
    computed over (including a compaction summary merged into the system row).
    """
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            content = message.get("content")
            return len(content) if isinstance(content, str) else 0
    return 0


def log_request_fixed_cost(
    *,
    prompt_chars: int,
    tool_schema_chars: int,
    chars_per_token: float,
    calibrated: bool,
    context: str = "",
) -> tuple[int, int | None]:
    """Log the one combined fixed-cost total for a request.

    Reporting the two components separately, each with its own ``chars // 4``
    token estimate, matches neither the provider's accounting nor anyone's
    reading: nobody adds them together, so a very large fixed floor is read as
    two smaller numbers.  This line is the only place a request-level
    token estimate is emitted, and the ratio is the session's calibrated one.

    Returns ``(total chars, estimated tokens or None)``.
    """
    total = prompt_chars + tool_schema_chars
    tokens = estimate_tokens(total, chars_per_token)
    suffix = f" [{context}]" if context else ""
    if tokens is None:
        logger.info(
            f"Request fixed cost{suffix}: system_prompt={prompt_chars} + tool_schemas={tool_schema_chars} "
            f"= {total} chars (token estimate unavailable: chars_per_token={chars_per_token})"
        )
    else:
        provenance = "calibrated" if calibrated else "default; not yet calibrated"
        logger.info(
            f"Request fixed cost{suffix}: system_prompt={prompt_chars} + tool_schemas={tool_schema_chars} "
            f"= {total} chars (~{tokens} tokens @{chars_per_token:.2f} chars/token, {provenance})"
        )
    return total, tokens


def log_cache_observation(
    *,
    cached_tokens: int | None,
    prompt_tokens: int | None,
    tools_exposed: int,
    tools_total: int,
    tool_schema_chars: int,
    tools_fingerprint: str = "",
    context: str = "",
) -> None:
    """Log one round's cache-hit observation at INFO.

    Missing upstream counts stay distinct from zero (the same rule
    ``_usage_fields`` follows for the metrics row): ``None`` prints
    ``not reported``, not ``0``.  A 0% hit rate and "the provider did not report"
    lead to opposite conclusions about whether the prefix is cacheable.

    The tool count and schema size are on this line because the decision this
    observation exists for — "can the tool array be narrowed?" — only makes
    sense when a cache change can be attributed to the tool surface.
    """
    suffix = f" [{context}]" if context else ""
    cached = "not reported" if cached_tokens is None else f"{cached_tokens} tokens"
    prompt = "not reported" if prompt_tokens is None else f"{prompt_tokens} tokens"
    line = f"Cache observation{suffix}: cached={cached} / prompt={prompt}"
    if cached_tokens is not None and prompt_tokens:
        line += f" ({cached_tokens / prompt_tokens:.1%})"
    line += f", tools={tools_exposed}/{tools_total}, schemas={tool_schema_chars} chars"
    if tools_fingerprint:
        line += f", fingerprint={tools_fingerprint}"
    logger.info(line)


def log_breakdown(breakdown: PromptBreakdown, *, context: str = "") -> None:
    """Emit the itemisation at INFO, largest item first.

    One line per section. Small sections are summarised on a single line so
    that 150-odd tools' worth of one-line entries cannot bury the sections
    that actually matter — their chars stay in the total either way.
    """
    suffix = f" [{context}]" if context else ""
    total = breakdown.total
    logger.info(f"System prompt breakdown{suffix}: total={total} chars")

    ranked = sorted(breakdown.items, key=lambda item: item.chars, reverse=True)
    folded: list[PromptItem] = []
    for item in ranked:
        if item.share_of(total) < _SMALL_ITEM_SHARE and item.chars < total:
            folded.append(item)
            continue
        fragments = f" x{item.fragments}" if item.fragments > 1 else ""
        logger.info(f"  {item.chars:>7} chars {item.share_of(total) * 100:>5.1f}%  {item.label}{fragments}")

    if folded:
        small = sum(item.chars for item in folded)
        share = (small / total * 100) if total else 0.0
        logger.info(f"  {small:>7} chars {share:>5.1f}%  <{_SMALL_ITEM_SHARE * 100:g}% each, {len(folded)} sections")

    if breakdown.separators:
        share = breakdown.separators / total * 100 if total else 0.0
        logger.info(f"  {breakdown.separators:>7} chars {share:>5.1f}%  {_SEPARATOR_LABEL}")

    # Stated unconditionally: "the parts add up" is the claim that makes every
    # number above worth acting on, so it is on the record next to them.
    if breakdown.reconciles():
        logger.info(f"  reconciled: {breakdown.accounted} accounted == {total} total, residual 0")
    else:
        logger.warning(
            f"System prompt breakdown does NOT reconcile{suffix}: "
            f"{breakdown.accounted} accounted vs {total} total, "
            f"residual {breakdown.residual:+d} chars — itemisation is unreliable, do not size a trim from it"
        )


def log_tool_schema_size(tool_defs: list[dict[str, Any]], *, context: str = "") -> int:
    """Log the serialised size of the request's ``tools`` array at INFO.

    Deliberately *not* folded into the prompt breakdown: these schemas are a
    sibling field of ``messages`` in the request body, not prompt text, so
    adding them to the prompt total would produce a number that matches
    neither the ``System prompt loaded`` log nor the request. They are logged
    because they are the same kind of cost — paid in full on every turn — and
    a trimming decision needs both figures side by side.

    Returns the serialised char count.
    """
    if not tool_defs:
        return 0
    # ``separators`` matches the compact form an HTTP client actually sends;
    # the default ``json.dumps`` spacing would overstate this by ~2 chars/key.
    payload = json.dumps(tool_defs, ensure_ascii=False, separators=(",", ":"))
    chars = len(payload)
    suffix = f" [{context}]" if context else ""
    logger.info(
        f"Tool schemas{suffix}: {len(tool_defs)} tools, {chars} chars "
        f"in the request tools array — combined total logged as Request fixed cost"
    )
    return chars
