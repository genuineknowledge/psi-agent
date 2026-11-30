"""examples/a-all-hooks loads through the kernel and every hook runs.

The example's docstring documents the call signatures; this test is what keeps
that documentation true. It loads the pack with ``SystemPrompt.from_workspace``
(the same path a Session uses) and drives each hook the way ``SessionAgent``
does, without starting an AI backend.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from psi_agent.session._compaction import compact_history as kernel_compact_history
from psi_agent.session.conversation import Conversation
from psi_agent.session.system_prompt import SystemPrompt

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "a-all-hooks"


@pytest.fixture()
def pack(tmp_path: Path) -> Path:
    # A copy, so hook-calls.log is written under tmp_path, not into the repository.
    target = tmp_path / "a-all-hooks"
    shutil.copytree(EXAMPLE, target, ignore=shutil.ignore_patterns("__pycache__", "hook-calls.log"))
    return target


def _log(pack: Path) -> list[str]:
    path = pack / "hook-calls.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.anyio
async def test_all_six_hooks_are_found(pack: Path) -> None:
    sp = await SystemPrompt.from_workspace(pack, "s1")
    # A hook the loader did not find stays at its no-op default.
    assert sp._builder is not SystemPrompt._default_builder
    assert sp._checker is not SystemPrompt._default_checker
    assert sp._before_turn is not SystemPrompt._default_before_turn
    assert sp._after_turn is not SystemPrompt._default_after_turn
    assert sp._turn_context_fn is not None
    assert sp.compaction_fn is not None
    assert sp.tool_permission is not None
    assert await sp.tool_permission("echo", {"text": "rm -rf /"}) == "deny"
    assert await sp.tool_permission("echo", {"text": "hi"}) is None


@pytest.mark.anyio
async def test_hooks_run_in_turn_order_and_leave_their_markers(pack: Path) -> None:
    sp = await SystemPrompt.from_workspace(pack, "s1")
    conversation = Conversation()
    user: dict[str, Any] = {"role": "user", "content": "hello"}

    # Turn 1: before_turn, then the prompt is built (empty history).
    user |= await sp.run_before_turn(user)
    assert user["a_all_hooks_seen"] is True
    await sp.ensure(conversation, user)
    prompt = conversation.messages[0]["content"]
    assert prompt.startswith("[a-all-hooks prompt]")
    assert str(pack) in prompt, "agent_raw did not reach the builder"
    assert (await sp.turn_context(user)).startswith("[a-all-hooks turn]")
    conversation.messages.append(user)
    await sp.run_after_turn(user, {"role": "assistant", "content": "hi!"})

    # Turn 2: the checker runs and keeps the prompt unless asked to rebuild.
    second = {"role": "user", "content": "again"}
    await sp.ensure(conversation, second)
    assert conversation.messages[0]["content"] == prompt

    assert _log(pack) == ["before_turn", "after_turn 3 chars", "checker"]


@pytest.mark.anyio
async def test_checker_can_trigger_a_rebuild(pack: Path) -> None:
    sp = await SystemPrompt.from_workspace(pack, "s1")
    conversation = Conversation()
    await sp.ensure(conversation, {"role": "user", "content": "hello"})
    conversation.messages.append({"role": "user", "content": "hello"})
    conversation.messages[0]["content"] = "stale"
    await sp.ensure(conversation, {"role": "user", "content": "please rebuild prompt"})
    assert conversation.messages[0]["content"].startswith("[a-all-hooks prompt]")


@pytest.mark.anyio
async def test_compact_history_is_the_kernels_summarizer(pack: Path) -> None:
    sp = await SystemPrompt.from_workspace(pack, "s1")
    # Loaded by exec, so compare behavior rather than identity: called exactly as
    # SessionAgent calls it, it summarizes like the kernel does.
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(30)]

    async def complete_fn(messages: list[dict[str, Any]]) -> str:
        return "SUMMARY"

    fn = sp.compaction_fn
    assert fn is not None
    assert await fn(history, complete_fn) == await kernel_compact_history(history, complete_fn)


@pytest.mark.anyio
async def test_a_plain_function_hook_is_ignored(pack: Path) -> None:
    # Reverse control for "each must be async def": the same builder as a plain
    # function is not picked up, and the default (empty) prompt is used.
    system = pack / "systems" / "system.py"
    text = system.read_text(encoding="utf-8")
    system.write_text(text.replace("async def system_prompt_builder", "def system_prompt_builder"), encoding="utf-8")
    sp = await SystemPrompt.from_workspace(pack, "s1")
    assert sp._builder is SystemPrompt._default_builder


@pytest.mark.anyio
async def test_short_history_is_left_alone(pack: Path) -> None:
    # "" means "do not compact"; a marker on it would make the agent drop the history.
    sp = await SystemPrompt.from_workspace(pack, "s1")

    async def complete_fn(messages: list[dict[str, Any]]) -> str:
        raise AssertionError("must not be called for a short history")

    fn = sp.compaction_fn
    assert fn is not None
    assert await fn([{"role": "user", "content": "hi"}], complete_fn) == ""
