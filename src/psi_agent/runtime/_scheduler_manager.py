"""SchedulerManager — exactly one fully-activated scheduler Session per workspace.

**Why (deliberate)**

A scheduled task belongs to a **workspace**, but the right to fire it belongs to a
**(session x schedule)** pair. A channel may spawn a separate Session per user (keyed by
the upstream user id), and the SPA may also open several sessions against the same
workspace; every Session can read all the entries under ``{workspace}/schedules``, yet a
schedule must be **activated by exactly one Session**, otherwise a single reminder gets
multiplied by the number of live sessions.

This module owns that "exactly one": ``ensure(workspace)`` idempotently gets or creates
the one **fully-activated** (``active_schedules=("*",)``) scheduler Session for a
workspace, while user sessions activate no entries at all. Duplicate firing therefore
cannot happen by construction — no runtime lock to grab, and no leader-election question
of "who takes over once the holder exits".

The granularity is per-entry rather than one boolean for the whole Session: a boolean can
only express "fire everything / fire nothing", not "entry A belongs to the scheduler
Session, entry B belongs to some user session". The Gateway defaults to ``("*",)``, handing
the whole workspace to the scheduler Session, but the Session-level allow-list mechanism
permits a finer split (see ``session/AGENTS.md``).

**Created on demand**: only spawn when the workspace really has a non-empty
``schedules/``, so that N users who never use scheduled tasks don't each carry an empty
scheduler Session (each one pays the tool-loading cost). Callers invoke ``ensure`` after
creating a workspace / routing a user / restoring state; a skipped workspace is recorded
in ``_pending`` and re-checked by the resident ``watch_loop`` every
``_WATCH_INTERVAL_SECONDS`` — so after a user creates their first scheduled task it gets
picked up automatically, with **no external event required** (no next ensure, no restart,
no new message). The old behaviour was "doesn't fire when due, must be woken up": without
a spawned scheduler Session there is no ``_watch_dir``, and ``schedule_manage`` writing
TASK.md does not by itself trigger ``ensure``.

**Spawning is not permission to run.** ``schedules/`` belongs to the workspace, and a
workspace can be a folder someone else prepared, so this module bringing up the scheduler
Session says only "these entries have an owner" -- not "the user agreed they may run".
The trust decision lives in ``session/schedule_approval`` and is enforced per fire inside
``ScheduleRegistry._run_one``. The Session is deliberately still spawned for an unapproved
workspace: it is what reads ``TASK.md`` so the user can be shown the plan, tool, arguments
and timing, and its ``_watch_dir`` is what notices later edits. Seeding
(``_seed_missing_schedules``) writes files unattended too, so it records its own approval
through the same ledger rather than getting a bypass -- see ``_approve_seeded``. Its source and
approval key are the operator-configured ``seed_agent`` only, never the pack a session asked for.

**Completely hidden from the SPA / state**: ``SessionInfo.scheduler`` (derived from
``active_schedules`` containing ``*``) excludes it from ``SessionManager.list_all()`` and
from ``state/latest.json``. The session id is derived deterministically from the workspace
path (first 16 hex chars of the sha256 of the normalized ``_workspace_key``), so after a
restart ``ensure`` rebuilds a Session with the same name and nothing has to be persisted.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

import anyio
from loguru import logger

from psi_agent._workspace_paths import is_strictly_under
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.session.schedule_registry import ACTIVATE_ALL

# How often to re-check a workspace that ``ensure`` skipped (no schedules yet). Matches the
# scheduler Session's own ``_watch_dir`` polling period: after a user creates a scheduled
# task, this is the longest they wait before it gets picked up.
_WATCH_INTERVAL_SECONDS = 30.0


@dataclass
class SchedulerManager:
    """Holds scheduler Sessions, deduplicated by workspace.

    ``_ai_id`` is the default AI instance the scheduler Session is attached to; when it is
    empty ``ensure`` simply skips (logging a warning) — without an AI backend
    ``fire=prompt`` cannot work, and spawning a Session that can't reach upstream is worse.

    ``_pending`` holds the workspaces that on-demand spawning skipped but where schedules
    may appear at any moment: ``ensure`` records a workspace here when it skips for lack of
    schedules, ``watch_loop`` re-checks every 30s, and as soon as ``schedules/*/TASK.md``
    appears it brings up the scheduler Session with the recorded ai/agent and dequeues it —
    so the first scheduled task no longer depends on a next ``ensure`` happening by chance.
    """

    _sm: SessionManager
    _ai_id: str = ""
    _routes: dict[str, str] = field(default_factory=dict)
    _lock: anyio.Lock = field(default_factory=anyio.Lock)
    # workspace_key -> (workspace, ai_id, agent); only records those with an AI available
    # but no schedules yet.
    _pending: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    # Destination and source for seed tasks: the ``schedules/*/TASK.md`` bundled in the
    # agent package are idempotently seeded into *seed_workspace* only
    # (``PSI_SEED_SCHEDULES_WORKSPACE``; empty = disabled), so each seed fires in one place
    # rather than once per workspace.
    seed_workspace: str = ""
    seed_agent: str = ""

    @staticmethod
    async def _workspace_key(workspace: str) -> str:
        """Normalize a workspace path - case / slash differences must not yield two scheduler Sessions.

        Uses ``anyio.Path.resolve()`` rather than ``os.path.realpath`` — the latter is
        synchronous IO in an async context (it stats the disk), which violates the
        "everything async" convention. ``normcase`` is pure string manipulation with no IO,
        so it can be used directly.
        """
        resolved = str(await anyio.Path(workspace).resolve())
        return os.path.normcase(resolved)

    @staticmethod
    def _session_id_from_key(key: str) -> str:
        """Derive a deterministic session id from an **already normalized** workspace key.

        The ``scheduler-`` prefix keeps the namespace separate from user sessions and
        channel sessions; a hash is used rather than the path itself because paths contain
        separators, non-ASCII characters, and can be very long, which makes them unsuitable
        as socket file names.
        """
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        return f"scheduler-{digest}"

    async def ensure(self, workspace: str, *, ai_id: str = "", agent: str = "") -> str:
        """Ensure *workspace* has exactly one scheduler Session; return its session id (``""`` when skipped).

        Idempotent: returns immediately if one already exists. When ``schedules/`` does not
        exist or is empty it does **not** spawn (on-demand), but if an AI is available the
        workspace is recorded in ``_pending`` for ``watch_loop`` to bring up later — so the
        first scheduled task takes effect without any external event. Any exception is only
        logged as a warning and returns ``""`` — a scheduler failing to start must not drag
        down the main path of creating sessions / receiving messages.

        The session id is always derived from the workspace (``scheduler-<sha256 prefix>``)
        and never specified by the caller: which Session owns org-wide tasks is decided by
        the seed workspace, not by some fixed string.
        """
        if not workspace.strip():
            return ""
        try:
            return await self._do_ensure(workspace, ai_id=ai_id, agent=agent)
        except Exception as e:
            logger.warning(f"SchedulerManager: failed to ensure scheduler for {workspace!r}: {e!r}")
            return ""

    async def _seed_missing_schedules(self, workspace: str) -> bool:
        """Idempotently drop the agent package's seed tasks into the seed workspace's ``schedules/``.

        Only fills in tasks for which the workspace has **no directory of the same name**;
        anything already present is never overwritten — wording the user edited and tasks
        the user deleted must not be seeded back. Runs only when *workspace* is exactly the
        configured ``seed_workspace`` (org-wide tasks run in one place only, see the field
        comment); returns whether at least one new task was written.

        Deliberate: the source is **only** the operator-configured ``seed_agent``. ``ensure`` also
        receives an ``agent`` argument, but that is whatever pack the *calling session* runs
        (``POST /sessions`` body, or the pack recorded in a restored session), i.e. caller input.
        Using it as a seed source, or as the key the seed approval is recorded under, would let
        anyone who can name a directory get its ``schedules/`` copied here and auto-approved.
        Empty ``seed_agent`` therefore means seeding is off, never "borrow the caller's pack".
        """
        if not self.seed_workspace.strip():
            return False
        agent = self.seed_agent
        if not agent.strip():
            return False
        if await self._workspace_key(workspace) != await self._workspace_key(self.seed_workspace):
            return False
        src_dir = anyio.Path(agent) / "schedules"
        if not await src_dir.is_dir():
            return False
        dst_dir = anyio.Path(workspace) / "schedules"
        seeded = False
        written: dict[str, str] = {}
        async for task_dir in src_dir.iterdir():
            if not await task_dir.is_dir():
                continue
            src_task = task_dir / "TASK.md"
            if not await src_task.exists():
                continue
            dst_task = dst_dir / task_dir.name / "TASK.md"
            if await dst_task.exists():
                continue
            await (dst_dir / task_dir.name).mkdir(parents=True, exist_ok=True)
            text = await src_task.read_text(encoding="utf-8")
            await dst_task.write_text(text, encoding="utf-8")
            seeded = True
            # Same digest ``ScheduleRegistry`` keeps as ``file_hash``: sha256 of the text as read.
            written[str(dst_task)] = hashlib.sha256(text.encode()).hexdigest()
            logger.info(f"SchedulerManager: seeded schedule {task_dir.name!r} from agent package into {workspace!r}")
        if written:
            await self._approve_seeded(workspace, written)
        return seeded

    async def _approve_seeded(self, workspace: str, written: dict[str, str]) -> None:
        """Record the just-seeded tasks as approved, through the normal approval record.

        Seeding is itself unattended work landing on disk, so it cannot sit outside the
        gate -- otherwise the gate is bypassed by changing entry point. It is *recorded as a decision* rather than
        given a bypass flag so there is only ever one code path that lets a schedule fire.

        What makes this a decision and not a hole, all enforced here and not only upstream:

        * the deployment set ``PSI_SEED_SCHEDULES_WORKSPACE`` and *workspace* is exactly
          that directory (otherwise nothing is approved);
        * the approval is keyed to the configured ``seed_agent``, never to a pack a caller
          chose (see ``_seed_missing_schedules``), so a session running another pack does not
          inherit it;
        * *written* maps each path this call wrote to the sha256 of what it wrote. A task is
          approved only if it lies under ``{workspace}/schedules`` and the file on disk still
          has that digest, so a file swapped in between the write and this call, a same-named
          file that was already there, and any neighbouring imported task are not covered.
        """
        # Lazy: runtime's top level stays free of session-internal modules, and this path
        # only runs when seeding actually wrote a file.
        from psi_agent.session.schedule_approval import (  # noqa: PLC0415
            DECISION_APPROVED,
            SOURCE_SEED,
            ApprovalStore,
        )
        from psi_agent.session.schedule_registry import ScheduleRegistry  # noqa: PLC0415

        if not self.seed_workspace.strip() or not self.seed_agent.strip():
            return
        try:
            if await self._workspace_key(workspace) != await self._workspace_key(self.seed_workspace):
                return
            schedules_dir = Path(workspace) / "schedules"
            files = await ScheduleRegistry._load_from_dir(schedules_dir)
            fresh = [
                entry.schedule
                for path, entry in files.items()
                if written.get(path) == entry.file_hash and is_strictly_under(path, str(schedules_dir))
            ]
            if not fresh:
                return
            store = await ApprovalStore.from_appdata()
            await store.decide(
                workspace=workspace,
                agent=self.seed_agent,
                schedules=fresh,
                decision=DECISION_APPROVED,
                source=SOURCE_SEED,
            )
        except Exception as e:
            # Never fail the seeding path on this: the worst case is that the operator's
            # own seed task waits for an explicit approval, which is the safe direction.
            logger.warning(f"SchedulerManager: could not record seed approval for {workspace!r}: {e!r}")

    async def _do_ensure(self, workspace: str, *, ai_id: str, agent: str) -> str:
        key = await self._workspace_key(workspace)
        sid = self._session_id_from_key(key)
        async with self._lock:
            logger.debug(f"SchedulerManager: acquired lock for ensure {workspace!r}")
            # Seed tasks ship with the agent package: re-apply them idempotently on
            # every ensure (an already-spawned Session benefits too — its own _watch_dir
            # picks up newly written tasks within 30s).
            try:
                await self._seed_missing_schedules(workspace)
            except Exception as e:
                logger.warning(f"SchedulerManager: failed to seed schedules into {workspace!r}: {e!r}")
            cached = self._routes.get(key)
            if cached is not None and self._sm.has(cached):
                return cached
            # Route table missed but the Session is already there (ensure rebuilt the same
            # name after a restart, or a concurrent caller won the race) → adopt it.
            if self._sm.has(sid):
                self._routes[key] = sid
                logger.debug(f"SchedulerManager: adopted existing scheduler session {sid!r}")
                return sid

            resolved_ai = ai_id or self._ai_id
            if not await self._has_schedules(workspace):
                if resolved_ai:
                    # watch_loop re-checks this entry every _WATCH_INTERVAL_SECONDS and
                    # brings it up as soon as schedules/ appears — the first scheduled task
                    # no longer waits for a next ensure to happen by chance.
                    self._pending[key] = (workspace, resolved_ai, agent)
                    logger.debug(f"SchedulerManager: {workspace!r} has no schedules yet; queued for watch_loop")
                else:
                    logger.debug(f"SchedulerManager: no schedules under {workspace!r}; not spawning")
                return ""

            if not resolved_ai:
                logger.warning(
                    f"SchedulerManager: {workspace!r} has schedules but no ai_id is configured; "
                    "scheduler session not started"
                )
                return ""

            try:
                await self._sm.create(
                    ai_id=resolved_ai,
                    id=sid,
                    workspace=workspace,
                    agent=agent,
                    active_schedules=(ACTIVATE_ALL,),
                )
            except ValueError as e:
                # Concurrency race: another path already created the same name (shouldn't
                # happen inside the lock, defensive fallback).
                if "already exists" not in str(e):
                    raise
                logger.debug(f"SchedulerManager: scheduler session {sid!r} raced")

            self._routes[key] = sid
            logger.info(f"SchedulerManager: scheduler session {sid!r} owns schedules of {workspace!r}")
            return sid

    async def watch_loop(self) -> None:
        """Resident coroutine: re-check the workspaces in ``_pending`` every ``_WATCH_INTERVAL_SECONDS``.

        Deliberate: ``ensure`` only spawns when "schedules already exist", and none of the
        moments it gets called (creating a session / routing / restoring state) is the event
        "``schedule_manage`` wrote the first TASK.md" itself — without this loop, the first
        scheduled task would wait until a next ``ensure`` happened by chance (on a channel
        surface it would additionally wait for the channel routing cache to expire), so it
        wouldn't fire when due and would look like it needed to be "woken up". Once the
        scheduler Session is up, its own ``_watch_dir`` takes over subsequent
        additions/removals/edits, and this loop immediately dequeues that workspace.

        ``Gateway.run`` ``start_soon``s this coroutine at startup; a failed iteration is only
        logged as a warning and retried next round, while ``CancelledError`` propagates as
        usual since it is a ``BaseException`` (so the loop ends when the Gateway shuts down).
        """
        logger.info(f"SchedulerManager: watch_loop started (every {_WATCH_INTERVAL_SECONDS}s)")
        try:
            while True:
                await anyio.sleep(_WATCH_INTERVAL_SECONDS)
                try:
                    await self._sweep_once()
                except Exception as e:
                    logger.warning(f"SchedulerManager: watch_loop iteration failed: {e!r}")
        finally:
            logger.info("SchedulerManager: watch_loop stopped")

    async def _sweep_once(self) -> None:
        """One pending re-check round: immediately bring up a scheduler Session for any workspace that has schedules.

        Every round also runs one idempotent ``ensure`` against the seed workspace: besides
        covering cold start (it may never have been ensured by any user message, so it isn't
        in ``_pending``), this also guarantees that seed tasks added by a **later
        deployment** land on disk within at most one polling period — after a restart the
        scheduler Session is restored from state and never goes through the spawn path
        again, so the old "only seed when the session is missing" behaviour left new tasks
        waiting for a seed that never came.
        """
        if self.seed_workspace.strip():
            await self.ensure(self.seed_workspace, ai_id=self._ai_id, agent=self.seed_agent)
        for key, (workspace, ai_id, agent) in list(self._pending.items()):
            sid = self._session_id_from_key(key)
            if self._sm.has(sid):
                # Already created by a concurrent ensure or by this loop; nothing to wait for.
                self._pending.pop(key, None)
                continue
            if not await self._has_schedules(workspace):
                continue
            spawned = await self.ensure(workspace, ai_id=ai_id, agent=agent)
            if spawned == sid:
                self._pending.pop(key, None)
                logger.info(f"SchedulerManager: watch_loop spawned scheduler {sid!r} for {workspace!r}")

    @staticmethod
    async def _has_schedules(workspace: str) -> bool:
        """Whether the workspace has at least one ``schedules/*/TASK.md`` (the on-demand spawn criterion)."""
        sched_dir = anyio.Path(workspace) / "schedules"
        if not await sched_dir.is_dir():
            return False
        async for task_dir in sched_dir.iterdir():
            if await task_dir.is_dir() and await (task_dir / "TASK.md").exists():
                return True
        return False
