"""Scheduled tasks — data model, runner coroutine, and registry.

Tools are stored per-file internally via ``ScheduleEntry``, which
carries the hash and the ``Schedule`` for a single ``TASK.md`` file.
The public ``schedules`` list remains flat for backward compatibility.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from croniter import croniter
from loguru import logger

from psi_agent._yaml import parse_yaml_header
from psi_agent.protocol import (
    REASONING_KIND_TOOL_CALL,
    REASONING_KIND_TOOL_RESULT,
)
from psi_agent.session.history_display import (
    KIND_SCHEDULE_DISPLAY,
    KIND_SCHEDULE_SILENT,
    TURN_EFFECTS_KEY,
    with_kind,
)
from psi_agent.session.protocol import AgentChunk
from psi_agent.session.runtime_context import runtime_scope
from psi_agent.session.schedule_approval import ApprovalStore, describe
from psi_agent.session.tool_ai_socket import tool_ai_socket_scope

if TYPE_CHECKING:
    from psi_agent.session.agent import SessionAgent

# fire: prompt (default) — inject TASK body as user message, LLM may call tools.
# fire: tool — Session invokes tool_name(**tool_args) directly (no LLM).
FIRE_PROMPT = "prompt"
FIRE_TOOL = "tool"

# Interval at which a scheduler Session rescans the schedules directory. 30s: the
# most a user waits for a freshly created reminder to take effect, while refresh()
# is hash-incremental so an idle cycle costs one directory stat.
_WATCH_INTERVAL_SECONDS = 30.0

# A one-shot's runner sleeps until its next cron match, which for a ``once_at`` that has
# already passed is next year. ``schedule_manage retry`` therefore drops a ``RETRY`` file next
# to TASK.md, and a one-shot's sleep is cut into slices of this length to look for it
# (deliberate: one ``is_file`` per slice per one-shot, in exchange for a retry that fires on the
# next slice instead of waiting for the cron). The workspace tool writes the same file name
# on its side, because a workspace tool must not import kernel modules.
RETRY_FILE = "RETRY"
_RETRY_POLL_SECONDS = 1.0

# Wildcard in either activation list: this Session activates *every* schedule
# under the workspace.
ACTIVATE_ALL = "*"


@dataclass
class Schedule:
    """A scheduled task loaded from workspace/schedules/*/TASK.md."""

    name: str
    cron: str
    task_content: str
    # Finalized protocol: display | silent (default display for backward compat).
    visibility: str = "display"
    # When True, delete TASK.md and stop the runner after one successful fire.
    run_once: bool = False
    # Absolute path to TASK.md (set on load) — used for run_once cleanup.
    task_path: str = ""
    # prompt = LLM turn on task_content; tool = direct ToolRegistry call (deliberately so).
    fire: str = FIRE_PROMPT
    tool_name: str = ""
    tool_args: dict[str, Any] = field(default_factory=dict)


# ── ScheduleEntry — per-file storage unit ─────────────────────────────────────


@dataclass
class ScheduleEntry:
    """Per-file schedule storage — hash, schedule data, and import status.

    ``fresh`` is ``True`` when the file was actually parsed during
    this refresh round; ``False`` when the entry was copied from a
    previous state (hash matched, file skipped).
    """

    file_hash: str
    schedule: Schedule
    fresh: bool = False


# ── ScheduleRegistry — loading, state, incremental refresh ───────────────────


class ScheduleRegistry:
    """Owns the schedule list and its runtime lifecycle.

    Schedules are stored per-file as ``{file_path: ScheduleEntry}``.
    Each schedule gets a ``CancelScope`` for per-schedule cancellation
    on update or removal.

    **Activation is a property of (session x schedule), not of a session
    (deliberately so)**: the schedules directory belongs to the *workspace*, so every
    Session reads every entry (the ``schedules`` property and ``refresh()``'s
    add/update/remove counts are unaffected by activation), but **whether a
    runner starts** is decided per entry by the lists — two Sessions on the same
    workspace may activate disjoint subsets.

    Why per-entry rather than one boolean per Session: activation answers "which
    Session owns this task", and a single switch can only say "fire all / fire
    none" — it cannot express "entry A belongs to the scheduler Session, entry B
    to some user session". When a product surface spawns one Session per user, a
    schedule must be activated by **exactly one** Session or the reminder gets
    multiplied by the number of live sessions.

    Why a blacklist on top of the whitelist: the whitelist is an **enumeration**,
    covering only the entries that exist at startup — a ``TASK.md`` discovered
    later by ``_watch_dir`` / ``refresh()`` is not in the list and would never
    fire. Expressing "everything except these few" (the scheduler Session's
    normal case) requires ``active_names={ACTIVATE_ALL}`` +
    ``deactive_names={excluded}``: the wildcard activates new entries
    automatically, the blacklist carves out the ones assigned elsewhere.

    List semantics: ``deactive_names`` wins (containing ``ACTIVATE_ALL`` means
    activate nothing); ``active_names`` of ``None`` / empty set activates nothing
    (the default for user Sessions — ``start_all`` starts no runner);
    ``{ACTIVATE_ALL}`` activates everything except the blacklist (the scheduler
    Session's default); a named set activates only those ``schedule.name`` s.

    **Activation is necessary but not sufficient: an entry must also be approved.**
    ``schedules/`` belongs to the workspace, and a workspace can come from someone
    else, so "this Session owns the entry" (activation) is a different question from
    "the user agreed this plan may run" (approval, see ``schedule_approval``). Both
    gate layers — ``_start_runner`` and a re-check inside ``_run_one`` just before
    firing — consult ``_is_approved``; with no ``ApprovalStore`` wired in nothing is
    approved and no runner starts, which is the fail-closed direction.
    """

    def __init__(
        self,
        *,
        files: dict[str, ScheduleEntry] | None = None,
        work_dir: Path | None = None,
        active_names: set[str] | None = None,
        deactive_names: set[str] | None = None,
        approvals: ApprovalStore | None = None,
        workspace: str = "",
        agent: str = "",
    ) -> None:
        self._files: dict[str, ScheduleEntry] = dict(files or {})
        self._work_dir = work_dir
        self._active_names: set[str] = set(active_names or ())
        self._deactive_names: set[str] = set(deactive_names or ())
        self._agent: SessionAgent | None = None
        self._task_group: Any = None
        self._runner_scopes: dict[str, anyio.CancelScope] = {}
        # Approval binds to (plan x workspace x capability pack); the latter two are
        # held here so every gate check asks exactly the same question.
        self._approvals = approvals
        self._workspace = workspace
        self._agent_dir = agent

    @property
    def schedules(self) -> list[Schedule]:
        """Flat list of all registered schedules (activated or not)."""
        return [entry.schedule for entry in self._files.values()]

    @property
    def active_schedules(self) -> list[Schedule]:
        """Schedules this Session actually fires — those passing the lists."""
        return [s for s in self.schedules if self.is_active(s.name)]

    def is_active(self, name: str) -> bool:
        """Whether this Session fires the schedule named *name*.

        The blacklist wins over the whitelist; ``ACTIVATE_ALL`` means "every
        schedule" in either list.
        """
        if ACTIVATE_ALL in self._deactive_names or name in self._deactive_names:
            return False
        if ACTIVATE_ALL in self._active_names:
            return True
        return name in self._active_names

    # -- approval gate ----------------------------------------------------------

    async def _is_approved(self, schedule: Schedule) -> bool:
        """Whether the user has approved *schedule* for this workspace and pack.

        The single predicate behind both gate layers, so the two cannot drift apart.
        No store wired in → nothing is approved: an unattended tool call is the thing
        being gated, so the absence of a decision has to read as "no".
        """
        if self._approvals is None:
            return False
        try:
            return await self._approvals.is_approved(
                workspace=self._workspace or str(self._work_dir or ""),
                agent=self._agent_dir,
                schedule=schedule,
            )
        except Exception as e:
            # Fail closed: an unreadable record must not start a runner.
            logger.warning(f"Schedule {schedule.name!r}: approval check failed ({e!r}); treating as unapproved")
            return False

    async def pending_approval(self) -> list[dict[str, Any]]:
        """The plan, tool, arguments and timing of every entry awaiting a decision.

        This is the "inspect an untrusted folder with restricted tools" answer: the
        kernel parses ``TASK.md`` and reports what it would run, so a user can read a
        strange project's intentions without that project's code executing. Only
        activated-but-unapproved entries are listed — a non-activated entry belongs to
        some other Session and is not this Session's decision to ask about.
        """
        single_root = not self._agent_dir.strip() or self._agent_dir == self._workspace
        pending: list[dict[str, Any]] = []
        for entry in self._files.values():
            schedule = entry.schedule
            if not self.is_active(schedule.name):
                continue
            if await self._is_approved(schedule):
                continue
            pending.append(describe(schedule, single_root=single_root))
        return pending

    # -- factory ----------------------------------------------------------------

    @classmethod
    async def load(
        cls,
        schedules_dir: Path,
        *,
        active_names: set[str] | None = None,
        deactive_names: set[str] | None = None,
        approvals: ApprovalStore | None = None,
        workspace: str = "",
        agent: str = "",
    ) -> ScheduleRegistry:
        """Full initial load — scan *schedules_dir*.

        *active_names* / *deactive_names* decide which entries this Session fires
        (none by default — see the class docstring).

        *approvals* / *workspace* / *agent* carry the trust decision. Loading and
        parsing happen regardless: reading an untrusted ``TASK.md`` is how the user
        gets to see what it would do, and it starts no runner by itself.
        """
        files = await cls._load_from_dir(schedules_dir)
        return cls(
            files=files,
            work_dir=schedules_dir,
            active_names=active_names,
            deactive_names=deactive_names,
            approvals=approvals,
            workspace=workspace or str(schedules_dir.parent),
            agent=agent,
        )

    # -- runner lifecycle -------------------------------------------------------

    def start_all(self, task_group: Any, agent: SessionAgent) -> None:
        """Start a runner for every **activated** schedule in *task_group*.

        Stores *agent* and *task_group* for use by ``refresh()``; when the
        whitelist is non-empty, also starts a perpetual ``_watch_dir`` coroutine
        that calls ``refresh()`` periodically. Entries that are not activated
        stay in ``schedules`` (readable, refreshable) but get no runner.

        Empty whitelist means nothing can ever be activated (the blacklist only
        subtracts), so no watcher is started and no directory is scanned in vain.
        """
        self._agent = agent
        self._task_group = task_group
        for entry in self._files.values():
            self._start_runner(entry.schedule)
        if self._work_dir is not None and self._active_names:
            task_group.start_soon(self._watch_dir)

    async def _watch_dir(self) -> None:
        """Periodic ``refresh()`` — the only way a scheduler Session notices
        ``TASK.md`` additions, edits and removals.

        Deliberately so: the other two refresh points both live in ``SessionAgent.run()``
        (turn start, and after ``finish_reason=stop``), but **no channel is
        attached to a scheduler Session**, so it never has a turn. Without this
        watcher a schedule created through ``schedule_manage`` would never be
        loaded — only the ones present at spawn time would ever run.

        Polling rather than inotify/watchdog: ``refresh()`` is already
        hash-incremental (unchanged files are not reparsed), so one directory stat
        is negligible; and it adds no dependency and behaves the same on every
        platform (see the root AGENTS.md "minimal core" principle).

        The in-loop ``except Exception`` mirrors ``_run_one``: this coroutine is
        attached to the Session's task group via ``start_soon``, so any escaping
        exception would take the whole scheduler Session down with it. A single
        failed refresh only logs ERROR and is retried next cycle.
        ``CancelledError`` is a ``BaseException``, is not caught here, and
        propagates as usual.
        """
        logger.info(f"Schedule watcher started for {self._work_dir!r} (every {_WATCH_INTERVAL_SECONDS}s)")
        try:
            while True:
                try:
                    await anyio.sleep(_WATCH_INTERVAL_SECONDS)
                    result = await self.refresh()
                    if result and set(result.values()) != {"skipped"}:
                        logger.info(f"Schedule watcher applied changes: {result}")
                except Exception as e:
                    logger.error(f"Schedule watcher iteration failed for {self._work_dir!r}: {e!r}")
        finally:
            logger.info(f"Schedule watcher stopped for {self._work_dir!r}")

    async def refresh(self) -> dict[str, str]:
        """Incremental reload — adds, updates, removes schedules.

        Returns a dict mapping schedule name to ``'added'``,
        ``'updated'``, ``'removed'``, or ``'skipped'``.  Errors are
        caught and logged; the caller always gets a dict back (empty on
        failure).
        """
        try:
            return await self._do_refresh()
        except Exception:
            logger.warning("Failed to refresh schedules")
            return {}

    async def _do_refresh(self) -> dict[str, str]:
        if self._work_dir is None:
            logger.warning("No work_dir set, cannot refresh schedules")
            return {}
        if self._task_group is None:
            logger.warning("No task group set, cannot start/restart runners")
            return {}

        logger.debug("Starting schedule refresh")
        new_files = await self._load_from_dir(self._work_dir, self._files)
        result: dict[str, str] = {}

        # removed — files in old but not on disk any more
        for path in list(self._files):
            if path not in new_files:
                name = self._files[path].schedule.name
                self._cancel_runner(name)
                result[name] = "removed"
                del self._files[path]

        # added / updated / skipped — per file
        for path, new_entry in new_files.items():
            old_entry = self._files.get(path)
            name = new_entry.schedule.name
            if old_entry is None:
                self._start_runner(new_entry.schedule)
                result[name] = "added"
                self._files[path] = new_entry
            elif not new_entry.fresh:
                result[name] = "skipped"
            else:
                self._cancel_runner(name)
                self._start_runner(new_entry.schedule)
                result[name] = "updated"
                self._files[path] = new_entry

        logger.info(f"Schedule refresh complete: {result or 'no changes'}")
        return result

    # -- runner management ------------------------------------------------------

    def _start_runner(self, schedule: Schedule) -> None:
        """Start a perpetual runner coroutine for *schedule*, if activated here.

        A no-op when it is not activated (deliberately so): activation is a property of
        (session x schedule), so a non-activated entry stays readable in
        ``schedules`` while the right to fire it belongs to whichever Session did
        activate it.

        Approval is **not** checked here, deliberately: this method is sync (called from
        ``start_all`` and ``_do_refresh``) while the record lives on disk, and a runner
        refused at spawn time would also have to be respawned by whatever notices the
        later approval. Instead the runner starts and ``_run_one`` holds it at the gate
        before every fire, so an approval granted while it waits takes effect on the next
        due minute with no respawn, and a revocation takes effect just as directly.
        """
        if not self.is_active(schedule.name):
            logger.debug(f"Schedule {schedule.name!r} not active in this session; runner not started")
            return
        cancel_scope = anyio.CancelScope()
        self._runner_scopes[schedule.name] = cancel_scope
        self._task_group.start_soon(self._run_one, schedule, self._agent, cancel_scope, self)

    def _cancel_runner(self, name: str) -> None:
        """Cancel a running schedule by name, removing its scope."""
        scope = self._runner_scopes.pop(name, None)
        if scope is not None:
            scope.cancel()

    def _forget_schedule_file(self, task_path: str, name: str) -> None:
        """Drop an entry after run_once deleted its TASK.md (best-effort)."""
        self._files.pop(task_path, None)
        self._runner_scopes.pop(name, None)

    # -- runner coroutine (perpetual) -------------------------------------------

    @staticmethod
    def _schedule_tz() -> ZoneInfo | None:
        """Resolve the timezone cron schedules are anchored to.

        Reads the standard ``TZ`` env var, e.g. ``Asia/Shanghai``. Returns
        ``None`` when unset or invalid; the caller then falls back to
        machine-local wall time via a naive ``datetime.now()``, so no IANA
        data package (tzdata) is strictly required.
        """
        name = os.environ.get("TZ", "").strip()
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as e:
            logger.warning(f"Invalid TZ {name!r}, falling back to machine-local time: {e!r}")
            return None

    @staticmethod
    def _seconds_until_next(cron: str, *, now: datetime | None = None) -> float:
        """Seconds until the next cron fire in *local* wall time.

        Deliberately so: ``once_at`` / TASK ``cron`` fields are local clock values
        (see workspace ``schedule_manage``). Passing a Unix timestamp into
        ``croniter`` makes it treat those fields as UTC, so one-shot reminders
        on non-UTC machines fire hours late (e.g. UTC+8 → +8h).

        When the standard ``TZ`` env var is set, anchor to that zone so cron
        fields mean wall time *there* (e.g. a UTC container with
        ``TZ=Asia/Shanghai`` fires ``0 9 * * *`` at Beijing 9am). When ``TZ``
        is unset/invalid, fall back to the machine's naive local clock —
        croniter reads the naive datetime's fields directly, so behavior is
        unchanged from the default.
        """
        if now is None:
            tz = ScheduleRegistry._schedule_tz()
            now = datetime.now(tz) if tz is not None else datetime.now()
        base = now
        nxt = croniter(cron, base).get_next(datetime)
        return max(0.0, (nxt - base).total_seconds())

    @staticmethod
    async def _run_one(
        schedule: Schedule,
        agent: SessionAgent,
        cancel_scope: anyio.CancelScope,
        registry: ScheduleRegistry,
    ) -> None:
        """Perpetual coroutine that fires a schedule on its cron interval.

        If ``schedule.run_once`` is True, deletes ``TASK.md`` after one successful
        fire and exits (deliberately so: one-shot reminders must not re-fire next year).
        """
        logger.info(f"Schedule runner started: {schedule.name!r} ({schedule.cron!r}, run_once={schedule.run_once})")

        try:
            with cancel_scope:
                while True:
                    try:
                        wait = ScheduleRegistry._seconds_until_next(schedule.cron)
                        logger.debug(f"Schedule {schedule.name!r} sleeping {wait:.1f}s until next fire")
                        await ScheduleRegistry._sleep_until_due(schedule, wait)

                        # The approval gate, checked **after** the sleep and before any
                        # firing. Deliberately here rather than only at spawn time: a
                        # runner is perpetual and sleeps a whole cron interval, so the
                        # decision that matters is the one standing *now* -- this is what
                        # makes a revocation during that interval stop the fire, and an
                        # approval granted during it take effect without a respawn.
                        # Re-reads the record each round (mtime-cached), so it also sees
                        # an edit that ``_watch_dir`` has not yet turned into an
                        # ``updated`` cancel/restart.
                        if not await registry._is_approved(schedule):
                            logger.warning(
                                f"Schedule {schedule.name!r} is due but not approved for "
                                f"workspace {registry._workspace!r}; not firing "
                                f"(fire={schedule.fire!r}, tool={schedule.tool_name!r})"
                            )
                            # run_once deliberately NOT consumed: deleting TASK.md here
                            # would turn "awaiting your decision" into "the task vanished",
                            # and the user would never get to see what it wanted to run.
                            continue

                        if schedule.run_once and await ScheduleRegistry._is_held(schedule):
                            logger.warning(
                                f"Schedule {schedule.name!r} is held after a failed one-shot; "
                                "not firing until HELD.json is removed"
                            )
                            continue

                        logger.info(f"Schedule triggered: {schedule.name!r}")
                        response_kind = (
                            KIND_SCHEDULE_DISPLAY if schedule.visibility == "display" else KIND_SCHEDULE_SILENT
                        )

                        # ``turn_lock`` rather than the raw lock: a schedule-only
                        # session never compacts otherwise, and nothing would fail loudly.
                        ok = False
                        tool_effect_unknown = False
                        pending_chunks: list[AgentChunk] = []
                        async with agent.turn_lock():
                            await ScheduleRegistry._reset_schedule_context(agent)
                            try:
                                if schedule.fire == FIRE_TOOL:
                                    (
                                        pending_chunks,
                                        ok,
                                        tool_effect_unknown,
                                    ) = await ScheduleRegistry._fire_tool(schedule, agent, response_kind)
                                else:
                                    # A finished model turn is the only success. An abandoned
                                    # run has no result and must not delete a one-shot task.
                                    pending_chunks, ok = await ScheduleRegistry._fire_prompt(
                                        schedule, agent, response_kind
                                    )
                            except Exception as e:
                                ok = False
                                pending_chunks = []
                                logger.error(f"Schedule {schedule.name!r} fire failed: {e!r}")
                            # silent → never push into the next Channel turn
                            if schedule.visibility == "display" and pending_chunks:
                                agent.set_pending_schedule_chunks(pending_chunks)
                                logger.info(
                                    f"Schedule {schedule.name!r} response stored "
                                    f"({len(pending_chunks)} chunks, visibility=display)"
                                )
                            else:
                                logger.info(
                                    f"Schedule {schedule.name!r} completed "
                                    f"(visibility={schedule.visibility!r}, "
                                    f"fire={schedule.fire!r}, "
                                    f"ok={ok}, "
                                    f"chunks={len(pending_chunks)}, not pending)"
                                )

                        if schedule.run_once:
                            if ok:
                                await ScheduleRegistry._clear_hold(schedule)
                                await ScheduleRegistry._consume_run_once(schedule, registry)
                                break
                            hold_status = "uncertain" if tool_effect_unknown else ScheduleRegistry._hold_status(agent)
                            await ScheduleRegistry._write_hold(schedule, hold_status)
                            logger.error(
                                f"Schedule {schedule.name!r} one-shot {hold_status}; TASK.md kept "
                                "and this runner will not fire it again until HELD.json is removed"
                            )
                            continue
                    except Exception as e:
                        logger.error(f"Error processing schedule {schedule.name!r}: {e!r}")
        finally:
            logger.info(f"Schedule runner stopped: {schedule.name!r}")

    @staticmethod
    async def _sleep_until_due(schedule: Schedule, wait: float) -> None:
        """Sleep *wait* seconds; a one-shot also wakes early for a ``RETRY`` marker.

        The marker is consumed here, so one retry request buys exactly one early wake. A
        marker already on disk (a retry requested while no runner was alive) wakes the first
        sleep immediately. Gates after the wake (approval, hold) still apply as usual.
        """
        if not schedule.run_once or not schedule.task_path:
            await anyio.sleep(wait)
            return
        marker = anyio.Path(schedule.task_path).parent / RETRY_FILE
        deadline = anyio.current_time() + wait
        while True:
            if await marker.is_file():
                with suppress(OSError):
                    await marker.unlink(missing_ok=True)
                logger.info(f"Schedule {schedule.name!r} woken early by a retry request")
                return
            remaining = deadline - anyio.current_time()
            if remaining <= 0:
                return
            await anyio.sleep(min(remaining, _RETRY_POLL_SECONDS))

    @staticmethod
    async def _reset_schedule_context(agent: SessionAgent) -> None:
        """Before each scheduled fire, truncate the scheduler session's history
        down to the system line only.

        A scheduler session is reused per workspace over a long period, so the
        messages from the previous run (the list it read, its conclusions) stay
        in the context and contaminate the next one -- a later check can carry
        over the previous run's list and never read the current one at all. Truncating before every fire is equivalent
        to "open a new session each time and clear it when done"; any state that
        has to cross runs goes through files in the workspace instead of relying
        on session history.
        """
        async with agent._conversation:
            if len(agent._conversation.messages) > 1:
                agent._conversation.truncate_to(1)
                await agent._conversation.commit()

    @staticmethod
    async def _fire_prompt(
        schedule: Schedule,
        agent: SessionAgent,
        response_kind: str,
    ) -> tuple[list[AgentChunk], bool]:
        """Default path: TASK body as user message → agent loop (LLM).

        The bool is whether the run finished with no unknown external effect.
        A prompt turn that returns without a terminal result is not success.
        A finished model turn that still has an uncertain effect is not success
        either: a one-shot task stays on disk and is not fired again.
        """
        user_msg = with_kind(
            {"role": "user", "content": schedule.task_content},
            KIND_SCHEDULE_SILENT,
        )
        pending_chunks: list[AgentChunk] = []
        run = agent.run_streamed(user_msg, response_kind=response_kind)
        async with aclosing(run) as chunks:
            async for chunk in chunks:
                pending_chunks.append(chunk)
                logger.debug(f"Schedule chunk: content={chunk.content!r}, reasoning={chunk.reasoning!r}")
        finished = run.result
        return (
            pending_chunks,
            finished is not None and finished.is_complete and not finished.uncertain_effects,
        )

    @staticmethod
    def _schedule_runtime(agent: SessionAgent) -> Any:
        """Bind this Session's workspace for a direct tool fire.

        ``_fire_tool`` does not enter ``SessionAgent.run``. Workspace tools
        resolve paths from the runtime context and otherwise fall back to the
        capability pack.
        """
        workspace = getattr(agent, "_workspace_path", None)
        agent_dir = getattr(agent, "_agent_path", None)
        session_id = getattr(agent, "session_id", "")
        if not isinstance(session_id, str):
            session_id = ""
        return runtime_scope(
            session_id=session_id,
            workspace=str(workspace) if workspace else "",
            agent=str(agent_dir) if agent_dir else "",
        )

    @staticmethod
    def _hold_path(schedule: Schedule) -> anyio.Path | None:
        if not schedule.task_path:
            return None
        return anyio.Path(schedule.task_path).parent / "HELD.json"

    @staticmethod
    async def _is_held(schedule: Schedule) -> bool:
        path = ScheduleRegistry._hold_path(schedule)
        if path is None:
            return False
        return await path.is_file()

    @staticmethod
    def _hold_status(agent: SessionAgent) -> str:
        """``uncertain`` when this fire left an unknown effect, else ``failed``.

        The user row written by the prompt path carries ``turn_effects``. A
        pre-effect failure has no such row, so the hold stays ``failed``.
        """
        messages = getattr(getattr(agent, "_conversation", None), "messages", None)
        if not isinstance(messages, list):
            return "failed"
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            effects = message.get(TURN_EFFECTS_KEY)
            if isinstance(effects, list) and any(
                isinstance(item, dict) and item.get("certainty") == "uncertain" for item in effects
            ):
                return "uncertain"
            if message.get("role") == "user":
                return "failed"
        return "failed"

    @staticmethod
    async def _write_hold(schedule: Schedule, status: str = "failed") -> None:
        """Keep a one-shot from firing again until the file is removed.

        ``failed`` is a pre-effect failure. ``uncertain`` means the model turn
        finished but an external effect is not known; that is not success and
        must not be retried on the next tick.
        """
        path = ScheduleRegistry._hold_path(schedule)
        if path is None:
            logger.warning(f"run_once schedule {schedule.name!r} has no task_path; cannot record the hold")
            return
        with anyio.CancelScope(shield=True):
            try:
                await path.parent.mkdir(parents=True, exist_ok=True)
                await path.write_text(
                    json.dumps({"status": status}, ensure_ascii=False),
                    encoding="utf-8",
                )
                logger.error(f"Schedule {schedule.name!r} held at {path} status={status}")
            except Exception as e:
                logger.error(f"Schedule {schedule.name!r} failed to write hold: {e!r}")

    @staticmethod
    async def _clear_hold(schedule: Schedule) -> None:
        path = ScheduleRegistry._hold_path(schedule)
        if path is None:
            return
        with anyio.CancelScope(shield=True):
            with suppress(OSError):
                await path.unlink(missing_ok=True)

    @staticmethod
    async def _fire_tool(
        schedule: Schedule,
        agent: SessionAgent,
        response_kind: str,
    ) -> tuple[list[AgentChunk], bool, bool]:
        """Direct tool invocation — no LLM.

        Deliberately so: a fire of the scheduled-reminder kind must not depend
        on the model voluntarily emitting tool_calls out of the prose or
        pseudocode in a TASK body.

        Returns ``(chunks, succeeded, effect_unknown)``. ``effect_unknown`` is True when the
        tool body was entered and raised: we cannot know whether its effect happened, so the
        caller holds a one-shot as ``uncertain``. A failure before the body ran (tool not
        found, arguments that do not fit its signature) is a plain failure.
        """
        await agent.reload_tools()
        tool_name = schedule.tool_name.strip()
        args = dict(schedule.tool_args)
        logger.info(f"Schedule tool fire: {schedule.name!r} → {tool_name!r}({args!r})")

        chunks: list[AgentChunk] = []
        succeeded = False
        effect_unknown = False
        async with agent._conversation:
            agent._conversation.add(
                with_kind(
                    {
                        "role": "user",
                        "content": (
                            f"[schedule tool] {schedule.name}: call {tool_name}"
                            + (f"\n{schedule.task_content}" if schedule.task_content else "")
                        ),
                    },
                    KIND_SCHEDULE_SILENT,
                )
            )
            await agent._conversation.commit()

            func = agent._tool_registry.get(tool_name) if tool_name else None
            if func is None:
                result = f"Error: Tool {tool_name!r} not found"
                logger.error(f"Schedule {schedule.name!r}: {result}")
            elif (arg_error := ScheduleRegistry._argument_error(func, args)) is not None:
                result = f"Error executing tool {tool_name!r}: {arg_error}"
                logger.error(f"Schedule {schedule.name!r}: {result}")
            else:
                try:
                    ai_socket = getattr(getattr(agent, "_ai_client", None), "ai_socket", "")
                    # Direct tool fire does not go through SessionAgent.run, so the
                    # workspace tools read would otherwise fall back to the pack.
                    with ScheduleRegistry._schedule_runtime(agent), tool_ai_socket_scope(ai_socket):
                        raw = await func(**args)
                    result = str(raw)
                    succeeded = True
                    logger.info(f"Schedule tool result ({tool_name!r}): {result[:1000]!r}")
                except Exception as e:
                    effect_unknown = True
                    result = f"Error executing tool {tool_name!r}: {e}"
                    logger.error(f"Schedule {schedule.name!r} tool error: {e!r}")

            # ``tool_name`` / ``tool_args`` come from the same source as the
            # ``reasoning`` text. The consumer does not pick the name and
            # arguments back out of the text with a regex, so not filling
            # these in here would degrade a scheduled tool fire into a nameless
            # ``?`` on the card.
            args_json = json.dumps(args, ensure_ascii=False)
            chunks.append(
                AgentChunk(
                    reasoning=f"[Tool Call: {tool_name}({args_json})]",
                    kind=REASONING_KIND_TOOL_CALL,
                    tool_name=tool_name,
                    tool_args=args_json,
                )
            )
            chunks.append(
                AgentChunk(
                    reasoning=f"[Tool Result: {result[:1000]}]",
                    kind=REASONING_KIND_TOOL_RESULT,
                    tool_name=tool_name,
                )
            )
            if schedule.visibility == "display":
                chunks.append(AgentChunk(content=result[:2000]))

            # Do not invent OpenAI tool_calls rows — they can confuse later AI turns.
            # A failed fire must not be recorded as ``ok``. Silent success keeps
            # the short receipt; silent failure keeps the error text.
            agent._conversation.add(
                with_kind(
                    {
                        "role": "assistant",
                        "content": (
                            f"[schedule tool {tool_name}] ok"
                            if succeeded and schedule.visibility != "display"
                            else f"[schedule tool {tool_name}] {result[:3500]}"
                        ),
                    },
                    response_kind,
                )
            )
            await agent._conversation.commit()

        return chunks, succeeded, effect_unknown

    @staticmethod
    def _argument_error(func: Any, args: dict[str, Any]) -> str | None:
        """Why *args* cannot be passed to *func*, or ``None`` when they fit (or cannot be checked).

        Checked before the call so that "the tool never started" is told apart from "the tool
        started and raised": only the latter leaves an unknown effect (see ``_fire_tool``).
        """
        try:
            signature = inspect.signature(func)
        except (TypeError, ValueError):
            return None
        try:
            signature.bind(**args)
        except TypeError as e:
            return str(e)
        return None

    @staticmethod
    async def _consume_run_once(schedule: Schedule, registry: ScheduleRegistry) -> None:
        """Delete TASK.md for a run_once schedule after a successful fire."""
        path_str = schedule.task_path
        if not path_str:
            logger.warning(f"run_once schedule {schedule.name!r} has no task_path; cannot delete")
            return
        path = anyio.Path(path_str)
        with anyio.CancelScope(shield=True):
            try:
                if await path.exists():
                    await path.unlink()
                    parent = path.parent
                    with suppress(OSError):
                        await parent.rmdir()
                    logger.info(f"run_once schedule {schedule.name!r} removed {path_str!r}")
                else:
                    logger.warning(f"run_once schedule {schedule.name!r}: {path_str!r} already gone")
            except Exception as e:
                logger.error(f"run_once cleanup failed for {schedule.name!r}: {e!r}")
            finally:
                registry._forget_schedule_file(path_str, schedule.name)

    # -- disk loading -----------------------------------------------------------

    @staticmethod
    async def _load_from_dir(
        schedules_dir: Path,
        old_files: dict[str, ScheduleEntry] | None = None,
    ) -> dict[str, ScheduleEntry]:
        """Scan and parse all schedule ``TASK.md`` files.

        If *old_files* is provided, files whose hash matches the stored
        value are preserved (copied from *old_files* with ``fresh=False``)
        instead of re-parsed.

        Returns ``{file_path: ScheduleEntry}`` for all current files.
        """
        files: dict[str, ScheduleEntry] = {}
        sched_anyio = anyio.Path(str(schedules_dir))

        try:
            sched_dir_exists = await sched_anyio.is_dir()
        except Exception as e:
            logger.warning(f"Cannot access schedules directory {schedules_dir!r}: {e!r}")
            return files
        if not sched_dir_exists:
            logger.warning(f"Schedules directory not found: {schedules_dir!r}")
            return files

        async for task_dir in sched_anyio.iterdir():
            try:
                task_dir_anyio = anyio.Path(str(task_dir))
                if not await task_dir_anyio.is_dir():
                    continue
                task_file = task_dir_anyio / "TASK.md"
                if not await task_file.exists():
                    continue

                content = await task_file.read_text(encoding="utf-8")
                file_hash = hashlib.sha256(content.encode()).hexdigest()
                str_path = str(task_file)

                if old_files is not None and str_path in old_files and old_files[str_path].file_hash == file_hash:
                    logger.debug(f"Skipping unchanged file: {task_file!r}")
                    old = old_files[str_path]
                    files[str_path] = ScheduleEntry(file_hash=old.file_hash, schedule=old.schedule, fresh=False)
                    continue

                header, body = parse_yaml_header(content)
                if header is None:
                    logger.warning(f"No valid YAML header in {task_file!r}, skipping")
                    continue

                name = header.get("name")
                cron = header.get("cron")
                if not name or not cron:
                    logger.warning(f"Missing 'name' or 'cron' in {task_file!r} header, skipping")
                    continue

                try:
                    croniter(cron)
                except (ValueError, Exception) as e:
                    logger.error(f"Invalid cron expression for schedule {name!r}: {e!r}")
                    continue

                raw_visibility = header.get("visibility", "display")
                visibility = str(raw_visibility).strip().casefold() if isinstance(raw_visibility, str) else "display"
                if visibility not in {"display", "silent"}:
                    logger.warning(f"Invalid visibility {raw_visibility!r} in {task_file!r}, defaulting to 'display'")
                    visibility = "display"

                raw_once = header.get("run_once", False)
                if isinstance(raw_once, str):
                    run_once = raw_once.strip().casefold() in {"1", "true", "yes", "on"}
                else:
                    run_once = bool(raw_once)

                raw_fire = header.get("fire", FIRE_PROMPT)
                fire = str(raw_fire).strip().casefold() if isinstance(raw_fire, str) else FIRE_PROMPT
                if fire not in {FIRE_PROMPT, FIRE_TOOL}:
                    logger.warning(f"Invalid fire {raw_fire!r} in {task_file!r}, defaulting to {FIRE_PROMPT!r}")
                    fire = FIRE_PROMPT

                tool_name = ""
                tool_args: dict[str, Any] = {}
                if fire == FIRE_TOOL:
                    raw_tool = header.get("tool") or header.get("tool_name") or ""
                    tool_name = str(raw_tool).strip()
                    raw_args = header.get("tool_args", {})
                    if isinstance(raw_args, dict):
                        tool_args = dict(raw_args)
                    elif isinstance(raw_args, str) and raw_args.strip():
                        try:
                            parsed = json.loads(raw_args)
                        except json.JSONDecodeError as e:
                            logger.error(f"Invalid tool_args JSON for schedule {name!r} in {task_file!r}: {e!r}")
                            continue
                        if not isinstance(parsed, dict):
                            logger.error(
                                f"tool_args for schedule {name!r} must be a JSON object, got {type(parsed).__name__}"
                            )
                            continue
                        tool_args = parsed
                    else:
                        tool_args = {}
                    if not tool_name:
                        logger.error(f"fire=tool schedule {name!r} in {task_file!r} missing 'tool'; skipping")
                        continue

                schedule = Schedule(
                    name=str(name),
                    cron=str(cron),
                    task_content=body.strip(),
                    visibility=visibility,
                    run_once=run_once,
                    task_path=str_path,
                    fire=fire,
                    tool_name=tool_name,
                    tool_args=tool_args,
                )
                files[str_path] = ScheduleEntry(file_hash=file_hash, schedule=schedule, fresh=True)
                logger.debug(
                    f"Loaded schedule: {name!r} (cron: {cron!r}, visibility: {visibility!r}, "
                    f"run_once={run_once}, fire={fire!r}" + (f", tool={tool_name!r}" if fire == FIRE_TOOL else "") + ")"
                )
            except Exception as e:
                logger.error(f"Failed to load schedule from {task_dir!r}: {e!r}")
                continue

        logger.info(f"Loaded {len(files)} schedule(s) from {schedules_dir!r}")
        return files
