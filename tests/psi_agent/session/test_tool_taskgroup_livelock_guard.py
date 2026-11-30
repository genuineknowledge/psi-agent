"""Tool task group cancel livelock: from a silent busy spin to one ERROR line carrying a session_id.

The failure pinned here: a long-lived session is locked for a long time, the user sees no response at all, and the
user cannot recover. Call chain (illustrative)::

    background watcher asyncio task
      -> notification callback
        -> resume_session_turn    <- holds turn_lock
          -> session/agent.py   tool task group __aexit__  <- stuck here

A flow cancels the task it is **running in**, and ``contextlib.suppress`` swallows the ``CancelledError``, leaving
a task that was cancelled yet alive. The outer anyio task group's ``__aexit__`` retries delivering the cancel via
``loop.call_soon`` forever: the loop spins at 100% and ``turn_lock`` is never released.

**This lock-up produced no logs and no metrics**; diagnosis needed an external py-spy on the
``_deliver_cancellation`` frame. These tests check that the observability gap is closed.

Why the checks look like this:

- The livelock check must **include the task group layer**. The livelock only appears when cancel delivery meets
  a task group's exit wait; awaiting a self-targeted cancel directly **does not** livelock (the child returns and
  the group exits normally). Without that layer it is never reproduced.
- Log assertions attach their own ``logger.add`` sink and record the level: loguru does not feed stdlib logging,
  so ``caplog`` captures nothing and negative tests would pass vacuously.
- Positive tests alone are not enough: a guard degraded to "never cancel" would pass them, so
  ``test_a_normal_cross_task_cancellation_still_takes_effect`` is the counterexample.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket as _s
import threading
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from loguru import logger

from psi_agent.session import agent as agent_module
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.protocol import AgentError
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

# Timeout cap for the test itself. Far above the detection threshold (tests lower it to sub-second) and far below
# pytest's outer timeout. Under the livelock ``fail_after`` **cannot fire** (the busy spin keeps the loop from
# reaching the timeout callback), so pytest is killed by the outer timeout with exit code 143, which is itself the
# livelock verdict.
_FAIL_AFTER_SECONDS = 20.0


def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _tool_call_chunk(tool_name: str, arguments: str = "{}") -> bytes:
    return _sse(
        {
            "id": "mock",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": tool_name, "arguments": arguments},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )


def _stop_chunk(content: str = "done") -> bytes:
    return _sse(
        {
            "id": "mock",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test",
            "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
        }
    )


class _MockAI:
    """A fake AI that asks for one tool, then wraps up."""

    def __init__(self) -> None:
        self._runner: web.AppRunner | None = None

    async def start(self, tool_name: str) -> str:
        count = 0

        async def handler(request: web.Request) -> web.StreamResponse:
            nonlocal count
            count += 1
            resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(_tool_call_chunk(tool_name) if count == 1 else _stop_chunk())
            await resp.write(b"data: [DONE]\n\n")
            return resp

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        await web.SockSite(self._runner, sock).start()
        return f"http://127.0.0.1:{sock.getsockname()[1]}"

    async def cleanup(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


async def _run_turn(tmp_path: Path, *, session_id: str, tool_name: str, func: Any) -> list[Any]:
    """Run a full turn in which the model asks for one tool; return the chunks."""
    server = _MockAI()
    ai_socket = await server.start(tool_name)
    tool = ToolFunction.from_callable(func)
    try:
        agent = SessionAgent(
            ai_client=AiClient(ai_socket),
            tool_registry=ToolRegistry(files={"t": FileEntry("", {tool_name: tool}, {tool_name: func})}),
            conversation=Conversation(path=tmp_path / f"{session_id}.jsonl"),
        )
        return [chunk async for chunk in agent.run({"role": "user", "content": "call a tool"})]
    finally:
        await server.cleanup()


def _in_a_disposable_loop(coro_factory: Any, *, seconds: float) -> list[str]:
    """Run once in **its own** event loop and throw the loop away afterwards.

    It cannot run in pytest's loop: detection only **lets go without waiting**, and the task that absorbed the
    cancel keeps spinning in place, which cannot be undone in-process (cancelling it or the child tasks waiting
    on it does not help). Left in pytest's shared runner loop it would keep the whole pytest process from
    finishing: the test PASSes and the process hangs until killed by the outer timeout.

    The spin does stop once the loop is closed, so a throwaway loop is both what lets the test finish and a
    record of that fact.

    Returns the collected ERROR log lines. The sink is attached in this thread, but loguru's logger is
    process-wide, so the main thread can read them.
    """
    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="ERROR")
    failure: list[BaseException] = []

    def worker() -> None:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(asyncio.wait_for(coro_factory(), timeout=seconds))
        except BaseException as exc:  # carried back to the main thread as is, for assertions
            failure.append(exc)
        finally:
            # No shutdown_asyncgens and no waiting for pending tasks: the spinning task cannot be awaited,
            # and waiting for it
            # would move the hang described above to here. ``close()`` is what stops it.
            loop.close()

    thread = threading.Thread(target=worker, name="livelock-probe", daemon=True)
    thread.start()
    # A bit wider than the timeout inside the loop: exceeding it means even letting go was not achieved.
    thread.join(timeout=seconds + 15.0)
    logger.remove(sink_id)
    assert not thread.is_alive(), "探测线程收不了尾: 说明回合没能从活锁里脱身"
    # The ``asyncio.wait_for`` timeout is the livelock verdict itself: under a spin it cannot fire, so the thread
    # timeout trips and the assertion above fails first.
    assert not isinstance(failure[0] if failure else None, TimeoutError), "回合卡在活锁里没有返回"
    return messages


@pytest.mark.anyio
async def test_a_tool_that_cancels_its_own_task_and_swallows_it_is_reported_not_spun_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real failing shape: a tool inside a task group child task cancels the task **it runs in** and suppresses it.

    ``asyncio.current_task()`` cannot detect this shape: the tool runs in a **child task** of the task group, so the
    current task is not the cancelled one, and checks written at the call site by intuition do nothing. No
    product-line code is imported: the self-targeting tool is built in place so the kernel check does not depend
    on the capability pack.
    """
    # The threshold is lowered to sub-second so the test need not wait 30 seconds. It is a module constant rather
    # than a new config field: runtime has no need to tune it, only the test does.
    monkeypatch.setattr(agent_module, "TOOL_BATCH_LIVELOCK_SECONDS", 0.5)

    async def self_cancelling_tool() -> str:
        """Cancel the task it runs in and swallow the CancelledError (the shape in forget_and_wait)."""
        me = asyncio.current_task()
        assert me is not None

        # Key point: the cancel **happens in a child task** and targets the task the current flow runs in.
        # In the real shape this layer is the cleanup wait started by forget_and_wait.
        async def cancel_the_flow_we_are_in() -> None:
            me.cancel()
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                async with asyncio.timeout(1.0):
                    await me

        async with anyio.create_task_group() as inner:
            inner.start_soon(cancel_the_flow_we_are_in)
        return "unreachable"

    async def turn() -> None:
        # The turn ends with ``AgentError``: an explicit error, not an endless wait.
        with pytest.raises(AgentError, match="stalled"):
            await _run_turn(
                tmp_path,
                session_id="stuck-session",
                tool_name="self_cancelling_tool",
                func=self_cancelling_tool,
            )

    messages = _in_a_disposable_loop(turn, seconds=_FAIL_AFTER_SECONDS)

    livelock_lines = [m for m in messages if "livelock" in m.lower()]
    assert livelock_lines, f"活锁没被记下来, 只有: {messages}"
    line = livelock_lines[0]
    # session_id: many sessions run in one process, and without it the log line points at no one.
    assert "stuck-session" in line, line
    # the name of the stuck tool: the entry point for the next step of the investigation
    assert "self_cancelling_tool" in line, line
    # the "suspected self-targeted cancel" verdict: turns "stuck" into an actionable conclusion
    assert "self-cancel" in line.lower(), line


@pytest.mark.anyio
async def test_a_normal_cross_task_cancellation_still_takes_effect(tmp_path: Path) -> None:
    """Counterexample: the guard must not degrade to "never cancel".

    Without it, an implementation that cancels nothing would pass the test above. Here **another** task is
    cancelled: ordinary cross-task cancellation must still take effect.
    """
    outcome: list[str] = []

    async def victim() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    async def cancelling_tool() -> str:
        """Start another task and cancel it: the normal path, unrelated to self-targeted cancel."""
        task = asyncio.ensure_future(victim())
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return "victim cancelled"

    with anyio.fail_after(_FAIL_AFTER_SECONDS):
        chunks = await _run_turn(
            tmp_path,
            session_id="healthy-session",
            tool_name="cancelling_tool",
            func=cancelling_tool,
        )

    assert outcome == ["cancelled"], outcome
    # The turn ends normally: the tool result is in history and the model's wrap-up reply came out.
    assert any("victim cancelled" in (c.reasoning or "") for c in chunks), chunks
    assert any("done" in (c.content or "") for c in chunks), chunks


@pytest.mark.anyio
async def test_a_merely_slow_tool_keeps_its_turn_and_is_not_called_a_livelock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second counterexample: exceeding the threshold **alone** must not end the turn.

    Without it, an implementation that flips the table on timeout would pass the livelock test, at the cost of
    taking the turn away from any tool that really runs long. Check: the tool sleeps past the threshold (0.3s
    threshold / 1.2s sleep), the turn must still get its result, and no livelock ERROR is logged; instead a
    WARNING says "slow, not livelocked".

    What separates the two is the cancel delivery count: the livelocked task's ``cancelling()`` keeps climbing,
    while a slow tool stuck in ``sleep(3600)`` stays at 0.
    """
    monkeypatch.setattr(agent_module, "TOOL_BATCH_LIVELOCK_SECONDS", 0.3)
    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])),
        level="WARNING",
    )

    async def slow_tool() -> str:
        """Runs longer than the threshold, with no self-targeted cancel."""
        await asyncio.sleep(1.2)
        return "slow but fine"

    try:
        with anyio.fail_after(_FAIL_AFTER_SECONDS):
            chunks = await _run_turn(
                tmp_path,
                session_id="slow-session",
                tool_name="slow_tool",
                func=slow_tool,
            )
    finally:
        logger.remove(sink_id)

    # The turn was not taken away: the tool result still came back.
    assert any("slow but fine" in (c.reasoning or "") for c in chunks), chunks
    assert not [m for _lvl, m in records if "livelock in session" in m], records
    slow_lines = [m for lvl, m in records if lvl == "WARNING" and "slow tool rather than a livelock" in m]
    assert slow_lines, f"慢工具该留一条 WARNING 说明还在等, 实得: {records}"
    assert "slow-session" in slow_lines[0], slow_lines[0]
    assert "slow_tool" in slow_lines[0], slow_lines[0]


@pytest.mark.anyio
async def test_an_error_out_of_the_tool_batch_still_propagates(tmp_path: Path) -> None:
    """Third counterexample: the detection layer must not **swallow** exceptions the task group raises itself.

    Mutation check: deleting ``await task`` (the equivalent of "detach on the normal path too") left
    the three checks above green, so none of them watched for the exception still propagating. The path is real:
    ``screen_tool_call`` sits **outside** each tool's ``except Exception``, so what it raises goes through the
    task group. Without this assertion, a swallowing detector could silently disable the tool gate.

    It is triggered with the tool gate itself rather than a made-up exception, so the check sits on the real path.
    """
    boom = RuntimeError("guard exploded")

    def _explode(session_id: str, fn: str, a: dict[str, Any]) -> None:
        raise boom

    async def any_tool() -> str:
        """Never reached: the gate raises before it."""
        return "never"

    with anyio.fail_after(_FAIL_AFTER_SECONDS):
        # ``anyio`` wraps child task exceptions in an ExceptionGroup; passing it through unchanged is what
        # lets this catch it.
        with pytest.raises(BaseException) as caught, pytest.MonkeyPatch.context() as mp:
            mp.setattr(agent_module, "screen_tool_call", _explode)
            await _run_turn(
                tmp_path,
                session_id="exploding-session",
                tool_name="any_tool",
                func=any_tool,
            )

    assert boom in _flatten(caught.value), caught.value


def _flatten(exc: BaseException) -> list[BaseException]:
    """Flatten the ExceptionGroup: which layer wrapped the exception is not this check's concern."""
    if isinstance(exc, BaseExceptionGroup):
        out: list[BaseException] = []
        for inner in exc.exceptions:
            out.extend(_flatten(inner))
        return out
    return [exc]
