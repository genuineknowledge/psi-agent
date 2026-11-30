"""Activation's pure half: what counts as a described tool, and how it joins the array.

The agent-loop test (``test_agent_tool_activation.py``) proves the wiring; this
file pins the rules that wiring depends on, including the ones that only matter
when they are *not* hit: a not-found reply that suggests names, a reply naming a
different tool than the argument, a tool already in the base array.

The deep-copy criterion is not hygiene. ``build_tool_defs`` puts
``tool.parameters`` into the wire dict by reference, and the request path owns
and may edit the array — without the copy, one round's edit would rewrite what
every later round advertises, silently, and only on the rounds after a
mutation.
"""

from __future__ import annotations

import json

from psi_agent.session.tool_activation import (
    ACTIVATION_ENV,
    activation_enabled,
    described_tool_name,
    merge_activated,
)
from psi_agent.session.tool_defs import build_tool_defs


class _FakeTool:
    def __init__(self, name: str) -> None:
        self.name = name
        self.description = f"desc for {name}"
        self.parameters = {"type": "object", "properties": {"q": {"type": "string"}}}


def _tools(*names: str) -> dict[str, _FakeTool]:
    return {name: _FakeTool(name) for name in names}


def _names(defs: list[dict]) -> list[str]:
    return [d["function"]["name"] for d in defs]


# -- the switch ---------------------------------------------------------------


def test_activation_is_on_when_unset_or_blank() -> None:
    assert activation_enabled({}) is True
    assert activation_enabled({ACTIVATION_ENV: "  "}) is True


def test_activation_switch_accepts_the_usual_spellings() -> None:
    for raw in ("1", "true", "on", "yes", "ON"):
        assert activation_enabled({ACTIVATION_ENV: raw}) is True, raw
    for raw in ("0", "false", "off", "no", "OFF"):
        assert activation_enabled({ACTIVATION_ENV: raw}) is False, raw


def test_an_unknown_switch_value_keeps_activation_on() -> None:
    """A typo in a deployment env must not quietly remove the bridge."""
    assert activation_enabled({ACTIVATION_ENV: "maybe"}) is True


# -- what a describe success looks like ---------------------------------------


def test_a_hit_is_recognised_by_its_first_line() -> None:
    result = "Tool: wiki_write\nFile: wiki_write.py\nSignature: async def wiki_write(...)\n\nWrites a page."

    assert described_tool_name("tool_describe", {"name": "wiki_write"}, result) == "wiki_write"


def test_the_argument_is_stripped_before_matching() -> None:
    result = "Tool: goal_list\nFile: goal_list.py\n\nLists goals."

    assert described_tool_name("tool_describe", {"name": "  goal_list \n"}, result) == "goal_list"


def test_a_not_found_reply_with_suggestions_is_not_a_hit() -> None:
    """The suggestions contain real names; a substring match would activate one."""
    result = "(no tool named 'wik'; did you mean: wiki_list, wiki_write)"

    assert described_tool_name("tool_describe", {"name": "wik"}, result) is None


def test_a_reply_naming_another_tool_is_not_a_hit() -> None:
    """Format drift or a rename: activate what the model was shown, never a guess."""
    result = "Tool: goal_list\nFile: goal_list.py\n\nLists goals."

    assert described_tool_name("tool_describe", {"name": "goal_set"}, result) is None


def test_empty_names_and_other_tools_never_activate() -> None:
    hit = "Tool: hidden_tool\nFile: hidden_tool.py\n\nx"

    assert described_tool_name("tool_describe", {"name": ""}, hit) is None
    assert described_tool_name("tool_describe", {}, hit) is None
    assert described_tool_name("tool_search", {"name": "hidden_tool"}, hit) is None


# -- joining the array --------------------------------------------------------


def test_activated_tools_go_after_the_base_in_name_order() -> None:
    """Base order is whatever the frozen array says; activated names are sorted."""
    base = build_tool_defs(_tools("beta", "alpha"))
    merged = merge_activated(base, _tools("zeta", "gamma", "alpha"))

    assert _names(merged) == ["beta", "alpha", "gamma", "zeta"]


def test_a_tool_already_in_the_base_is_not_added_again() -> None:
    base = merge_activated([], _tools("declared_tool"))
    merged = merge_activated(base, _tools("declared_tool", "hidden_tool"))

    assert _names(merged) == ["declared_tool", "hidden_tool"]
    assert len(merged) == 2


def test_repeated_merges_are_byte_identical() -> None:
    """The array is a prefix-cache key: same activation set must serialise the same."""
    base = merge_activated([], _tools("alpha", "beta"))
    activated = _tools("delta", "gamma")

    first = json.dumps(merge_activated(base, activated), ensure_ascii=False)
    second = json.dumps(merge_activated(base, activated), ensure_ascii=False)

    assert first == second


def test_merging_without_activations_leaves_the_base_alone() -> None:
    base = merge_activated([], _tools("alpha"))

    assert merge_activated(base, {}) == base


def test_mutating_the_merged_array_cannot_poison_the_activated_schema() -> None:
    activated = _tools("hidden_tool")

    merged = merge_activated([], activated)
    merged[-1]["function"]["parameters"]["properties"]["injected"] = {"type": "string"}

    again = merge_activated([], activated)
    assert "injected" not in again[-1]["function"]["parameters"]["properties"]
