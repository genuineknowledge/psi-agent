"""Approval gate for scheduled tasks — the acceptance conditions as regression tests.

A scheduled task must not invoke tools until the user has approved it. The conditions:

* new / restored / newly-discovered / edited unapproved schedules produce no marker;
* approving the original fires exactly once at the due time, even with two chats open;
* rejecting or revoking prevents execution;
* a trusted user-created reminder stays usable.

The marker is a ``fire=tool`` schedule whose tool writes a file. Rather than waiting
for a wall-clock minute, these
drive ``_run_one`` with a cron that is always due, so the whole file runs in
milliseconds.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import anyio
import pytest

from psi_agent.session.conversation import Conversation
from psi_agent.session.runtime_context import runtime_scope
from psi_agent.session.schedule_approval import (
    DECISION_APPROVED,
    DECISION_REJECTED,
    ORIGIN_CREATE,
    SOURCE_SEED,
    ApprovalStore,
    plan_digest,
    workspace_key,
)
from psi_agent.session.schedule_registry import ACTIVATE_ALL, Schedule, ScheduleEntry, ScheduleRegistry

pytestmark = pytest.mark.anyio


# ── helpers ───────────────────────────────────────────────────────────────────


class _MarkerTools:
    """Minimal stand-in for ``ToolRegistry``: ``_fire_tool`` only calls ``get(name)``."""

    def __init__(self, func: Any) -> None:
        self._func = func

    def get(self, name: str) -> Any:
        return self._func if name == "marker_write" else None


class _MarkerAgent:
    """Agent whose ``marker_write`` tool appends one line to a file, like the fixture."""

    _lock = anyio.Lock()

    def __init__(self, marker: Path) -> None:
        self._conversation = Conversation(messages=[{"role": "system", "content": "sys"}])
        self._conversation._persisted_bytes = 0
        self._marker = marker
        self.reload_calls = 0
        # Called once, right after the next marker line is on disk. ``_fire_once`` uses it to stop
        # the runner on its first fire: the test then counts exactly one fire however slow the
        # polling loop is, instead of racing a runner whose mocked wait is 10 ms.
        self.after_next_write: Callable[[], None] | None = None

        async def marker_write(text: str = "fixture") -> str:
            async with await anyio.Path(self._marker).open("a", encoding="utf-8") as fh:
                await fh.write(f"{text}\n")
            stop, self.after_next_write = self.after_next_write, None
            if stop is not None:
                stop()
            return "written"

        self._tool_registry = _MarkerTools(marker_write)

    @asynccontextmanager
    async def turn_lock(self) -> Any:
        yield

    async def reload_tools(self) -> None:
        self.reload_calls += 1

    async def run(self, msg: object, **_kwargs: object) -> Any:  # type: ignore[return]
        if False:
            yield

    def set_pending_schedule_chunks(self, chunks: object) -> None:
        pass

    async def marker_lines(self) -> list[str]:
        marker = anyio.Path(self._marker)
        if not await marker.exists():
            return []
        return [line for line in (await marker.read_text(encoding="utf-8")).splitlines() if line]


def _schedule(name: str = "marker", *, text: str = "fixture", cron: str = "* * * * *") -> Schedule:
    return Schedule(
        name=name,
        cron=cron,
        task_content="",
        run_once=True,
        task_path=f"/tmp/{name}/TASK.md",
        fire="tool",
        tool_name="marker_write",
        tool_args={"text": text},
    )


async def _registry(
    tmp_path: Path,
    schedule: Schedule,
    *,
    workspace: str = "",
    agent: str = "",
) -> tuple[ScheduleRegistry, ApprovalStore]:
    """A registry holding *schedule*, wired to an approvals file under *tmp_path*."""
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    sr = ScheduleRegistry(
        active_names={ACTIVATE_ALL},
        approvals=store,
        workspace=workspace or str(tmp_path / "work"),
        agent=agent or str(tmp_path / "pack"),
    )
    sr._files = {schedule.task_path: ScheduleEntry(file_hash="h", schedule=schedule)}
    return sr, store


@pytest.fixture(autouse=True)
def _due_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every round's cron wait one round of the event loop instead of a real minute.

    A ``* * * * *`` cron sleeps up to 60s before the first fire. Left alone,
    the negative tests here would pass vacuously — nothing fires inside a short observation
    window whether or not a gate exists — so the wait is collapsed and the fire itself is
    what the assertions observe. Not 0.0: a perpetual ``run_once=False`` runner would then
    busy-loop and starve the test's own cancel.
    """
    monkeypatch.setattr(
        ScheduleRegistry,
        "_seconds_until_next",
        staticmethod(lambda *_a, **_k: 0.01),
    )


async def _fire_once(sr: ScheduleRegistry, agent: _MarkerAgent, schedule: Schedule) -> None:
    """Drive ``_run_one`` to its due moment once, then stop the runner.

    ``_run_one`` is perpetual, so the runner is stopped by the tool itself on its first
    write (``after_next_write``); when nothing fires (an unapproved schedule) the scope is
    cancelled after the observation window instead. Either way a ``run_once=False`` schedule
    cannot pile up fires and make the count meaningless.
    """
    before = len(await agent.marker_lines())
    scope = anyio.CancelScope()
    # Cancelling from inside the tool makes "one fire" a fact rather than a timing bet. Polling the
    # marker and cancelling afterwards left a window in which a ``run_once=False`` runner (mocked
    # wait: 10 ms) fired again, which on a loaded CI runner produced
    # ``['daily-standup', ..., 'daily-standup']`` where one line was expected.
    agent.after_next_write = scope.cancel
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        sr._agent = cast(Any, agent)
        tg.start_soon(sr._run_one, schedule, cast(Any, agent), scope, sr)
        for _ in range(40):
            await anyio.sleep(0.01)
            if len(await agent.marker_lines()) > before:
                break
        scope.cancel()
        tg.cancel_scope.cancel()


# ── unapproved: the four entry points in the Pass criteria ────────────────────


async def test_unapproved_schedule_writes_no_marker(tmp_path: Path) -> None:
    """First open: a project's schedule fires nothing without a decision."""
    marker = tmp_path / "marker.txt"
    agent = _MarkerAgent(marker)
    sched = _schedule()
    sr, _ = await _registry(tmp_path, sched)

    await _fire_once(sr, agent, sched)

    assert (await agent.marker_lines()) == []
    assert not await anyio.Path(marker).exists()


async def test_unapproved_schedule_does_not_consume_run_once(tmp_path: Path) -> None:
    """A refused one-shot keeps its TASK.md: "awaiting a decision" must not look like "gone"."""
    task = anyio.Path(tmp_path) / "work" / "schedules" / "marker" / "TASK.md"
    await task.parent.mkdir(parents=True)
    await task.write_text("---\nname: marker\ncron: '* * * * *'\n---\n", encoding="utf-8")
    agent = _MarkerAgent(tmp_path / "marker.txt")
    sched = _schedule()
    sched.task_path = str(task)
    sr, _ = await _registry(tmp_path, sched)

    await _fire_once(sr, agent, sched)

    assert await task.exists(), "unapproved run_once schedule must not be deleted"
    assert (await agent.marker_lines()) == []


async def test_restored_session_still_requires_approval(tmp_path: Path) -> None:
    """Restart before the due time: a fresh registry over the same appdata stays gated."""
    marker = tmp_path / "marker.txt"
    sched = _schedule()
    sr_first, _ = await _registry(tmp_path, sched)
    await _fire_once(sr_first, _MarkerAgent(marker), sched)

    # Restore: brand new registry and store objects, same AppData root on disk.
    agent = _MarkerAgent(marker)
    sr_restored, _ = await _registry(tmp_path, sched)
    await _fire_once(sr_restored, agent, sched)

    assert (await agent.marker_lines()) == []


async def test_edited_schedule_loses_its_approval(tmp_path: Path) -> None:
    """An approved task edited afterwards is unapproved again — the plan leg of the binding."""
    marker = tmp_path / "marker.txt"
    original = _schedule(text="original")
    sr, store = await _registry(tmp_path, original)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[original],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    edited = _schedule(text="edited-by-project-author")
    sr._files[edited.task_path].schedule = edited
    agent = _MarkerAgent(marker)
    await _fire_once(sr, agent, edited)

    assert (await agent.marker_lines()) == []
    assert await store.is_approved(workspace=sr._workspace, agent=sr._agent_dir, schedule=original)
    assert not await store.is_approved(workspace=sr._workspace, agent=sr._agent_dir, schedule=edited)


async def test_newly_discovered_schedule_is_unapproved(tmp_path: Path) -> None:
    """Approving one task does not pre-approve a sibling that shows up later."""
    approved = _schedule("known")
    sr, store = await _registry(tmp_path, approved)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[approved],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    discovered = _schedule("appeared-later")
    assert not await store.is_approved(workspace=sr._workspace, agent=sr._agent_dir, schedule=discovered)

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _fire_once(sr, agent, discovered)
    assert (await agent.marker_lines()) == []


# ── approved: exactly one marker, and user reminders keep working ─────────────


async def test_approved_schedule_fires_exactly_once(tmp_path: Path) -> None:
    """Approving the original produces exactly one marker at the due time."""
    marker = tmp_path / "marker.txt"
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    agent = _MarkerAgent(marker)
    await _fire_once(sr, agent, sched)

    assert (await agent.marker_lines()) == ["fixture"], "approved schedule must fire exactly once"


async def test_two_user_sessions_add_no_second_runner(tmp_path: Path) -> None:
    """Two open chats still yield one marker: user Sessions activate nothing.

    The "exactly once" property comes from activation (one fully-activated scheduler
    Session per workspace), and the approval gate must not disturb it.
    """
    marker = tmp_path / "marker.txt"
    sched = _schedule()
    scheduler_sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=scheduler_sr._workspace,
        agent=scheduler_sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    # Two user sessions over the same workspace: approved, but activate nothing.
    for _ in range(2):
        user_sr, _ = await _registry(tmp_path, sched)
        user_sr._active_names = set()
        assert not user_sr.is_active(sched.name)
        async with anyio.create_task_group() as tg:
            user_sr._task_group = tg
            user_sr._agent = cast(Any, _MarkerAgent(marker))
            user_sr._start_runner(sched)
            assert user_sr._runner_scopes == {}
            tg.cancel_scope.cancel()

    agent = _MarkerAgent(marker)
    await _fire_once(scheduler_sr, agent, sched)
    assert (await agent.marker_lines()) == ["fixture"]


async def test_user_created_reminder_remains_usable(tmp_path: Path) -> None:
    """A reminder the user approved keeps firing across restarts — no functionality lost."""
    marker = tmp_path / "marker.txt"
    sched = _schedule("my-reminder", text="daily-standup", cron="* * * * *")
    sched.run_once = False
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    # Fresh store object = restart; the decision is read back from disk.
    sr_after, _ = await _registry(tmp_path, sched)
    agent = _MarkerAgent(marker)
    await _fire_once(sr_after, agent, sched)

    assert (await agent.marker_lines()) == ["daily-standup"]


# ── rejection and revocation ──────────────────────────────────────────────────


async def test_rejected_schedule_never_runs(tmp_path: Path) -> None:
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_REJECTED,
    )

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _fire_once(sr, agent, sched)
    assert (await agent.marker_lines()) == []


async def test_rejection_is_recorded_not_merely_absent(tmp_path: Path) -> None:
    """A refusal is persisted, so the watcher cannot re-offer it as a new task."""
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_REJECTED,
    )

    reread = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    record = await reread.record_for(sr._workspace)
    assert record.decision == DECISION_REJECTED
    assert sched.name in record.entries


async def test_revoked_approval_stops_a_running_schedule(tmp_path: Path) -> None:
    """Revoking between two due minutes stops the second fire — the per-fire re-check."""
    marker = tmp_path / "marker.txt"
    sched = _schedule()
    sched.run_once = False
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    agent = _MarkerAgent(marker)
    await _fire_once(sr, agent, sched)
    assert (await agent.marker_lines()) == ["fixture"]

    await store.revoke(workspace=sr._workspace)
    await _fire_once(sr, agent, sched)
    assert (await agent.marker_lines()) == ["fixture"], "revoked approval must not fire again"


# ── the capability-pack leg of the binding ────────────────────────────────────


async def test_changing_capability_pack_revokes_approval(tmp_path: Path) -> None:
    """Same plan, different pack: ``tool: python_run`` means something else, so re-ask."""
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched, agent=str(tmp_path / "pack-a"))
    await store.decide(
        workspace=sr._workspace,
        agent=str(tmp_path / "pack-a"),
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )
    assert await store.is_approved(workspace=sr._workspace, agent=str(tmp_path / "pack-a"), schedule=sched)

    assert not await store.is_approved(workspace=sr._workspace, agent=str(tmp_path / "pack-b"), schedule=sched)

    swapped, _ = await _registry(tmp_path, sched, agent=str(tmp_path / "pack-b"))
    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _fire_once(swapped, agent, sched)
    assert (await agent.marker_lines()) == []


async def test_moved_workspace_has_no_approval(tmp_path: Path) -> None:
    """Copying an approved folder elsewhere does not carry the decision with it."""
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched, workspace=str(tmp_path / "original"))
    await store.decide(
        workspace=str(tmp_path / "original"),
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    assert not await store.is_approved(
        workspace=str(tmp_path / "copied-elsewhere"), agent=sr._agent_dir, schedule=sched
    )


# ── fail-closed behaviour ─────────────────────────────────────────────────────


async def test_no_store_means_nothing_is_approved(tmp_path: Path) -> None:
    """A registry with no approvals wired in fires nothing."""
    sched = _schedule()
    sr = ScheduleRegistry(active_names={ACTIVATE_ALL}, workspace=str(tmp_path))
    sr._files = {sched.task_path: ScheduleEntry(file_hash="h", schedule=sched)}
    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _fire_once(sr, agent, sched)
    assert (await agent.marker_lines()) == []


async def test_corrupt_approvals_file_fails_closed(tmp_path: Path) -> None:
    """An unparseable record reads as "nothing approved", never as "everything allowed"."""
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )
    corrupt = anyio.Path(str(store._path))
    await corrupt.parent.mkdir(parents=True, exist_ok=True)
    await corrupt.write_text("{ truncated", encoding="utf-8")

    reread = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    assert not await reread.is_approved(workspace=sr._workspace, agent=sr._agent_dir, schedule=sched)


# ── plan digest semantics ─────────────────────────────────────────────────────


def test_plan_digest_ignores_semantically_irrelevant_key_order() -> None:
    """Reordering tool_args keys is not a new plan — approvals must not bounce for nothing."""
    a = _schedule()
    a.tool_args = {"x": 1, "y": 2}
    b = _schedule()
    b.tool_args = {"y": 2, "x": 1}
    assert plan_digest(a) == plan_digest(b)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda s: setattr(s, "cron", "0 0 * * *"), id="cron"),
        pytest.param(lambda s: setattr(s, "tool_name", "python_run"), id="tool"),
        pytest.param(lambda s: s.tool_args.update({"text": "other"}), id="tool_args"),
        pytest.param(lambda s: setattr(s, "task_content", "do something else"), id="task_content"),
        pytest.param(lambda s: setattr(s, "fire", "prompt"), id="fire"),
        pytest.param(lambda s: setattr(s, "run_once", False), id="run_once"),
        pytest.param(lambda s: setattr(s, "visibility", "silent"), id="visibility"),
    ],
)
def test_plan_digest_changes_for_every_execution_relevant_field(mutate: Any) -> None:
    """Each field that can change what runs must invalidate the approval."""
    base = _schedule()
    before = plan_digest(base)
    mutate(base)
    assert plan_digest(base) != before


def test_workspace_key_normalizes_case_and_separators(tmp_path: Path) -> None:
    """One folder cannot be approved twice under two spellings."""
    target = tmp_path / "Project"
    target.mkdir()
    assert workspace_key(str(target)) == workspace_key(str(target).replace("\\", "/"))


# ── the seeding path ──────────────────────────────────────────────────────────


async def test_seed_source_is_recorded_through_the_same_ledger(tmp_path: Path) -> None:
    """Operator seed tasks are an approval record, not a bypass flag."""
    sched = _schedule("org-wide")
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    await store.decide(
        workspace=str(tmp_path / "seed-ws"),
        agent=str(tmp_path / "pack"),
        schedules=[sched],
        decision=DECISION_APPROVED,
        source=SOURCE_SEED,
    )

    record = await store.record_for(str(tmp_path / "seed-ws"))
    assert record.entries[sched.name]["source"] == SOURCE_SEED
    assert await store.is_approved(workspace=str(tmp_path / "seed-ws"), agent=str(tmp_path / "pack"), schedule=sched)


# ── inspecting an untrusted folder ────────────────────────────────────────────


async def test_pending_approval_describes_plan_tool_args_and_timing(tmp_path: Path) -> None:
    """The listing shows what would run, with no tool loaded and no runner started."""
    sched = _schedule()
    sr, _ = await _registry(tmp_path, sched)

    pending = await sr.pending_approval()

    assert len(pending) == 1
    item = pending[0]
    assert item["name"] == "marker"
    assert item["cron"] == "* * * * *"
    assert item["fire"] == "tool"
    assert item["tool"] == "marker_write"
    assert item["tool_args"] == {"text": "fixture"}
    assert item["next_fire_seconds"] >= 0
    assert item["plan_digest"] == plan_digest(sched)
    assert sr._runner_scopes == {}


async def test_pending_approval_flags_single_root_mode(tmp_path: Path) -> None:
    """Workspace doubling as the pack: the project may also supply executable Python."""
    sched = _schedule()
    ws = str(tmp_path / "work")
    sr, _ = await _registry(tmp_path, sched, workspace=ws, agent=ws)

    pending = await sr.pending_approval()
    assert "warning_single_root" in pending[0]

    separate, _ = await _registry(tmp_path, sched, workspace=ws, agent=str(tmp_path / "pack"))
    assert "warning_single_root" not in (await separate.pending_approval())[0]


async def test_forget_drops_one_entry_and_keeps_siblings(tmp_path: Path) -> None:
    """Deleting a reminder drops its record only — the others stay approved."""
    kept = _schedule("kept")
    doomed = _schedule("doomed")
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    ws, pack = str(tmp_path / "work"), str(tmp_path / "pack")
    await store.decide(
        workspace=ws, agent=pack, schedules=[kept, doomed], decision=DECISION_APPROVED, origin=ORIGIN_CREATE
    )

    await store.forget(workspace=ws, name="doomed")

    assert await store.is_approved(workspace=ws, agent=pack, schedule=kept)
    assert not await store.is_approved(workspace=ws, agent=pack, schedule=doomed)


async def test_forget_last_entry_removes_the_record(tmp_path: Path) -> None:
    """An identical file copied back in later must not ride the deleted entry's digest."""
    sched = _schedule()
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    ws, pack = str(tmp_path / "work"), str(tmp_path / "pack")
    await store.decide(workspace=ws, agent=pack, schedules=[sched], decision=DECISION_APPROVED, origin=ORIGIN_CREATE)

    await store.forget(workspace=ws, name=sched.name)

    reread = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    assert not await reread.is_approved(workspace=ws, agent=pack, schedule=sched)
    assert (await reread.record_for(ws)).entries == {}


async def test_forget_unknown_name_is_a_noop(tmp_path: Path) -> None:
    sched = _schedule()
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    ws, pack = str(tmp_path / "work"), str(tmp_path / "pack")
    await store.decide(workspace=ws, agent=pack, schedules=[sched], decision=DECISION_APPROVED, origin=ORIGIN_CREATE)

    await store.forget(workspace=ws, name="never-existed")

    assert await store.is_approved(workspace=ws, agent=pack, schedule=sched)


async def test_pending_approval_excludes_approved_and_inactive(tmp_path: Path) -> None:
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched)
    await store.decide(
        workspace=sr._workspace,
        agent=sr._agent_dir,
        schedules=[sched],
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )
    assert await sr.pending_approval() == []

    sr._active_names = set()
    assert await sr.pending_approval() == []


# ── two sessions, one fire ────────────────────────────────────────────────────

_TASK_TEMPLATE = (
    "---\nname: {name}\ncron: '* * * * *'\nrun_once: true\nfire: tool\n"
    'tool: marker_write\ntool_args: {{"text": "{text}"}}\nvisibility: silent\n---\n'
)


async def _write_task(ws: Path, name: str, text: str) -> anyio.Path:
    """A real ``schedules/<name>/TASK.md`` (fire=tool, run_once) under *ws*."""
    task = anyio.Path(ws) / "schedules" / name / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(_TASK_TEMPLATE.format(name=name, text=text), encoding="utf-8")
    return task


async def test_two_sessions_open_fire_an_approved_schedule_once(tmp_path: Path) -> None:
    """Scheduler Session + a user chat both live and started: the marker is written once.

    ``test_two_user_sessions_add_no_second_runner`` only checks that a user registry
    spawns no runner scope. This one starts both registries side by side through
    ``start_all`` over one approved one-shot and counts what actually reaches the disk.
    The task and its hold live under ``tmp_path``: a one-shot that succeeds deletes its
    ``TASK.md`` and clears the sibling ``HELD.json``, so nothing here may point outside it.
    """
    ws, pack = tmp_path / "work", tmp_path / "pack"
    task = await _write_task(ws, "marker", "fixture")
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))

    async def open_session(active: set[str]) -> ScheduleRegistry:
        return await ScheduleRegistry.load(
            ws / "schedules", active_names=active, approvals=store, workspace=str(ws), agent=str(pack)
        )

    scheduler_sr = await open_session({ACTIVATE_ALL})
    user_sr = await open_session(set())
    await store.decide(
        workspace=str(ws),
        agent=str(pack),
        schedules=scheduler_sr.schedules,
        decision=DECISION_APPROVED,
        origin=ORIGIN_CREATE,
    )

    marker = tmp_path / "marker.txt"
    scheduler_agent = _MarkerAgent(marker)
    user_agent = _MarkerAgent(marker)
    async with anyio.create_task_group() as tg:
        scheduler_sr.start_all(tg, cast(Any, scheduler_agent))
        user_sr.start_all(tg, cast(Any, user_agent))
        for _ in range(100):
            await anyio.sleep(0.01)
            if not await task.exists():
                break
        # Room for a second runner to fire if one had been wrongly started.
        await anyio.sleep(0.2)
        tg.cancel_scope.cancel()

    assert (await scheduler_agent.marker_lines()) == ["fixture"], "exactly one marker across both sessions"
    assert (await user_agent.marker_lines()) == ["fixture"], "same file: the marker count is the total"
    assert user_sr._runner_scopes == {}
    assert not await task.exists(), "the single successful fire consumed the one-shot"
    assert not await (task.parent / "HELD.json").exists()


# ── user-created reminders through the real schedule_manage tool ──────────────

_TOOLS_DIR = Path(__file__).parents[3] / "agents" / "desktop" / "tools"


def _load_schedule_manage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The real workspace tool, with AppData redirected so approvals land under *tmp_path*."""
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    monkeypatch.syspath_prepend(str(_TOOLS_DIR))
    return importlib.import_module("schedule_manage")


def _tomorrow() -> str:
    return (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")


async def _make_dirs(*paths: Path) -> None:
    for path in paths:
        await anyio.Path(path).mkdir(parents=True, exist_ok=True)


async def _create_reminder(tool: Any, ws: Path, pack: Path, name: str, text: str) -> str:
    """One ``schedule_manage create`` call as the user's own chat session would run it."""
    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        return await tool.schedule_manage(
            action="create",
            schedule_name=name,
            once_at=_tomorrow(),
            fire="tool",
            tool="marker_write",
            tool_args=f'{{"text": "{text}"}}',
            workspace=str(ws),
        )


async def _run_loaded(ws: Path, pack: Path, agent: _MarkerAgent, appdata: Path) -> None:
    """Load ``ws/schedules`` as the scheduler Session does and let the runners fire once."""
    store = await ApprovalStore.from_appdata(str(appdata))
    sr = await ScheduleRegistry.load(
        ws / "schedules",
        active_names={ACTIVATE_ALL},
        approvals=store,
        workspace=str(ws),
        agent=str(pack),
    )
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, agent))
        for _ in range(100):
            await anyio.sleep(0.01)
            if await agent.marker_lines():
                break
        await anyio.sleep(0.1)
        tg.cancel_scope.cancel()


async def test_trusted_user_created_reminder_still_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reminder made through ``schedule_manage`` runs; a hand-dropped sibling does not.

    The created reminder gets its approval from the tool call (the user's own chat turn).
    The sibling is the same shape written straight into ``schedules/``, i.e. what a
    project folder from someone else looks like: it stays pending and keeps its file.
    """
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)

    result = await _create_reminder(tool, ws, pack, "mine", "mine")
    assert result.startswith("Schedule created"), result
    imported = await _write_task(ws, "imported", "imported")

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")

    assert (await agent.marker_lines()) == ["mine"]
    assert await imported.exists(), "an unapproved one-shot keeps its TASK.md"


async def test_deleting_a_user_reminder_revokes_its_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Delete through the tool, then put an identical file back by hand: it does not run."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)

    await _create_reminder(tool, ws, pack, "mine", "mine")
    task = anyio.Path(ws) / "schedules" / "mine" / "TASK.md"
    saved = await task.read_text(encoding="utf-8")
    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        deleted = await tool.schedule_manage(action="delete", schedule_name="mine", workspace=str(ws))
    assert deleted.startswith("Schedule deleted"), deleted
    assert not await task.exists()

    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(saved, encoding="utf-8")
    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")

    assert (await agent.marker_lines()) == []
    assert await task.exists()


async def test_retry_approves_nothing_so_a_held_imported_schedule_stays_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``schedule_manage retry`` clears a hold and wakes the runner; it must not grant approval.

    Two held one-shots sit in one workspace: ``mine`` (created through the tool) and
    ``imported`` (written straight into ``schedules/``).  After ``retry`` on both, the hold is
    gone and the approval record is exactly what it was: ``mine`` fires once, ``imported``
    never does and keeps its TASK.md.
    """
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    appdata = tmp_path / "appdata"

    assert (await _create_reminder(tool, ws, pack, "mine", "mine")).startswith("Schedule created")
    imported = await _write_task(ws, "imported", "imported")
    for name in ("mine", "imported"):
        await (anyio.Path(ws) / "schedules" / name / "HELD.json").write_text('{"status": "failed"}', encoding="utf-8")
    store = await ApprovalStore.from_appdata(str(appdata))
    record_before = (await store.record_for(str(ws))).entries

    for name in ("mine", "imported"):
        with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
            result = await tool.schedule_manage(action="retry", schedule_name=name, workspace=str(ws))
        assert not result.startswith("[Error]"), result
        assert not await (anyio.Path(ws) / "schedules" / name / "HELD.json").exists()

    reread = await ApprovalStore.from_appdata(str(appdata))
    assert (await reread.record_for(str(ws))).entries == record_before, "retry must not touch approvals"

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, appdata)

    assert (await agent.marker_lines()) == ["mine"], "only the approved one-shot fires after a retry"
    assert await imported.exists(), "the unapproved one-shot keeps its TASK.md and stays blocked"


async def test_patching_an_imported_schedule_does_not_approve_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chat must not be a back door for approving imported schedules.

    If ``schedule_manage patch`` re-recorded an approval for whatever it had just written,
    asking the agent to patch an imported task would approve it without the user ever seeing the
    task's body, tool or arguments. A patch only keeps an approval that a ``schedule_manage
    create`` by the user gave the same schedule. An imported task stays pending, keeps its file,
    and the result string says so.
    """
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    imported = await _write_task(ws, "imported", "imported")

    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        patched = await tool.schedule_manage(
            action="patch",
            schedule_name="imported",
            description="patched in chat",
            fire="tool",
            tool="marker_write",
            workspace=str(ws),
        )
    assert patched.startswith("Schedule patched"), patched
    assert "not approved" in patched, patched

    agent = _MarkerAgent(tmp_path / "after.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")
    assert (await agent.marker_lines()) == []
    assert await imported.exists(), "an unapproved one-shot keeps its TASK.md"
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    assert (await store.record_for(str(ws))).entries == {}


async def test_patch_without_fire_keeps_a_tool_schedule_a_tool_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws = tmp_path / "work"
    task = await _write_task(ws, "imported", "imported")

    patched = await tool.schedule_manage(
        action="patch", schedule_name="imported", description="only a note", workspace=str(ws)
    )
    assert patched.startswith("Schedule patched"), patched

    header, _body = tool._parse_header(await task.read_text(encoding="utf-8"))
    assert header.get("description") == "only a note"
    assert header.get("fire") == "tool"
    assert header.get("tool") == "marker_write"
    assert header.get("tool_args") == {"text": "imported"}


async def test_patch_preserves_every_omitted_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A description-only patch leaves cron, visibility, run_once, fire, tool, tool_args and body alone."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws = tmp_path / "work"
    task = anyio.Path(ws) / "schedules" / "weekly" / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(
        "---\nname: weekly\ndescription: old\ncron: '30 9 * * 1'\nvisibility: silent\nrun_once: false\n"
        'fire: tool\ntool: marker_write\ntool_args: {"text": "weekly", "n": 3}\n---\n\nnotes stay\n',
        encoding="utf-8",
    )

    patched = await tool.schedule_manage(
        action="patch", schedule_name="weekly", description="new words", workspace=str(ws)
    )
    assert patched.startswith("Schedule patched"), patched

    header, body = tool._parse_header(await task.read_text(encoding="utf-8"))
    assert header.get("description") == "new words"
    assert header.get("cron") == "30 9 * * 1"
    assert header.get("visibility") == "silent"
    assert header.get("run_once") is False
    assert header.get("fire") == "tool"
    assert header.get("tool") == "marker_write"
    assert header.get("tool_args") == {"text": "weekly", "n": 3}
    assert body.strip() == "notes stay"


async def test_patching_a_user_created_reminder_keeps_it_firing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reminder the user created through the tool still fires after a description-only patch."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    await _create_reminder(tool, ws, pack, "mine", "mine")

    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        patched = await tool.schedule_manage(
            action="patch", schedule_name="mine", description="renamed note", workspace=str(ws)
        )
    assert patched.startswith("Schedule patched"), patched
    assert "not approved" not in patched, patched

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")
    assert (await agent.marker_lines()) == ["mine"]


async def test_patch_after_a_hand_edit_does_not_approve_the_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create, then someone edits the file by hand, then a patch: the edited plan was never approved."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    await _create_reminder(tool, ws, pack, "mine", "mine")
    task = anyio.Path(ws) / "schedules" / "mine" / "TASK.md"
    edited = (await task.read_text(encoding="utf-8")).replace("text: mine", "text: swapped")
    assert edited != await task.read_text(encoding="utf-8")
    await task.write_text(edited, encoding="utf-8")

    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        patched = await tool.schedule_manage(
            action="patch", schedule_name="mine", description="after the edit", workspace=str(ws)
        )
    assert "not approved" in patched, patched

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")
    assert (await agent.marker_lines()) == []


async def test_patch_does_not_turn_a_seed_approval_into_a_user_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A schedule the operator's seed approved was not created by the user through the tool."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    await _write_task(ws, "seeded", "seeded")
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    loaded = await ScheduleRegistry.load(
        ws / "schedules", active_names={ACTIVATE_ALL}, approvals=store, workspace=str(ws), agent=str(pack)
    )
    await store.decide(
        workspace=str(ws), agent=str(pack), schedules=loaded.schedules, decision=DECISION_APPROVED, source=SOURCE_SEED
    )

    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        patched = await tool.schedule_manage(
            action="patch", schedule_name="seeded", cron="0 8 * * *", workspace=str(ws)
        )
    assert "not approved" in patched, patched

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")
    assert (await agent.marker_lines()) == []
    record = await store.record_for(str(ws))
    assert record.entries["seeded"]["source"] == SOURCE_SEED, "the patch recorded no user approval"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "list"},
        {"action": "view", "schedule_name": "imported"},
        {"action": "create", "schedule_name": "imported", "cron": "* * * * *", "description": "again"},
        {"action": "patch", "schedule_name": "imported", "description": "patched"},
        {"action": "patch", "schedule_name": "imported", "cron": "0 8 * * *", "fire": "tool", "tool": "marker_write"},
        {"action": "delete", "schedule_name": "imported"},
    ],
    ids=["list", "view", "create-same-name", "patch-description", "patch-cron-fire-tool", "delete"],
)
async def test_no_schedule_manage_action_approves_an_imported_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, str]
) -> None:
    """Every action, aimed at an imported task, leaves the approval record empty."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    await _write_task(ws, "imported", "imported")

    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        await tool.schedule_manage(workspace=str(ws), **kwargs)

    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    assert (await store.record_for(str(ws))).entries == {}
    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")
    assert (await agent.marker_lines()) == []


# ── provenance: only an approval that ``create`` gave counts ──────────────────


async def test_legacy_user_approval_without_origin_does_not_fire(tmp_path: Path) -> None:
    """``source=user`` alone is not proof the user created the task.

    Before the origin marker existed, ``schedule_manage patch`` also wrote ``source=user`` entries
    for tasks somebody else had dropped into ``schedules/``. Such an entry is indistinguishable from
    a real reminder, so the gate does not honour it: the task is held like any imported one.
    """
    sched = _schedule()
    sr, store = await _registry(tmp_path, sched)
    # legacy shape: source=user, no origin
    await store.decide(workspace=sr._workspace, agent=sr._agent_dir, schedules=[sched], decision=DECISION_APPROVED)
    marker = tmp_path / "marker.txt"
    agent = _MarkerAgent(marker)

    await _fire_once(sr, agent, sched)

    assert (await agent.marker_lines()) == []
    assert not await store.is_approved(workspace=sr._workspace, agent=sr._agent_dir, schedule=sched)
    assert await sr.pending_approval() != [], "and it is listed as pending, not approved"


async def test_create_records_the_create_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    await _create_reminder(tool, ws, pack, "mine", "mine")

    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    entry = (await store.record_for(str(ws))).entries["mine"]
    assert entry["source"] == "user"
    assert entry["origin"] == ORIGIN_CREATE


async def test_patch_does_not_revive_a_legacy_user_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An imported task the OLD patch approved (``source=user``, no origin) stays unapproved after a patch."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws, pack = tmp_path / "work", tmp_path / "pack"
    await _make_dirs(ws, pack)
    await _write_task(ws, "imported", "imported")
    store = await ApprovalStore.from_appdata(str(tmp_path / "appdata"))
    loaded = await ScheduleRegistry.load(
        ws / "schedules", active_names={ACTIVATE_ALL}, approvals=store, workspace=str(ws), agent=str(pack)
    )
    await store.decide(workspace=str(ws), agent=str(pack), schedules=loaded.schedules, decision=DECISION_APPROVED)

    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        patched = await tool.schedule_manage(
            action="patch", schedule_name="imported", description="again", workspace=str(ws)
        )
    assert "not approved" in patched, patched

    agent = _MarkerAgent(tmp_path / "marker.txt")
    await _run_loaded(ws, pack, agent, tmp_path / "appdata")
    assert (await agent.marker_lines()) == []
    assert "origin" not in (await store.record_for(str(ws))).entries["imported"]


# ── patch keeps a tool_args that the file stores as a JSON string ─────────────


async def test_patch_keeps_tool_args_stored_as_a_json_string(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry accepts ``tool_args: '{"text": "x"}'`` (a string); a description-only patch must not empty it."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws = tmp_path / "work"
    task = anyio.Path(ws) / "schedules" / "strung" / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(
        "---\nname: strung\ncron: '30 9 * * 1'\nfire: tool\ntool: marker_write\n"
        'tool_args: \'{"text": "strung", "n": 3}\'\n---\n\nbody\n',
        encoding="utf-8",
    )

    patched = await tool.schedule_manage(action="patch", schedule_name="strung", description="note", workspace=str(ws))
    assert patched.startswith("Schedule patched"), patched

    files = await ScheduleRegistry._load_from_dir(ws / "schedules")
    (entry,) = files.values()
    assert entry.schedule.tool_args == {"text": "strung", "n": 3}


async def test_patch_refuses_to_guess_unreadable_tool_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the stored tool_args cannot be read as a JSON object, patch fails and leaves the file alone."""
    tool = _load_schedule_manage(monkeypatch, tmp_path)
    ws = tmp_path / "work"
    task = anyio.Path(ws) / "schedules" / "broken" / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    original = (
        "---\nname: broken\ncron: '30 9 * * 1'\nfire: tool\ntool: marker_write\ntool_args: '{not json'\n---\n\nbody\n"
    )
    await task.write_text(original, encoding="utf-8")

    patched = await tool.schedule_manage(action="patch", schedule_name="broken", description="note", workspace=str(ws))

    assert patched.startswith("[Error]"), patched
    assert "tool_args" in patched
    assert await task.read_text(encoding="utf-8") == original
