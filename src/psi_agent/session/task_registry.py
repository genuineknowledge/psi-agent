"""A registry of managed background tasks -- the cancel primitive carries its own
self-reference check.

Background tasks started by a tool (collecting an authorization code, watching
for an external callback) must outlive the current turn, so they use a bare
``asyncio.Task`` rather than an anyio task group: a task group's cancel scope
closes with the turn, which would defeat the point of moving the work out. The
price is that these tasks manage their own lifecycle, and the step "cancel the
old one before starting the same thing again" hides a self-referential path:

    background task gets a result -> reports back / runs one more turn -> that
    turn starts the same thing again -> cancels the task under the same key
                                        ^ which is the current execution flow

So ``task.cancel()`` cancels the very task it is running inside. If that
cancellation is then swallowed by a ``suppress``, the task sits in the state
"cancellation requested but still alive"; the enclosing anyio task group's
``__aexit__`` keeps retrying delivery of the cancellation via
``loop.call_soon`` forever, and the target task never reaches cancelled -- the
event loop spins at 100% and the locks it holds are never released. A session
that hits this deadlocks with no self-recovery.

This module puts the guard in the **primitive** instead of repeating it at every
call site: the check a call site writes from intuition is almost always
ineffective (see why ``current_task()`` does not work in
:meth:`TaskRegistry.forget`).

A plain key -> task mapping is not enough: callers usually want to hang their
own state object in the registry (for example, an authorization wait can
store its state object there), so the payload is left open as the type parameter
``T`` and the registry knows nothing about its shape.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from loguru import logger

# Which managed task the current execution flow is running inside (empty string
# = not inside any managed task).
#
# Why not ``asyncio.current_task()``: in the turn a background task resumes, the
# tool runs inside a **child task** of ``anyio.create_task_group()``, so the
# current task is that child task rather than the registered task itself -- a
# guard written in terms of ``current_task()`` cannot detect self-reference in
# the real shape (it still livelocks). A ContextVar is copied at the
# moment a task is created, so the whole child-task tree can read the value an
# ancestor set, which is what makes the detection work.
#
# One ContextVar per registry would keep "running inside a task of registry A"
# from leaking into registry B, but it also adds another piece of implicit
# state; this uses a module-level singleton with a combined
# ``(registry_name, key)`` value, so multiple registries in one process never
# mistake each other's tasks for their own.
_CURRENT_TASK_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("psi_managed_task_key", default="")


@dataclass
class _Entry[T]:
    task: asyncio.Task[None]
    payload: T | None


class TaskRegistry[T]:
    """A set of ``key -> asyncio.Task`` (with an optional caller-defined
    payload) whose cancel operation carries its own self-reference check.

    ``name`` is used only to tell several registries in one process apart and
    for logging; it goes into the ContextVar value, so two registries holding
    the same ``key`` never mistake each other's tasks for their own.

    ``retain_finished_payload`` distinguishes the two ways a payload gets used.
    In the default case the payload is just a handle and means nothing once the
    task has finished, so the record is dropped when the task body ends, to keep
    dead keys from piling up in the registry. In the other case the payload
    **is the result** (for example, the state object of an authorization
    wait records granted/timeout along with the reply text, and later
    turns rely on it to answer "did the last authorization actually succeed"),
    and dropping the record would throw the result away -- the caller would then
    have to keep a second copy of it, which puts the state in two places again.
    Set to True, the record is not dropped when the task body ends: the
    completed record stays in the registry until someone calls ``forget`` on it.
    A retained record does not block the cancel path -- when ``forget`` sees a
    task that is already ``done()``, it drops the record without cancelling.
    """

    def __init__(self, name: str, *, retain_finished_payload: bool = False) -> None:
        self._name = name
        self._retain_finished_payload = retain_finished_payload
        self._entries: dict[str, _Entry[T]] = {}

    # ── Registration and lookup ───────────────────────────────────────────────

    def register(self, key: str, task: asyncio.Task[None], payload: T | None = None) -> None:
        """Register ``task`` under ``key``.

        The caller must either hold a strong reference itself or rely on this
        registry: a task held only by a local variable gets garbage collected,
        the event loop then treats it as "task was destroyed but it is pending",
        and that work never gets done.
        """
        self._entries[key] = _Entry(task=task, payload=payload)

    def get(self, key: str) -> T | None:
        """The payload for ``key``; None if it was never registered (or has
        already been dropped)."""
        entry = self._entries.get(key)
        return None if entry is None else entry.payload

    def task_for(self, key: str) -> asyncio.Task[None] | None:
        """The task for ``key``; None if it was never registered (or has already
        been dropped)."""
        entry = self._entries.get(key)
        return None if entry is None else entry.task

    def keys(self) -> list[str]:
        return list(self._entries)

    # ── Task-body wrapper ─────────────────────────────────────────────────────

    async def run_registered(self, key: str, coro: Coroutine[Any, Any, None]) -> None:
        """The task body of a managed task: set the ContextVar on the first
        line, drop its own record when it ends.

        The ``set`` has to happen **inside the task body**, not before the task
        is created: setting it outside would also tag the starter's execution
        flow, so when the starter later cancels this key that too would be
        treated as self-reference and skipped.

        On exit it only drops the record if it is **still its own**: in the
        meantime someone may have called ``forget`` and registered a new task
        under the same key, and an unconditional ``pop`` would erase that new
        one from the registry, showing up as "it is clearly running but cannot
        be found".

        A registry with ``retain_finished_payload`` does not drop here: that
        kind of payload is the result, see the class docstring.
        """
        _CURRENT_TASK_KEY.set(self._scoped(key))
        try:
            await coro
        finally:
            if not self._retain_finished_payload:
                entry = self._entries.get(key)
                if entry is not None and entry.task is asyncio.current_task():
                    del self._entries[key]

    # ── Cancellation ──────────────────────────────────────────────────────────

    def forget(self, key: str) -> asyncio.Task[None] | None:
        """Drop the record for ``key`` and cancel its task; return the cancelled
        task so the caller can ``await`` it.

        ``cancel()`` only **requests** cancellation; the task actually finishing
        (and the resources it holds being released) waits for the event loop to
        schedule it again. Use :meth:`forget_and_wait` where the resources
        really have to be free.

        Returns None when there is no task to cancel -- including the branch
        "the current execution flow is inside this key's task": the record is
        dropped as usual (a new turn must not read the old payload), but it
        **never cancels itself**; see the module docstring for why.
        """
        entry = self._entries.pop(key, None)
        if entry is None or entry.task.done():
            return None
        if _CURRENT_TASK_KEY.get() == self._scoped(key):
            # Self-reference: the current execution flow is inside this key's
            # task, or inside one of the child tasks it spawned.
            #
            # This **must not** be replaced by
            # ``entry.task is asyncio.current_task()``: the tool runs in a child
            # task of ``anyio.create_task_group()``, so the current task is that
            # child task and not ``entry.task``; the identity test is then
            # always false and the guard never fires (a guard written that way
            # still livelocks). A
            # ContextVar is inherited by child tasks, which is the only reason
            # this detection works -- do not simplify it back.
            logger.info(
                f"TaskRegistry({self._name}): not cancelling the task we are running inside "
                f"for {key!r}; dropped the record only"
            )
            return None
        entry.task.cancel()
        return entry.task

    async def forget_and_wait(self, key: str, *, seconds: float = 2.0) -> None:
        """Cancel ``key`` and **wait for it to really finish** (at most
        ``seconds`` seconds).

        Deliberately does **not** ``suppress(asyncio.CancelledError)``: that
        suppress is a necessary condition for the livelock -- it erases the fact
        "cancellation of this task has been requested" from the call stack, so
        the task absorbs a cancellation and keeps running, and the enclosing
        task group retries delivery forever. When this task really is cancelled,
        the ``CancelledError`` must keep propagating outward.

        The wait uses ``asyncio.wait`` rather than a bare ``await task``: the
        latter raises the **target** task's ``CancelledError`` into the caller
        (which is exactly why the original implementation suppressed it).
        ``asyncio.wait`` does not carry the target task's result across, so "the
        target was cancelled" and "this task was cancelled" are no longer
        conflated.
        """
        task = self.forget(key)
        if task is None:
            return
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await asyncio.wait({task})

    def reset_all(self) -> None:
        """Drop and cancel every record (a self-referential one is only
        dropped, not cancelled)."""
        for key in list(self._entries):
            self.forget(key)

    # ── Internals ─────────────────────────────────────────────────────────────

    def _scoped(self, key: str) -> str:
        """The value stored in the ContextVar: it carries the registry name, so
        two registries holding the same key do not mistake each other's tasks
        for their own."""
        return f"{self._name}\x00{key}"
