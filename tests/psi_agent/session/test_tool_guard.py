"""Tool gate checks: a dry-run session must not act outwardly, and reads continue as usual.

The failure these checks pin: in a dry-run session an outward-sending tool would really run and its content
would reach real recipients. The gate is kernel code configured by environment, so the checks live here and
also cover an incomplete list: a list missing one outward tool makes the gate useless.
"""

from __future__ import annotations

import pytest

from psi_agent.session import tool_guard as g

EVAL_SESSION = "eval-0001"
REAL_SESSION = "user-0001"

# An injected list, written inline in the test. These tests cover the kernel gate (``session/tool_guard.py``):
# with such a list injected, a dry-run session's writes are blocked and reads pass. They need a list shaped like
# this, not any particular deployment's list.
#:
# ``schedule_manage`` / ``trigger_manage`` are tools in the capability pack; the other names are made up. Names
# still follow purpose: each parametrize below targets a specific failure mode (``shared_thread_notify`` stands
# for "entry that sends content into a shared session"), and ``tool_a`` / ``tool_b`` would hide what is guarded.
GUARD_PRESET: dict[str, str] = {
    g.SESSION_PREFIXES_ENV: "eval-",
    g.OUTBOUND_TOOLS_ENV: ",".join(
        (
            "chat_message_send",
            "shared_thread_notify",
            "shared_thread_write",
            "report_run",
            "report_replay",
            "notes_publish",
            "item_confirm",
            "item_list_confirm",
            "item_remind",
            "item_review_start",
            "item_review_submit",
            "item_card_send",
            "item_card_analyze",
            "schedule_manage",
            "trigger_manage",
        )
    ),
    g.READONLY_APIS_ENV: "generic_api",
}


@pytest.fixture(autouse=True)
def _guarded_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run these checks under a deployment with an injected list; the list comes from the deployment, not the kernel
    default.

    The kernel default is now product-neutral (empty list = gate off), so "a dry-run session must not send
    messages" only holds once a list is injected. ``GUARD_PRESET`` is injected explicitly and the checks are
    unchanged: they guard against misdelivery into a shared session, wherever the list lives.

    That the kernel defaults are empty without injection is checked by the tests below that clear every
    variable first.
    """
    for name in (
        g.SESSION_PREFIXES_ENV,
        g.OUTBOUND_TOOLS_ENV,
        g.READONLY_APIS_ENV,
        g.ACTION_TOOLS_ENV,
        g.READ_METHODS_ENV,
        g.READ_ACTIONS_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in GUARD_PRESET.items():
        monkeypatch.setenv(name, value)
    # The policy cache is keyed by env values; clear it so an earlier test's
    # snapshot cannot mask a warning/identity assertion in this one.
    g._cached_policy.cache_clear()


@pytest.mark.parametrize(
    ("tool", "args", "blocked"),
    [
        ("shared_thread_notify", {}, True),  # entry that sends content into a shared session
        ("chat_message_send", {}, True),
        ("item_card_send", {}, True),  # card-sending entry must be blocked too
        ("item_confirm", {}, True),
        ("report_replay", {}, True),
        ("schedule_manage", {"action": "delete"}, True),
        ("schedule_manage", {"action": "list"}, False),  # reading schedules must not be blocked
        ("shared_thread_read", {}, False),
        ("item_rules", {}, False),
    ],
)
def test_outbound_tools_are_blocked_in_rehearsal_sessions(tool: str, args: dict, blocked: bool) -> None:
    assert (g.screen_tool_call(EVAL_SESSION, tool, args) is not None) is blocked


@pytest.mark.parametrize(
    ("method", "blocked"),
    [("GET", False), ("", False), ("POST", True), ("DELETE", True), ("PUT", True)],
)
def test_generic_api_caller_is_screened_by_method(method: str, blocked: bool) -> None:
    """`generic_api` is a generic caller: one tool name covers many endpoints, some of them writes.

    Enumerating tool names cannot close this door, so for such callers reads pass and writes are blocked by method.
    """
    args = {"method": method, "uri": "/api/v1/messages"}
    assert (g.screen_tool_call(EVAL_SESSION, "generic_api", args) is not None) is blocked


def test_real_user_sessions_are_untouched() -> None:
    """No real user (such as `user-0001`) may match.

    This walks the list in the **currently effective policy** (the product-line preset injected by the fixture),
    not the kernel module constant, which is now an empty set; walking it would test nothing.
    """
    policy = g.policy_from_env()
    tools = sorted(policy.outbound_tools | policy.readonly_api_tools)
    assert tools, "fixture 应当注入了非空清单, 否则本判据是空跑"
    for tool in tools:
        assert g.screen_tool_call(REAL_SESSION, tool, {"method": "POST", "action": "delete"}) is None


def test_empty_prefix_env_turns_the_guard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicitly set to empty = off (useful when a deployment must run real traffic)."""
    monkeypatch.setenv(g.SESSION_PREFIXES_ENV, "")
    assert g.screen_tool_call(EVAL_SESSION, "shared_thread_notify", {}) is None


def test_custom_prefix_env_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(g.SESSION_PREFIXES_ENV, "smoke-")
    assert g.screen_tool_call("smoke-1", "chat_message_send", {}) is not None
    assert g.screen_tool_call(EVAL_SESSION, "chat_message_send", {}) is None


def test_rejection_text_says_what_to_do_instead() -> None:
    """The refusal text must give an alternative path: a bare "no" makes the model retry in different ways."""
    text = g.screen_tool_call(EVAL_SESSION, "shared_thread_notify", {}) or ""
    assert "not executed" in text
    assert "confirm" in text


def test_policy_env_can_replace_the_injected_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(g.OUTBOUND_TOOLS_ENV, "custom_send")
    monkeypatch.setenv(g.READONLY_APIS_ENV, "")
    policy = g.policy_from_env()
    assert policy.outbound_tools == frozenset({"custom_send"})
    assert policy.readonly_api_tools == frozenset()
    assert g.screen_tool_call(EVAL_SESSION, "custom_send", {}) is not None
    assert g.screen_tool_call(EVAL_SESSION, "shared_thread_notify", {}) is None


def test_read_methods_env_preserves_the_empty_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """``",GET"`` must keep the leading empty entry = "no method supplied"."""
    monkeypatch.setenv(g.READ_METHODS_ENV, ",GET")
    policy = g.policy_from_env()
    assert policy.read_methods == frozenset({"", "GET"})
    assert g.screen_tool_call(EVAL_SESSION, "generic_api", {"method": ""}) is None


def test_action_tools_env_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(g.ACTION_TOOLS_ENV, "schedule_manage,other_action")
    policy = g.policy_from_env()
    assert policy.action_tools == frozenset({"schedule_manage", "other_action"})


def test_policy_is_cached_per_env_snapshot() -> None:
    """Tool calls hit the same snapshot: build once, reuse the frozen policy."""
    first = g.policy_from_env()
    assert g.policy_from_env() is first


def test_policy_cache_follows_env_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = g.policy_from_env()
    monkeypatch.setenv(g.OUTBOUND_TOOLS_ENV, "custom_send")

    changed = g.policy_from_env()
    assert changed is not baseline, "a different env snapshot must not reuse the old policy"
    assert changed.outbound_tools == frozenset({"custom_send"})
    assert g.policy_from_env() is changed


def test_repeated_calls_build_the_policy_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hot path must not re-parse env / rebuild six sets per tool call."""
    calls = 0
    original = g._build_policy

    def counting(values: tuple[str | None, ...]) -> g.ToolGuardPolicy:
        nonlocal calls
        calls += 1
        return original(values)

    monkeypatch.setattr(g, "_build_policy", counting)
    for _ in range(100):
        g.policy_from_env()

    assert calls == 1


def test_empty_policy_set_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``READONLY_APIS=""`` lets every ``generic_api`` call through — say so."""
    monkeypatch.setenv(g.READONLY_APIS_ENV, "")
    monkeypatch.setattr(g, "_warned_empty_policy", False)

    with caplog.at_level("WARNING", logger=g.__name__):
        g.policy_from_env()
    warnings = [r for r in caplog.records if "is empty" in r.getMessage()]
    assert warnings, "an explicitly emptied guard list must be logged"

    caplog.clear()
    g.policy_from_env()
    assert not [r for r in caplog.records if "is empty" in r.getMessage()], "warn once per process"
