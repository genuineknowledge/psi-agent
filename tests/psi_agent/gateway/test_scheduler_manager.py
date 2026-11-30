from __future__ import annotations

import uuid
from pathlib import Path

import anyio
import pytest

from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._scheduler_manager import SchedulerManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.session.schedule_registry import ACTIVATE_ALL

_PREFIX = f"sched-{uuid.uuid4().hex[:8]}"


async def _make_managers(tg: object) -> tuple[AIManager, SessionManager]:
    am = AIManager(_prefix=_PREFIX, _tg=tg)
    sm = SessionManager(_aim=am, _prefix=_PREFIX, _tg=tg)
    await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")
    return am, sm


async def _drain(sm: SessionManager, am: AIManager) -> None:
    for info in await sm.list_all(include_scheduler=True):
        await sm.delete(info.id)
    for info in await am.list_all():
        await am.delete(info.id)


async def _write_schedule(workspace: Path, name: str = "daily") -> None:
    task_dir = anyio.Path(workspace) / "schedules" / name
    await task_dir.mkdir(parents=True, exist_ok=True)
    await (task_dir / "TASK.md").write_text(f'---\nname: {name}\ncron: "0 12 * * *"\n---\nTask body', encoding="utf-8")


# ── id derivation ─────────────────────────────────────────────────────────────


async def _sid(workspace: Path | str) -> str:
    key = await SchedulerManager._workspace_key(str(workspace))
    return SchedulerManager._session_id_from_key(key)


@pytest.mark.anyio
async def test_scheduler_session_id_is_deterministic(tmp_path: Path) -> None:
    assert await _sid(tmp_path) == await _sid(tmp_path)
    assert (await _sid(tmp_path)).startswith("scheduler-")


@pytest.mark.anyio
async def test_scheduler_session_id_differs_per_workspace(tmp_path: Path) -> None:
    a = tmp_path / "ws-a"
    b = tmp_path / "ws-b"
    a.mkdir()
    b.mkdir()
    assert await _sid(a) != await _sid(b)


@pytest.mark.anyio
async def test_workspace_key_normalises_path_variants(tmp_path: Path) -> None:
    """Case or slash differences must not produce two scheduler Sessions."""
    key = SchedulerManager._workspace_key
    plain = str(tmp_path)
    assert await key(plain) == await key(plain.replace("\\", "/"))
    assert await key(plain) == await key(str(tmp_path / "."))


# ── ensure ────────────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_ensure_spawns_one_scheduler_session(tmp_path: Path) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        sid = await schedm.ensure(str(tmp_path))
        assert sid == await _sid(tmp_path)
        assert sm.has(sid)
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_is_idempotent(tmp_path: Path) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        first = await schedm.ensure(str(tmp_path))
        second = await schedm.ensure(str(tmp_path))
        assert first == second
        assert len(await sm.list_all(include_scheduler=True)) == 1
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_session_id_is_always_workspace_derived(tmp_path: Path) -> None:
    """Seed-workspace tasks do not reuse a fixed session id: it is always derived from the workspace.

    So which scheduler Session a seeded task uses follows its location, and
    policies such as web visibility are configured per workspace; the Gateway need not recognize any string.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        sid = await schedm.ensure(str(tmp_path))

        assert sid == await _sid(tmp_path)
        assert sid.startswith("scheduler-")
        assert sm.has(sid)
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_skips_workspace_without_schedules(tmp_path: Path) -> None:
    """Spawn on demand: without schedules no Session is opened (no empty one per user)."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        assert await sm.list_all(include_scheduler=True) == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_skips_empty_schedules_dir(tmp_path: Path) -> None:
    """A schedules/ directory with no TASK.md counts as no scheduled tasks."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await anyio.Path(tmp_path / "schedules" / "stub").mkdir(parents=True)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        assert await sm.list_all(include_scheduler=True) == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_picks_up_schedules_created_later(tmp_path: Path) -> None:
    """Explicit ensure: when schedules already exist, start immediately (outside watch_loop, e.g. restart recovery or
    route creation).
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        await _write_schedule(tmp_path)
        sid = await schedm.ensure(str(tmp_path))
        assert sid != ""
        assert sm.has(sid)
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_without_ai_id_does_not_spawn(tmp_path: Path) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm)

        assert await schedm.ensure(str(tmp_path)) == ""
        assert await sm.list_all(include_scheduler=True) == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


# ── watch_loop (auto-start on the first scheduled task) ─────────────────────


@pytest.mark.anyio
async def test_ensure_queues_pending_when_no_schedules(tmp_path: Path) -> None:
    """When ensure skips, the workspace goes into _pending for watch_loop to recheck."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        key = await SchedulerManager._workspace_key(str(tmp_path))
        assert key in schedm._pending
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_without_ai_id_not_queued(tmp_path: Path) -> None:
    """With no usable AI, do not enqueue: spawn would fail anyway, so skip the check every 30s."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm)

        assert await schedm.ensure(str(tmp_path)) == ""
        assert schedm._pending == {}
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_watch_loop_spawns_scheduler_after_first_schedule(tmp_path: Path) -> None:
    """After the user creates the first scheduled task, watch_loop starts it automatically without waiting for the
    next ensure.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        assert await sm.list_all(include_scheduler=True) == []

        await _write_schedule(tmp_path)
        await schedm._sweep_once()

        sid = await _sid(tmp_path)
        assert sm.has(sid)
        assert sid not in schedm._pending
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_watch_loop_keeps_pending_until_schedules_appear(tmp_path: Path) -> None:
    """Without schedules, sweep does not spawn and keeps the entry; once they appear it spawns and dequeues."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        key = await SchedulerManager._workspace_key(str(tmp_path))

        await schedm._sweep_once()
        assert await sm.list_all(include_scheduler=True) == []
        assert key in schedm._pending

        await _write_schedule(tmp_path)
        await schedm._sweep_once()
        assert sm.has(await _sid(tmp_path))
        assert key not in schedm._pending
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_watch_loop_drops_pending_when_already_spawned(tmp_path: Path) -> None:
    """If a concurrent ensure already started the scheduler Session, sweep only dequeues and does not spawn again."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        assert await schedm.ensure(str(tmp_path)) == ""
        await _write_schedule(tmp_path)

        # Another call path wins the race and ensures first.
        sid = await schedm.ensure(str(tmp_path))
        assert sid != ""
        await schedm._sweep_once()

        assert len(await sm.list_all(include_scheduler=True)) == 1
        assert await schedm.ensure(str(tmp_path)) == sid
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_ensure_empty_workspace_returns_blank(tmp_path: Path) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")
        assert await schedm.ensure("   ") == ""
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_different_workspaces_get_separate_schedulers(tmp_path: Path) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        a = tmp_path / "user-a"
        b = tmp_path / "user-b"
        await _write_schedule(a)
        await _write_schedule(b)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        sid_a = await schedm.ensure(str(a))
        sid_b = await schedm.ensure(str(b))
        assert sid_a != sid_b
        assert len(await sm.list_all(include_scheduler=True)) == 2
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_path_variants_reuse_same_scheduler(tmp_path: Path) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        first = await schedm.ensure(str(tmp_path))
        second = await schedm.ensure(str(tmp_path).replace("\\", "/"))
        assert first == second
        assert len(await sm.list_all(include_scheduler=True)) == 1
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


# ── Hidden from SPA / state ───────────────────────────────────────────────


@pytest.mark.anyio
async def test_scheduler_session_hidden_from_list_all(tmp_path: Path) -> None:
    """A scheduler Session is absent from the user session list (and so from state/latest.json)."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")

        await sm.create(ai_id="ai1", id="user-1", workspace=str(tmp_path))
        await schedm.ensure(str(tmp_path))

        visible = await sm.list_all()
        assert [info.id for info in visible] == ["user-1"]
        assert len(await sm.list_all(include_scheduler=True)) == 2
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_scheduler_session_activates_all_schedules(tmp_path: Path) -> None:
    """The Gateway hands the whole workspace to the scheduler Session: the allowlist is the wildcard ``*``, and
    ``scheduler`` is only a derived display/filter attribute.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        await _write_schedule(tmp_path)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")
        sid = await schedm.ensure(str(tmp_path))

        infos = {i.id: i for i in await sm.list_all(include_scheduler=True)}
        assert infos[sid].active_schedules == (ACTIVATE_ALL,)
        assert infos[sid].scheduler is True
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_user_session_activates_no_schedules(tmp_path: Path) -> None:
    """A user session activates no entries by default: one schedule must be triggered by exactly one Session."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        info = await sm.create(ai_id="ai1", workspace=str(tmp_path))
        assert info.active_schedules == ()
        assert info.scheduler is False
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_named_subset_session_is_not_hidden(tmp_path: Path) -> None:
    """An ordinary session activating only some entries is still a user session and must not vanish from the SPA or
    state.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        info = await sm.create(ai_id="ai1", workspace=str(tmp_path), active_schedules=("daily",))
        assert info.active_schedules == ("daily",)
        assert info.scheduler is False
        assert [i.id for i in await sm.list_all()] == [info.id]
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_blacklist_is_recorded_and_keeps_scheduler_flag(tmp_path: Path) -> None:
    """`("*",)` plus a denylist is still the workspace's scheduler Session, just yielding a few entries."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        info = await sm.create(
            ai_id="ai1",
            workspace=str(tmp_path),
            active_schedules=(ACTIVATE_ALL,),
            deactive_schedules=("daily",),
        )
        assert info.deactive_schedules == ("daily",)
        assert info.scheduler is True
        # A fully activated scheduler Session stays hidden from the SPA and state even if it yields a few entries.
        assert await sm.list_all() == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


# ── Seed tasks ───────────────────────────────────────────────────────────


async def _write_agent_schedule(agent_pkg: Path, name: str, body: str = "seed body") -> None:
    task_dir = anyio.Path(agent_pkg) / "schedules" / name
    await task_dir.mkdir(parents=True, exist_ok=True)
    await (task_dir / "TASK.md").write_text(f'---\nname: {name}\ncron: "0 12 * * *"\n---\n{body}', encoding="utf-8")


def _sched_dir(workspace: Path) -> anyio.Path:
    return anyio.Path(workspace) / "schedules"


@pytest.mark.anyio
async def test_seed_off_by_default(tmp_path: Path) -> None:
    """With no seed workspace configured, no agent-pack seed task is written to disk."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        agent_pkg = tmp_path / "agent-pkg"
        await _write_agent_schedule(agent_pkg, "todo-remind")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_agent=str(agent_pkg))

        assert await schedm.ensure(str(tmp_path)) == ""  # no schedules, no spawn
        assert not await _sched_dir(tmp_path).is_dir()
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_seed_copies_missing_tasks_to_seed_workspace(tmp_path: Path) -> None:
    """With a seed workspace configured, ensure idempotently writes the tasks the agent pack lacks and starts
    normally.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        agent_pkg = tmp_path / "agent-pkg"
        await _write_agent_schedule(agent_pkg, "todo-remind")
        await _write_agent_schedule(agent_pkg, "second-remind")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws), seed_agent=str(agent_pkg))

        sid = await schedm.ensure(str(seed_ws))
        assert sid  # after seeding there are schedules, so the scheduler Session starts as usual
        assert await (_sched_dir(seed_ws) / "todo-remind" / "TASK.md").exists()
        assert await (_sched_dir(seed_ws) / "second-remind" / "TASK.md").exists()
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_seed_never_overwrites_existing(tmp_path: Path) -> None:
    """A same-named task already in the workspace is not overwritten by the seed, so local edits survive."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        agent_pkg = tmp_path / "agent-pkg"
        await _write_agent_schedule(agent_pkg, "todo-remind", body="pack version")
        await _write_schedule(seed_ws, "todo-remind")  # the workspace already has one
        local_task = _sched_dir(seed_ws) / "todo-remind" / "TASK.md"
        local_before = await local_task.read_text(encoding="utf-8")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws), seed_agent=str(agent_pkg))

        await schedm.ensure(str(seed_ws))
        assert await local_task.read_text(encoding="utf-8") == local_before
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_seed_skips_other_workspaces(tmp_path: Path) -> None:
    """Seeding writes only the configured workspace; other user workspaces get no seeded tasks."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        other_ws = tmp_path / "other-ws"
        other_ws.mkdir()
        agent_pkg = tmp_path / "agent-pkg"
        await _write_agent_schedule(agent_pkg, "todo-remind")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws), seed_agent=str(agent_pkg))

        assert await schedm.ensure(str(other_ws)) == ""  # no schedules, no spawn
        assert not await _sched_dir(other_ws).is_dir()
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_seed_requires_agent_package(tmp_path: Path) -> None:
    """With no agent-pack path (empty seed_agent), silently skip seeding."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws))

        assert await schedm.ensure(str(seed_ws)) == ""
        assert not await _sched_dir(seed_ws).is_dir()
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_seed_ignores_entries_without_task_md(tmp_path: Path) -> None:
    """A directory under the agent pack's schedules/ without TASK.md is not a task and is not copied."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        agent_pkg = tmp_path / "agent-pkg"
        stray = anyio.Path(agent_pkg) / "schedules" / "stray-dir"
        await stray.mkdir(parents=True, exist_ok=True)
        await (stray / "notes.txt").write_text("not a task", encoding="utf-8")
        await _write_agent_schedule(agent_pkg, "todo-remind")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws), seed_agent=str(agent_pkg))

        await schedm.ensure(str(seed_ws))
        assert await (_sched_dir(seed_ws) / "todo-remind" / "TASK.md").exists()
        assert not await (_sched_dir(seed_ws) / "stray-dir").exists()
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_sweep_seeds_cold_seed_workspace(tmp_path: Path) -> None:
    """Cold start: even if no user message ever ensured the seed workspace, watch_loop writes it."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        agent_pkg = tmp_path / "agent-pkg"
        await _write_agent_schedule(agent_pkg, "todo-remind")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws), seed_agent=str(agent_pkg))

        await schedm._sweep_once()
        assert await (_sched_dir(seed_ws) / "todo-remind" / "TASK.md").exists()
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_sweep_seeds_newly_deployed_tasks_while_session_alive(tmp_path: Path) -> None:
    """With a scheduler Session already alive (e.g. restored from state), sweep also seeds newly deployed tasks.

    Seeding used to run only when the scheduler Session was missing, so an existing Session never got newly
    deployed tasks (such as a new reminder). An idempotent ensure on every sweep makes them appear
    within one polling period.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make_managers(tg)
        seed_ws = tmp_path / "seed-ws"
        agent_pkg = tmp_path / "agent-pkg"
        await _write_agent_schedule(agent_pkg, "todo-remind")
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(seed_ws), seed_agent=str(agent_pkg))

        sid = await schedm.ensure(str(seed_ws))
        assert sid and sm.has(sid)

        # "Later deployment": the agent pack gains a task while the Session stays alive.
        await _write_agent_schedule(agent_pkg, "second-remind")
        await schedm._sweep_once()

        assert await (_sched_dir(seed_ws) / "second-remind" / "TASK.md").exists()
        assert len(await sm.list_all(include_scheduler=True)) == 1  # reuses the same scheduler Session
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)
