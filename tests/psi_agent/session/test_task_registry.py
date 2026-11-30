"""Self-targeted cancel guard in ``TaskRegistry``.

The failure pinned here: a flow cancels the asyncio task it is running in, the ``CancelledError`` is swallowed,
and the task is "cancel requested yet alive". The outer anyio task group's ``__aexit__`` then retries delivering
the cancel through ``loop.call_soon`` forever: the loop spins at 100%, ``turn_lock`` is never released, and the
session is locked for a long time.

Tests (c) and (d) must use ``anyio.create_task_group()``: the livelock **only** appears when cancel delivery
meets a task group's exit wait, and without that layer it can never be reproduced.
"""

from __future__ import annotations

import asyncio
from typing import Any

import anyio
import pytest
from loguru import logger

from psi_agent.session.task_registry import TaskRegistry


def _spawn[T](registry: TaskRegistry[T], key: str, coro: Any, payload: T | None = None) -> asyncio.Task[None]:
    """Start a managed task as in real use: ``run_registered`` sets the ContextVar, then registers.

    ``create_task`` only schedules; the body runs at the next await, so ``register`` always happens before it.
    """
    task = asyncio.get_running_loop().create_task(registry.run_registered(key, coro))
    registry.register(key, task, payload=payload)
    return task


async def test_forget_cancels_a_task_registered_under_another_key() -> None:
    """Counterexample: the guard must not degrade to "never cancel"; a cross-key forget must really cancel."""
    registry: TaskRegistry[None] = TaskRegistry("test-cross-key")
    started = asyncio.Event()

    async def _body() -> None:
        started.set()
        await anyio.sleep_forever()

    task = _spawn(registry, "other", _body())
    await started.wait()

    assert registry.forget("other") is task
    with anyio.fail_after(5):
        await asyncio.wait({task})
    assert task.cancelled()
    assert registry.get("other") is None


async def test_forget_inside_the_registered_task_drops_the_record_only() -> None:
    """(b) Forgetting its own key inside the task body: returns None, the task is not cancelled, and an INFO line is
    logged."""
    registry: TaskRegistry[str] = TaskRegistry("test-self")
    progress: list[str] = []
    returned: list[Any] = []
    # loguru bypasses the stdlib logging handler chain, so ``caplog`` cannot see it and a negative assertion would
    # pass vacuously.
    lines: list[tuple[str, str]] = []
    sink_id = logger.add(lambda msg: lines.append((msg.record["level"].name, msg.record["message"])), level="INFO")
    try:

        async def _body() -> None:
            progress.append("start")
            returned.append(registry.forget("self"))
            # Give the cancel one chance to deliver: if really cancelled, this await point raises.
            await asyncio.sleep(0)
            progress.append("end")

        task = _spawn(registry, "self", _body(), payload="state")
        with anyio.fail_after(5):
            await asyncio.wait({task})
    finally:
        logger.remove(sink_id)

    assert progress == ["start", "end"]
    assert returned == [None]
    assert not task.cancelled()
    assert task.exception() is None
    # The record is still removed: a restarted turn must not read the old payload.
    assert registry.get("self") is None
    assert [msg for level, msg in lines if level == "INFO" and "self" in msg], lines


async def test_forget_from_a_child_task_of_a_task_group_drops_the_record_only() -> None:
    """(c) The real failing shape: forget happens in a **child task** of an ``anyio`` task group inside the task body.

    ``asyncio.current_task()`` there is the child, not the registered task, so a guard based on it cannot detect
    self-targeting (and still livelocks). The guard must use the ContextVar the child inherits.
    """
    registry: TaskRegistry[None] = TaskRegistry("test-self-in-task-group")
    returned: list[Any] = []

    async def _body() -> None:
        async with anyio.create_task_group() as tg:

            async def _tool() -> None:
                returned.append(registry.forget("self"))

            tg.start_soon(_tool)

    task = _spawn(registry, "self", _body())
    with anyio.fail_after(5):
        await asyncio.wait({task})

    assert returned == [None]
    assert not task.cancelled()
    assert task.exception() is None


async def test_reauthorizing_inside_a_tool_task_group_does_not_livelock() -> None:
    """(d) The same path as (c), but the check is that this await returns; under the livelock it never does.

    Goes through ``forget_and_wait`` rather than ``forget``: real callers use it, and it is where ``suppress``
    swallowed the cancel. ``fail_after`` is the check itself.
    """
    registry: TaskRegistry[None] = TaskRegistry("test-livelock")
    progress: list[str] = []

    async def _body() -> None:
        progress.append("turn-start")
        async with anyio.create_task_group() as tg:

            async def _auth_request_tool() -> None:
                await registry.forget_and_wait("self", seconds=2.0)

            tg.start_soon(_auth_request_tool)
        progress.append("turn-finished")

    task = _spawn(registry, "self", _body())
    with anyio.fail_after(5):
        await asyncio.wait({task})

    assert progress == ["turn-start", "turn-finished"]
    assert task.exception() is None


async def test_forget_and_wait_across_keys_does_not_raise_cancelled_into_the_caller() -> None:
    """When waiting for a cross-key task to finish, the **target** task is the one cancelled and the caller must carry
    on.

    This pins how ``forget_and_wait`` waits: a bare ``await task`` raises the target's ``CancelledError`` into the
    caller (which is why the original needed ``suppress(CancelledError)``, a necessary condition of the livelock).
    So it uses ``asyncio.wait``, which does not carry the target's result over, while a real cancel of this task
    still propagates.
    """
    registry: TaskRegistry[None] = TaskRegistry("test-cross-key-wait")
    started = asyncio.Event()

    async def _body() -> None:
        started.set()
        await anyio.sleep_forever()

    task = _spawn(registry, "other", _body())
    await started.wait()

    with anyio.fail_after(5):
        await registry.forget_and_wait("other", seconds=2.0)

    assert task.cancelled()


async def test_reset_all_forgets_every_key() -> None:
    registry: TaskRegistry[None] = TaskRegistry("test-reset")
    started = asyncio.Event()

    async def _body() -> None:
        started.set()
        await anyio.sleep_forever()

    task = _spawn(registry, "a", _body())
    await started.wait()

    registry.reset_all()

    assert registry.get("a") is None
    with anyio.fail_after(5):
        await asyncio.wait({task})
    assert task.cancelled()


async def test_forget_is_a_noop_for_an_unknown_key() -> None:
    registry: TaskRegistry[None] = TaskRegistry("test-unknown")
    assert registry.forget("nope") is None
    with anyio.fail_after(5):
        await registry.forget_and_wait("nope", seconds=2.0)


@pytest.mark.parametrize("payload", ["state", None])
async def test_get_returns_the_caller_payload_until_the_task_body_finishes(payload: str | None) -> None:
    """The payload is the caller's own object (for example a watcher's ``WatchState``); the registry stores only the
    task and does not hard-code it."""
    registry: TaskRegistry[str] = TaskRegistry("test-payload")
    release = asyncio.Event()

    async def _body() -> None:
        await release.wait()

    task = _spawn(registry, "k", _body(), payload=payload)
    await asyncio.sleep(0)
    assert registry.get("k") == payload

    release.set()
    with anyio.fail_after(5):
        await asyncio.wait({task})
    # The task body removes its own record when done, so dead keys do not pile up in the table.
    assert registry.get("k") is None
