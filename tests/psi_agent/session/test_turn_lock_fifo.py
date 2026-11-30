"""The turn lock admits waiters in arrival order.

Two different things can be observed about a request, and they are not the same:
the order in which the model is *asked* (admission: a turn got the lock and sent
its request) and the order in which replies *finish*.  An integration test that
records on completion in the mock AI never has two waiters in front of the
lock, so it cannot tell the two apart.  This file drives ``SessionAgent.turn_lock()`` directly and reads
``anyio.Lock.statistics().tasks_waiting`` to confirm each waiter is queued before
the next one starts, then asserts the admission order.

The positive case runs against the lock the constructor installed, so it fails if
production ever switches to a non-FIFO lock.  ``test_order_check_detects_a_non_fifo_lock``
is the reverse control: the same body run against a deterministic last-in-first-out
stand-in must yield a different order, which shows the assertion can tell FIFO
from non-FIFO.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, cast

import anyio
import pytest

from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.tool_registry import ToolRegistry


@dataclass
class _Stats:
    tasks_waiting: int


class _LifoLock:
    """Deterministic last-in-first-out stand-in with the ``anyio.Lock`` surface used here."""

    def __init__(self) -> None:
        self._locked = False
        self._waiters: list[anyio.Event] = []

    def statistics(self) -> _Stats:
        return _Stats(tasks_waiting=len(self._waiters))

    async def __aenter__(self) -> None:
        if not self._locked:
            self._locked = True
            return
        event = anyio.Event()
        self._waiters.append(event)
        await event.wait()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._waiters:
            # Hand the lock to the most recent waiter; ``_locked`` stays True.
            self._waiters.pop().set()
        else:
            self._locked = False


def _agent() -> SessionAgent:
    return SessionAgent(
        ai_client=AiClient("http://127.0.0.1:1"),
        conversation=Conversation(),
        tool_registry=ToolRegistry(),
    )


_UNTIL_TIMEOUT_SECONDS = 5.0


async def _until(pred: Callable[[], bool]) -> None:
    deadline = anyio.current_time() + _UNTIL_TIMEOUT_SECONDS
    while not pred():
        if anyio.current_time() > deadline:
            pytest.fail("condition not reached within timeout")
        await anyio.sleep(0.01)


async def _admission_order(stand_in: Any | None = None) -> list[str]:
    """Admission order of three turns; ``stand_in`` replaces the constructor's lock when given."""
    agent = _agent()
    if stand_in is not None:
        cast(Any, agent)._lock = stand_in
    lock = agent._lock
    order: list[str] = []
    release_first = anyio.Event()

    async def turn(name: str, hold: anyio.Event | None = None) -> None:
        async with agent.turn_lock():
            order.append(name)
            if hold is not None:
                await hold.wait()

    async with anyio.create_task_group() as tg:
        tg.start_soon(turn, "first", release_first)
        await _until(lambda: order == ["first"])
        tg.start_soon(turn, "second")
        await _until(lambda: lock.statistics().tasks_waiting == 1)
        tg.start_soon(turn, "third")
        await _until(lambda: lock.statistics().tasks_waiting == 2)
        release_first.set()
    return order


@pytest.mark.anyio
async def test_turn_lock_admits_waiters_in_arrival_order() -> None:
    assert await _admission_order() == ["first", "second", "third"]


@pytest.mark.anyio
async def test_order_check_detects_a_non_fifo_lock() -> None:
    assert await _admission_order(_LifoLock()) == ["first", "third", "second"]
