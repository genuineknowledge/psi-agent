"""On-disk history writes are serialised, even when the task that started one is cancelled.

A user Stop is a native ``Task.cancel()``.  It interrupts the ``await`` on the worker
thread but not the thread, so the abandoned writer keeps going on the shared
``.jsonl.tmp`` while Stop's own cleanup rewrites the same history.  Two writers on one
inode let the stale payload's remaining bytes (or its late rename) land in the live file
after the newer one.

The fix is ordered persistence: every write takes a sequence number on the event loop when
it is called, writes its own temp file, and publishes (rename or append) under one thread
lock only if no later write has already landed.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
from pathlib import Path
from typing import Any

import anyio
import pytest
from anyio import to_thread

from psi_agent.session.conversation import Conversation
from psi_agent.session.history_display import RECEIPT_DELIVERED_KEY, TURN_STOPPED_KEY
from psi_agent.session.protocol import AgentStopCause
from tests.psi_agent.session.test_effect_reminder_turns import (
    _HEADER,
    _agent_for,
    _current_user_content,
    _error_response,
    _failing_first_turn,
    _history_text,
    _mock_ai,
    _stop,
    _tool_calls_response,
    _turn,
    _user_rows,
)

_STALE = "STALE-MARKER-" * 8


def _install_blocking_write(
    monkeypatch: pytest.MonkeyPatch, needle: str, entered: threading.Event, gate: threading.Event
) -> None:
    """Make the *temp-file* write of a payload containing ``needle`` stall half way.

    Patches the sync ``Path.write_bytes`` both the old and the new code run in a worker
    thread, so the stall happens in the real write, with the inode held open.
    """
    real_write = pathlib.Path.write_bytes

    def write_bytes(self: pathlib.Path, data: Any) -> int:
        if (".jsonl." in self.name and self.name.endswith(".tmp")) and needle.encode() in bytes(data):
            raw = bytes(data)
            with self.open("wb") as fh:
                fh.write(raw[: len(raw) // 2])
                fh.flush()
                entered.set()
                gate.wait(10)
                fh.write(raw[len(raw) // 2 :])
            return len(raw)
        return real_write(self, data)

    monkeypatch.setattr(pathlib.Path, "write_bytes", write_bytes)


async def _wait_for(event: threading.Event) -> None:
    """Wait for a *threading* event without blocking the loop (the writer is a worker thread)."""
    with anyio.fail_after(5):
        assert await to_thread.run_sync(event.wait, 5)


@pytest.mark.anyio
async def test_a_cancelled_rewrite_cannot_overwrite_the_newer_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "s.jsonl"
    conv = Conversation(path=path)
    conv.add({"role": "user", "content": "q"})
    assert await conv.commit()

    entered, gate = threading.Event(), threading.Event()
    _install_blocking_write(monkeypatch, "STALE", entered, gate)

    conv.annotate(0, marker=_STALE)
    outcome: dict[str, Any] = {"done": anyio.Event()}

    async def stale_commit() -> None:
        outcome["task"] = asyncio.current_task()
        try:
            await conv.commit()
        except BaseException as exc:
            outcome["exc"] = exc
            raise
        finally:
            outcome["done"].set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(stale_commit)
        await _wait_for(entered)
        # A *native* ``Task.cancel()``, exactly what ``SessionAgent.request_stop`` does.  An
        # anyio cancel scope would not reproduce the race: its shield makes the await wait
        # for the worker thread, so the thread is never abandoned.
        outcome["task"].cancel()
        with anyio.fail_after(5):
            await outcome["done"].wait()

    assert isinstance(outcome["exc"], asyncio.CancelledError), "cancellation must still propagate"

    # Stop cleanup: restore the row and commit again while the first writer is still parked.
    conv.messages[0] = {"role": "user", "content": "q", "marker": "FRESH"}
    conv.mark_history_rewrite()

    async def release_later() -> None:
        await anyio.sleep(0.2)
        gate.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(release_later)
        assert await conv.commit() is True
    await anyio.sleep(0.3)  # let the abandoned worker thread finish whatever it still holds

    text = await anyio.Path(path).read_text(encoding="utf-8")
    assert "STALE" not in text
    assert [json.loads(line) for line in text.splitlines()] == [{"role": "user", "content": "q", "marker": "FRESH"}]


@pytest.mark.anyio
async def test_user_stop_during_the_temp_file_write_leaves_the_newer_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop lands while the close's rewrite is inside the temp-file write (a worker thread).

    ``Task.cancel()`` interrupts the await, not the thread.  Stop's cleanup then rewrites
    the same history; the abandoned writer must not be able to put its payload (the one
    carrying ``receipt_delivered``) into the live JSONL afterwards.
    """
    appdata = tmp_path / "appdata"
    entered, gate = threading.Event(), threading.Event()
    real_write = pathlib.Path.write_bytes

    def write_bytes(self: pathlib.Path, data: Any) -> int:
        raw = bytes(data)
        if (".jsonl." in self.name and self.name.endswith(".tmp")) and RECEIPT_DELIVERED_KEY.encode() in raw:
            with self.open("wb") as fh:
                fh.write(raw[: len(raw) // 2])
                fh.flush()
                entered.set()
                gate.wait(10)
                fh.write(raw[len(raw) // 2 :])
            return len(raw)
        return real_write(self, data)

    async with _mock_ai([_tool_calls_response(), _error_response(), _stop(), _stop()]) as (url, bodies):
        agent = await _agent_for(appdata, url)
        await _failing_first_turn(agent)
        monkeypatch.setattr(pathlib.Path, "write_bytes", write_bytes)
        outcome: dict[str, Any] = {}

        async def drive() -> None:
            run = agent.run_streamed({"role": "user", "content": "第二回合"})
            agent._begin_stoppable_turn()
            async for _chunk in run:
                pass
            outcome["result"] = run.result

        async def stop_when_writing() -> None:
            with anyio.fail_after(5):
                assert await to_thread.run_sync(entered.wait, 5)
            assert agent.request_stop() is True
            await anyio.sleep(0.2)  # Stop's cleanup runs while the first writer is still parked
            gate.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(drive)
            tg.start_soon(stop_when_writing)
        await anyio.sleep(0.3)
        monkeypatch.undo()

        result = outcome["result"]
        assert result is not None and result.stop_cause is AgentStopCause.USER_STOPPED
        text = await _history_text(appdata)
        assert RECEIPT_DELIVERED_KEY not in text, "the abandoned writer's payload reached the live JSONL"
        stopped_user = (await _user_rows(appdata))[1]
        assert stopped_user[TURN_STOPPED_KEY]
        assert [json.loads(line) for line in text.splitlines()] == agent._conversation.messages

        await _turn(agent, "第三回合")

    assert _HEADER in _current_user_content(bodies[-1])
