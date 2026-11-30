"""The next interactive turn carries a one-time reminder about uncertain effects.

A turn that leaves an ``uncertain`` effect (here ``browser_call``, an EXTERNAL tool)
opens a window.  The next interactive chat turn sends the reminder inside its model
request, and closes the window by writing ``receipt_delivered`` on its own user row,
but only on the normal ``stop`` branch.  The reminder text itself is request-local and
must never reach the JSONL.
"""

from __future__ import annotations

import json
import socket as _s
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from aiohttp import web

from psi_agent.session import live_agent
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.effect_reminder import pending_reminder
from psi_agent.session.event_protocol import MATCH_ALL
from psi_agent.session.history_display import (
    RECEIPT_DELIVERED_KEY,
    RETRY_DRAFT_KEY,
    TURN_EFFECTS_KEY,
    TURN_STOPPED_KEY,
)
from psi_agent.session.protocol import AgentError, AgentStopCause
from psi_agent.session.schedule_registry import FIRE_PROMPT
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry
from psi_agent.session.trigger_registry import Trigger, TriggerEntry, TriggerRegistry

_HEADER = "[Unconfirmed actions from earlier turns]"
_HANG = "hang"


def _frame(delta: dict[str, Any], finish_reason: str | None) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _tool_calls_response(name: str = "browser_call", args: dict[str, Any] | None = None) -> dict[str, Any]:
    call = {
        "index": 0,
        "id": "call_0",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {"tool": "send"})},
    }
    return _frame({"tool_calls": [call]}, "tool_calls")


def _multi_tool_calls_response(calls: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    deltas = [
        {
            "index": index,
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for index, (name, args) in enumerate(calls)
    ]
    return _frame({"tool_calls": deltas}, "tool_calls")


def _error_response() -> dict[str, Any]:
    return _frame({}, "error")


def _stop(content: str = "好的") -> dict[str, Any]:
    return _frame({"content": content}, "stop")


def _compaction_signal() -> dict[str, Any]:
    return {
        "id": "compaction",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "compaction_needed"}],
        "psi_compaction": {"needed": True, "prompt_tokens": 50000, "threshold": 10000},
    }


@asynccontextmanager
async def _mock_ai(responses: list[Any]) -> AsyncIterator[tuple[str, list[dict[str, Any]]]]:
    """A mock AI that records every request body and answers by request index."""
    bodies: list[dict[str, Any]] = []
    shutdown = anyio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        index = min(len(bodies) - 1, len(responses) - 1)
        reply = responses[index]
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if reply == _HANG:
            await shutdown.wait()
            return response
        for frame in reply if isinstance(reply, list) else [reply]:
            await response.write(f"data: {json.dumps(frame)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()
    try:
        await anyio.sleep(0.05)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}", bodies
    finally:
        shutdown.set()
        await runner.cleanup()


def _registry() -> ToolRegistry:
    async def browser_call(tool: str = "", args_json: str = "") -> str:
        return json.dumps({"ok": True})

    async def write(file_path: str = "", content: str = "") -> str:
        return json.dumps({"ok": True, "path": file_path})

    funcs = {"browser_call": browser_call, "write": write}
    tools = {name: ToolFunction.from_callable(fn) for name, fn in funcs.items()}
    return ToolRegistry(files={"__test__": FileEntry(file_hash="", tools=tools, funcs=funcs)})


async def _history_path(appdata: Path) -> Path:
    await anyio.Path(appdata / "histories").mkdir(parents=True, exist_ok=True)
    return appdata / "histories" / "s.jsonl"


async def _agent_for(
    appdata: Path,
    base_url: str,
    *,
    system_prompt: SystemPrompt | None = None,
    trigger_registry: TriggerRegistry | None = None,
) -> SessionAgent:
    kwargs: dict[str, Any] = {}
    if system_prompt is not None:
        kwargs["system_prompt"] = system_prompt
    if trigger_registry is not None:
        kwargs["trigger_registry"] = trigger_registry
    return SessionAgent(
        ai_client=AiClient(base_url),
        tool_registry=_registry(),
        conversation=Conversation(path=await _history_path(appdata)),
        appdata_root=str(appdata),
        **kwargs,
    )


async def _turn(agent: SessionAgent, content: str = "继续", **kwargs: Any) -> None:
    async for _chunk in agent.run({"role": "user", "content": content}, **kwargs):
        pass


async def _failing_first_turn(agent: SessionAgent) -> None:
    with pytest.raises(AgentError):
        await _turn(agent, "发出去")


async def _history_text(appdata: Path) -> str:
    return await anyio.Path(appdata / "histories" / "s.jsonl").read_text(encoding="utf-8")


async def _rows(appdata: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (await _history_text(appdata)).splitlines() if line.strip()]


async def _user_rows(appdata: Path) -> list[dict[str, Any]]:
    return [row for row in await _rows(appdata) if row.get("role") == "user"]


def _current_user_content(body: dict[str, Any]) -> str:
    users = [m for m in body["messages"] if m.get("role") == "user"]
    content = users[-1]["content"]
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


@pytest.mark.anyio
async def test_failed_turn_then_chat_turn_carries_the_reminder(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "再发一次")

    assert _HEADER not in _current_user_content(bodies[0])
    assert _HEADER in _current_user_content(bodies[2])
    assert "再发一次" in _current_user_content(bodies[2])
    users = await _user_rows(appdata)
    assert RECEIPT_DELIVERED_KEY not in users[0]
    assert len(users[1][RECEIPT_DELIVERED_KEY]) == 1
    assert _HEADER not in await _history_text(appdata)
    assert all(_HEADER not in str(m.get("content")) for m in agent._conversation.messages)


@pytest.mark.anyio
async def test_reminder_is_sent_once(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "第二回合")
        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[2])
    assert _HEADER not in _current_user_content(bodies[3])
    assert all(_HEADER not in json.dumps(m, ensure_ascii=False) for m in bodies[3]["messages"][:-1])


@pytest.mark.anyio
async def test_schedule_and_event_turns_neither_carry_nor_close(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "定时任务触发", response_kind="schedule.silent")
        assert _HEADER not in _current_user_content(bodies[2])
        assert all(RECEIPT_DELIVERED_KEY not in row for row in (await _user_rows(appdata)))

        await _turn(agent, "用户的下一句")

    assert _HEADER in _current_user_content(bodies[3])


@pytest.mark.anyio
async def test_success_without_assistant_row_still_closes(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    reasoning_only = _frame({"reasoning": "想一想"}, "stop")
    async with _mock_ai([_tool_calls_response(), _error_response(), reasoning_only, _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "第二回合")
        assert (await _rows(appdata))[-1]["role"] == "user", "fixture must leave no assistant row"
        await _turn(agent, "第三回合")

    assert RECEIPT_DELIVERED_KEY in (await _user_rows(appdata))[1]
    assert _HEADER in _current_user_content(bodies[2])
    assert _HEADER not in _current_user_content(bodies[3])


@pytest.mark.anyio
async def test_incomplete_turn_does_not_close(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    truncated = _frame({"content": "写到一半"}, "length")
    async with _mock_ai([_tool_calls_response(), _error_response(), truncated, _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "第二回合")
        assert all(RECEIPT_DELIVERED_KEY not in row for row in (await _user_rows(appdata)))
        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[2])
    assert _HEADER in _current_user_content(bodies[3])


@pytest.mark.anyio
async def test_cancelled_turn_does_not_close(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _HANG, _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        with anyio.move_on_after(0.5):
            await _turn(agent, "第二回合")
        assert all(RECEIPT_DELIVERED_KEY not in row for row in (await _user_rows(appdata)))
        assert all(RECEIPT_DELIVERED_KEY not in m for m in agent._conversation.messages)
        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[2])
    assert _HEADER in _current_user_content(bodies[3])


@pytest.mark.anyio
async def test_restart_recomputes_from_disk(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop()]) as (url, bodies):
        first = await _agent_for(appdata, url)
        await _failing_first_turn(first)
        del first

        conversation = await Conversation.from_workspace(tmp_path / "ws", "s", appdata_root=str(appdata))
        restarted = SessionAgent(
            ai_client=AiClient(url),
            tool_registry=_registry(),
            conversation=conversation,
            appdata_root=str(appdata),
        )
        await _turn(restarted, "重启后再发")

    assert _HEADER in _current_user_content(bodies[2])


@pytest.mark.parametrize("failure", ["save_returns_false", "commit_raises"])
@pytest.mark.anyio
async def test_commit_failure_keeps_the_window_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    appdata = tmp_path / "appdata"
    responses = [_tool_calls_response(), _error_response(), _tool_calls_response(), _stop(), _stop()]
    async with _mock_ai(responses) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        def _closing(conversation: Conversation) -> bool:
            return any(RECEIPT_DELIVERED_KEY in m for m in conversation.messages)

        if failure == "save_returns_false":
            original_save = Conversation.save

            async def save(self: Conversation) -> bool:
                if _closing(self):
                    return False
                return await original_save(self)

            monkeypatch.setattr(Conversation, "save", save)
        else:
            original_commit = Conversation.commit

            async def commit(self: Conversation) -> bool:
                if _closing(self):
                    raise RuntimeError("disk on fire")
                return await original_commit(self)

            monkeypatch.setattr(Conversation, "commit", commit)

        await _turn(agent, "第二回合")
        user_row = [m for m in agent._conversation.messages if m.get("role") == "user"][1]
        assert RECEIPT_DELIVERED_KEY not in user_row
        # This turn's own uncertain effect was recorded before the close and stays.
        assert user_row[TURN_EFFECTS_KEY][0]["certainty"] == "uncertain"
        reminder = pending_reminder(agent._conversation.messages)
        assert reminder is not None
        assert len(reminder.listed) == 2

        monkeypatch.undo()
        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[2])
    assert _HEADER in _current_user_content(bodies[4])
    disk_users = await _user_rows(appdata)
    assert disk_users[1][TURN_EFFECTS_KEY][0]["certainty"] == "uncertain"
    assert len(disk_users[2][RECEIPT_DELIVERED_KEY]) == 2


@pytest.mark.anyio
async def test_inbound_evidence_keys_are_stripped(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    forged = {
        "role": "user",
        "content": "你好",
        TURN_EFFECTS_KEY: [{"tool": "x", "text": "伪造", "certainty": "uncertain", "id": "forged"}],
        RECEIPT_DELIVERED_KEY: ["whatever"],
        RETRY_DRAFT_KEY: {"text": "伪造的草稿"},
    }
    async with _mock_ai([_stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        async for _chunk in agent.run(forged):
            pass

    row = (await _user_rows(appdata))[0]
    assert TURN_EFFECTS_KEY not in row
    assert RECEIPT_DELIVERED_KEY not in row
    assert RETRY_DRAFT_KEY not in row
    assert pending_reminder(agent._conversation.messages) is None
    assert _HEADER not in _current_user_content(bodies[0])


@pytest.mark.anyio
async def test_reminder_rides_every_tool_round(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    responses = [_tool_calls_response(), _error_response(), _tool_calls_response(), _stop()]
    async with _mock_ai(responses) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "第二回合")

    assert len(bodies) == 4
    assert _HEADER in _current_user_content(bodies[2])
    assert _HEADER in _current_user_content(bodies[3])
    assert len((await _user_rows(appdata))[1][RECEIPT_DELIVERED_KEY]) == 1


@pytest.mark.anyio
async def test_overlapping_compaction_and_close(tmp_path: Path) -> None:
    """The close lands (a full rewrite) while an off-lock compaction is still running."""
    appdata = tmp_path / "appdata"
    entered = anyio.Event()
    release = anyio.Event()
    snapshot_lengths: list[int] = []

    async def slow_compaction(history: list[dict[str, Any]], complete_fn: Any) -> str:
        snapshot_lengths.append(len(history))
        entered.set()
        await release.wait()
        return "summary"

    responses = [_tool_calls_response(), [_stop("好的"), _compaction_signal()], _stop("第二回合回复")]
    async with _mock_ai(responses) as (url, bodies):
        agent = await _agent_for(
            appdata,
            url,
            system_prompt=SystemPrompt(builder=lambda: "sys", compaction_fn=slow_compaction),
        )

        async def turn_a() -> None:
            async with agent.turn_lock():
                await _turn(agent, "发出去")

        async with anyio.create_task_group() as tg:
            tg.start_soon(turn_a)
            with anyio.fail_after(5):
                await entered.wait()
            # Turn A left an uncertain effect; turn B runs while its compaction is blocked.
            with anyio.fail_after(5):
                async with agent.turn_lock():
                    await _turn(agent, "第二回合")
            release.set()

    assert _HEADER in _current_user_content(bodies[2])
    rows = await _rows(appdata)
    compacted = [row for row in rows if row.get("role") == "compacted"]
    assert len(compacted) == 1
    assert compacted[0]["covers"] == snapshot_lengths[0]
    assert len(rows) > compacted[0]["covers"]
    assert len((await _user_rows(appdata))[1][RECEIPT_DELIVERED_KEY]) == 1
    assert rows == agent._conversation.messages


@pytest.mark.anyio
async def test_cloud_path_without_forwarding_confirmation_does_not_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cloud path sends no reminder until the forwarder is confirmed (default off).

    Closing the window for a reminder that never reached the model would lose it, so
    the turn must neither carry nor close it; the window stays open for later.
    """
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        monkeypatch.setattr(AiClient, "is_cloud_forwarder", property(lambda self: True))
        await _turn(agent, "云端回合")
        assert "reminder" not in bodies[2].get("psi_input", {})
        assert all(RECEIPT_DELIVERED_KEY not in row for row in (await _user_rows(appdata)))

        monkeypatch.undo()
        await _turn(agent, "回到普通路径")

    assert _HEADER in _current_user_content(bodies[3])


# -- delivery marker, open-turn effects, event and resume turns -------------------------


@pytest.mark.anyio
async def test_user_stop_during_the_close_commit_does_not_leave_a_delivery_marker(tmp_path: Path) -> None:
    """Stop lands while the close commit is blocked: the window must stay open.

    ``request_stop`` cancels the driving task directly, which can interrupt the commit
    inside the shield's caller.  The row was already annotated; if the marker survived,
    ``_close_stopped_turn`` would re-annotate that same row and persist it into a
    USER_STOPPED turn, closing a window for a reminder the turn never completed.
    """
    appdata = tmp_path / "appdata"
    commit_entered = anyio.Event()
    release = anyio.Event()
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        original_commit = Conversation.commit

        async def blocking_commit(self: Conversation) -> bool:
            if any(RECEIPT_DELIVERED_KEY in m for m in self.messages):
                commit_entered.set()
                await release.wait()
            return await original_commit(self)

        outcome: dict[str, Any] = {}

        async def drive() -> None:
            run = agent.run_streamed({"role": "user", "content": "第二回合"})
            agent._begin_stoppable_turn()
            async for _chunk in run:
                pass
            outcome["result"] = run.result

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Conversation, "commit", blocking_commit)
            async with anyio.create_task_group() as tg:
                tg.start_soon(drive)
                with anyio.fail_after(5):
                    await commit_entered.wait()
                assert agent.request_stop() is True
                release.set()

        result = outcome["result"]
        assert result is not None and result.stop_cause is AgentStopCause.USER_STOPPED
        stopped_user = (await _user_rows(appdata))[1]
        assert stopped_user[TURN_STOPPED_KEY]
        assert RECEIPT_DELIVERED_KEY not in stopped_user
        assert RECEIPT_DELIVERED_KEY not in agent._conversation.messages[2]

        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[-1])


@pytest.mark.anyio
async def test_new_effects_and_the_delivery_marker_share_one_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn's own uncertain effect and ``receipt_delivered`` go out in one rewrite."""
    appdata = tmp_path / "appdata"
    responses = [_tool_calls_response(), _error_response(), _tool_calls_response(), _stop()]
    async with _mock_ai(responses) as (url, _bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        original_commit = Conversation.commit
        evidence_commits: list[tuple[bool, bool]] = []

        async def counting_commit(self: Conversation) -> bool:
            if len(self.messages) > 2 and self.messages[-1].get("role") != "user":
                user = [m for m in self.messages if m.get("role") == "user"][1]
                if TURN_EFFECTS_KEY in user or RECEIPT_DELIVERED_KEY in user:
                    evidence_commits.append((TURN_EFFECTS_KEY in user, RECEIPT_DELIVERED_KEY in user))
            return await original_commit(self)

        monkeypatch.setattr(Conversation, "commit", counting_commit)
        await _turn(agent, "第二回合")

    assert evidence_commits == [(True, True)], f"expected one commit with both annotations, got {evidence_commits}"
    user = (await _user_rows(appdata))[1]
    assert user[TURN_EFFECTS_KEY][0]["certainty"] == "uncertain"
    assert len(user[RECEIPT_DELIVERED_KEY]) == 1


@pytest.mark.anyio
async def test_failed_shared_commit_restores_only_the_delivery_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appdata = tmp_path / "appdata"
    responses = [_tool_calls_response(), _error_response(), _tool_calls_response(), _stop(), _stop()]
    async with _mock_ai(responses) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        original_save = Conversation.save

        async def failing_save(self: Conversation) -> bool:
            users = [m for m in self.messages if m.get("role") == "user"]
            if len(users) > 1 and RECEIPT_DELIVERED_KEY in users[1]:
                return False
            return await original_save(self)

        monkeypatch.setattr(Conversation, "save", failing_save)
        await _turn(agent, "第二回合")
        user = [m for m in agent._conversation.messages if m.get("role") == "user"][1]
        assert RECEIPT_DELIVERED_KEY not in user
        assert user[TURN_EFFECTS_KEY][0]["certainty"] == "uncertain"
        monkeypatch.undo()
        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[-1])
    disk_user = (await _user_rows(appdata))[1]
    assert disk_user[TURN_EFFECTS_KEY][0]["certainty"] == "uncertain"


@pytest.mark.anyio
async def test_confirmed_effects_of_open_turns_reach_the_model_in_their_own_section(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    first_turn = _multi_tool_calls_response(
        [("write", {"file_path": "/tmp/x.md", "content": "c"}), ("browser_call", {})]
    )
    async with _mock_ai([first_turn, _error_response(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        await _turn(agent, "再发一次")

    sent = _current_user_content(bodies[2])
    unknown_part, confirmed_part = sent.split("[Confirmed actions from the same turns]")
    assert "browser_call" in unknown_part
    assert "write (local, confirmed)" in confirmed_part
    # Only the uncertain effect is closed; the confirmed one has no id to close.
    assert len((await _user_rows(appdata))[1][RECEIPT_DELIVERED_KEY]) == 1


@pytest.mark.anyio
async def test_event_turn_neither_carries_nor_closes(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    trigger = Trigger(
        name="t", event="ping", filter=dict(MATCH_ALL), source="test", task_content="事件触发", fire=FIRE_PROMPT
    )
    registry = TriggerRegistry(files={"t": TriggerEntry(file_hash="", trigger=trigger)})
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url, trigger_registry=registry)
        await _failing_first_turn(agent)

        envelope = {"source": "test", "event": "ping", "payload": {}}

        class _Request:
            async def json(self) -> dict[str, Any]:
                return envelope

        response = await agent.handle_event(cast(Any, _Request()))
        assert json.loads(response.text or "{}")["fired"] == ["t"]
        assert _HEADER not in _current_user_content(bodies[2])
        assert all(RECEIPT_DELIVERED_KEY not in row for row in await _user_rows(appdata))

        await _turn(agent, "用户的下一句")

    assert _HEADER in _current_user_content(bodies[3])


@pytest.mark.anyio
async def test_resume_turn_neither_carries_nor_closes(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        with live_agent.register("s", agent):
            assert await live_agent.resume_session_turn("s", "授权完成, 请继续") is True
        assert _HEADER not in _current_user_content(bodies[2])
        assert all(RECEIPT_DELIVERED_KEY not in row for row in await _user_rows(appdata))

        await _turn(agent, "用户的下一句")

    assert _HEADER in _current_user_content(bodies[3])


@pytest.mark.anyio
async def test_a_turn_after_compaction_still_gets_the_reminder_and_closes_it(tmp_path: Path) -> None:
    """The window is recomputed from raw rows, so a compaction does not lose or revive it.

    Turn 1 fails with an uncertain effect.  Turn 2 closes it and raises the compaction
    signal, whose summary replaces the wire projection of turn 1.  Turn 3 leaves a new
    uncertain effect; turn 4 must carry exactly that one (not turn 1's, which turn 2
    already closed), and the close lands on turn 4's user row.
    """
    appdata = tmp_path / "appdata"

    async def compaction(history: list[dict[str, Any]], complete_fn: Any) -> str:
        return "summary"

    responses = [
        _tool_calls_response(),
        _error_response(),
        [_stop("好的"), _compaction_signal()],
        _tool_calls_response("browser_call", {"tool": "second"}),
        _error_response(),
        _stop(),
        _stop(),
    ]
    async with _mock_ai(responses) as (url, bodies):
        agent = await _agent_for(
            appdata, url, system_prompt=SystemPrompt(builder=lambda: "sys", compaction_fn=compaction)
        )
        await _failing_first_turn(agent)
        async with agent.turn_lock():
            await _turn(agent, "第二回合")
        assert any(row.get("role") == "compacted" for row in await _rows(appdata))
        await _failing_first_turn(agent)
        assert pending_reminder(agent._conversation.messages) is not None
        await _turn(agent, "第四回合")
        after_close = len(bodies)
        await _turn(agent, "第五回合")

    # Turn 2 carried turn 1's reminder; turn 4 (the first request after the second failure) carries one.
    assert _HEADER in _current_user_content(bodies[2])
    request_of_turn4 = _current_user_content(bodies[5])
    assert _HEADER in request_of_turn4
    assert request_of_turn4.count("1. ") == 1, "only the effect that is still open may be listed"
    assert _HEADER not in _current_user_content(bodies[after_close])
    assert pending_reminder(agent._conversation.messages) is None
    users = await _user_rows(appdata)
    assert RECEIPT_DELIVERED_KEY in users[1] and RECEIPT_DELIVERED_KEY in users[3]


@pytest.mark.anyio
async def test_user_stop_pending_before_the_close_never_annotates_the_row(tmp_path: Path) -> None:
    """A Stop that arrived while the reply was still streaming lands before the close.

    The cancellation is delivered at one of the awaits that precede the close, so the
    stop handler sees an untouched row.  (Reverse control: removing the close's own
    ``sleep(0)`` checkpoint does not change this result, so it is defense in depth; the
    ``finally`` restore, pinned by the previous test, is what carries the guarantee.)
    """
    appdata = tmp_path / "appdata"
    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)

        annotated: list[bool] = []
        original_annotate = Conversation.annotate

        def spying_annotate(self: Conversation, index: int, **fields: Any) -> None:
            if RECEIPT_DELIVERED_KEY in fields:
                annotated.append(True)
            original_annotate(self, index, **fields)

        outcome: dict[str, Any] = {}

        async def drive() -> None:
            run = agent.run_streamed({"role": "user", "content": "第二回合"})
            agent._begin_stoppable_turn()
            async for chunk in run:
                if chunk.content:
                    # The reply is already streamed; the stop lands before the close runs.
                    agent.request_stop()
            outcome["result"] = run.result

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Conversation, "annotate", spying_annotate)
            async with anyio.create_task_group() as tg:
                tg.start_soon(drive)

        result = outcome["result"]
        assert result is not None and result.stop_cause is AgentStopCause.USER_STOPPED
        assert annotated == [], "the close annotated the row although a stop was already pending"
        assert RECEIPT_DELIVERED_KEY not in (await _user_rows(appdata))[1]

        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[-1])
