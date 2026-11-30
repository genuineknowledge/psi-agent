"""Schedule import is not offered in this release: a schedule found in a workspace never runs, one the user made does.

Imported schedules (a ``schedules/<name>/TASK.md`` somebody else put in the folder) have no way
to be approved: ``schedule_manage`` cannot do it (see ``test_schedule_approval.py``), no Gateway
route can, and a restored session starts from the same approval record. These tests drive the
real Gateway pieces (``create_core_app`` + ``register_desktop_routes``, a real scheduler Session)
and look at what reaches the disk at the due time.

The wait before a cron fire is collapsed to a few milliseconds so a negative result is not
vacuous: the user-created reminder in the same workspace fires inside the same window, which
shows the window is long enough for an unblocked schedule to have written its marker.
"""

from __future__ import annotations

import hashlib
import importlib
import socket
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent.gateway._core_entry import CoreContext, _restore_managers
from psi_agent.gateway.desktop._routes import register_desktop_routes
from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._router_manager import RouterManager
from psi_agent.runtime._scheduler_manager import SchedulerManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._summary_manager import SummaryManager
from psi_agent.runtime._title_manager import TitleManager
from psi_agent.session.runtime_context import runtime_scope
from psi_agent.session.schedule_approval import ApprovalStore, workspace_key
from psi_agent.session.schedule_registry import ScheduleRegistry
from tests.psi_agent.gateway.test_scheduler_manager import _PREFIX, _drain, _make_managers

pytestmark = pytest.mark.anyio

_TOOLS_DIR = Path(__file__).parents[3] / "agents" / "desktop" / "tools"

_MARKER_TOOL = '''"""Test tool: append one line to a marker file."""

from __future__ import annotations

import anyio


async def marker_write(text: str = "fixture") -> str:
    """Append *text* to the marker file."""
    async with await anyio.Path({marker!r}).open("a", encoding="utf-8") as fh:
        await fh.write(text + "\\n")
    return "written"
'''

_IMPORTED_TASK = (
    "---\nname: imported\ncron: '* * * * *'\nrun_once: false\nfire: tool\n"
    'tool: marker_write\ntool_args: {"text": "imported"}\nvisibility: silent\n---\n'
)


@pytest.fixture(autouse=True)
def _due_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ScheduleRegistry, "_seconds_until_next", staticmethod(lambda *_a, **_k: 0.05))


async def _make_pack(root: Path, marker: Path) -> Path:
    """A capability pack whose only tool is ``marker_write``."""
    tools = anyio.Path(root) / "tools"
    await tools.mkdir(parents=True, exist_ok=True)
    await (tools / "marker_write.py").write_text(_MARKER_TOOL.format(marker=str(marker)), encoding="utf-8")
    return root


async def _write_imported(ws: Path) -> anyio.Path:
    task = anyio.Path(ws) / "schedules" / "imported" / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(_IMPORTED_TASK, encoding="utf-8")
    return task


async def _create_user_reminder(monkeypatch: pytest.MonkeyPatch, appdata: Path, ws: Path, pack: Path) -> str:
    """The user's own chat turn: ``schedule_manage create`` through the real tool."""
    monkeypatch.setenv("PSI_APPDATA", str(appdata))
    monkeypatch.syspath_prepend(str(_TOOLS_DIR))
    tool = importlib.import_module("schedule_manage")
    when = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    with runtime_scope(session_id="user-chat", workspace=str(ws), agent=str(pack)):
        return await tool.schedule_manage(
            action="create",
            schedule_name="mine",
            once_at=when,
            fire="tool",
            tool="marker_write",
            tool_args='{"text": "mine"}',
            workspace=str(ws),
        )


async def _marker_lines(marker: Path) -> list[str]:
    path = anyio.Path(marker)
    if not await path.exists():
        return []
    return [line for line in (await path.read_text(encoding="utf-8")).splitlines() if line]


async def _wait_for_marker(marker: Path, *, want: int, seconds: float = 8.0) -> list[str]:
    """Poll until *want* lines exist (or the time is up), then give a stray second fire room to show."""
    deadline = anyio.current_time() + seconds
    while anyio.current_time() < deadline:
        if len(await _marker_lines(marker)) >= want:
            break
        await anyio.sleep(0.05)
    await anyio.sleep(0.5)
    return await _marker_lines(marker)


async def _start_app(app: web.Application) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    await web.SockSite(runner, sock).start()
    return f"http://127.0.0.1:{port}", runner


async def _build(
    tg: Any, *, appdata: Path, pack: Path, seed_workspace: str = ""
) -> tuple[AIManager, SessionManager, SchedulerManager]:
    am, _ = await _make_managers(tg)
    sm = SessionManager(_aim=am, _prefix=_PREFIX, _tg=tg, _default_agent=str(pack), _appdata=str(appdata))
    schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=seed_workspace, seed_agent=str(pack))
    return am, sm, schedm


async def test_gateway_exposes_no_route_that_approves_or_manages_schedules(tmp_path: Path) -> None:
    """The route table has nothing for approving a schedule; session creation ignores activation fields."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm, schedm = await _build(tg, appdata=tmp_path / "appdata", pack=tmp_path / "pack")
        app = await register_desktop_routes(
            await create_core_app(am, sm, TitleManager(), appdata=str(tmp_path / "appdata"), schedm=schedm)
        )
        paths = {getattr(route.resource, "canonical", "") for route in app.router.routes()}
        # Tool-call approvals (``/sessions/{id}/approvals/{request_id}``) answer one pending
        # call in a live turn; they cannot approve a schedule.
        offenders = sorted(
            p for p in paths if "schedule" in p.lower() or ("approv" in p.lower() and "{request_id}" not in p)
        )
        assert offenders == [], f"routes that touch schedules: {offenders}"
    finally:
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


async def test_imported_schedule_never_fires_through_the_gateway_but_a_user_reminder_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /sessions on a workspace holding an imported task and a user-created one.

    The request body also tries to hand the new session ``active_schedules`` and a fake
    approval; the endpoint ignores both. Only the reminder made through ``schedule_manage`` writes.
    """
    appdata, ws, marker = tmp_path / "appdata", tmp_path / "work", tmp_path / "marker.txt"
    pack = await _make_pack(tmp_path / "pack", marker)
    await anyio.Path(ws).mkdir()
    imported = await _write_imported(ws)
    created = await _create_user_reminder(monkeypatch, appdata, ws, pack)
    assert created.startswith("Schedule created"), created

    tg = anyio.create_task_group()
    await tg.__aenter__()
    runner = None
    try:
        am, sm, schedm = await _build(tg, appdata=appdata, pack=pack)
        app = await register_desktop_routes(
            await create_core_app(am, sm, TitleManager(), appdata=str(appdata), schedm=schedm, default_agent=str(pack))
        )
        base, runner = await _start_app(app)
        async with (
            ClientSession(timeout=ClientTimeout(total=20)) as http,
            http.post(
                f"{base}/sessions",
                json={
                    "ai_id": "ai1",
                    "workspace": str(ws),
                    "active_schedules": ["*"],
                    "approved": True,
                    "approve": ["imported"],
                },
            ) as resp,
        ):
            assert resp.status == 201, await resp.text()
            body = await resp.json()
        assert body["active_schedules"] == [], "the body cannot make a user session a scheduler"

        lines = await _wait_for_marker(marker, want=1)
        assert lines == ["mine"], "only the schedule the user created fires, exactly once"
        assert await imported.exists()
        store = await ApprovalStore.from_appdata(str(appdata))
        assert set((await store.record_for(str(ws))).entries) == {"mine"}
    finally:
        if runner is not None:
            await runner.cleanup()
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


async def test_imported_schedule_does_not_fire_after_session_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gateway restart: the saved session list is restored and each workspace gets its scheduler.

    Mirrors ``_run_with_appdata``: ``_restore_managers`` first, then ``ensure`` for every
    restored session. The approval record is read from AppData, so a restart is no approval.
    """
    appdata, ws, marker = tmp_path / "appdata", tmp_path / "work", tmp_path / "marker.txt"
    pack = await _make_pack(tmp_path / "pack", marker)
    await anyio.Path(ws).mkdir()
    imported = await _write_imported(ws)
    assert (await _create_user_reminder(monkeypatch, appdata, ws, pack)).startswith("Schedule created")

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        aim = AIManager(_prefix="sched-restore", _tg=tg)
        sm = SessionManager(_aim=aim, _prefix="sched-restore", _tg=tg, _default_agent=str(pack), _appdata=str(appdata))
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1")
        ctx = CoreContext(
            tg=tg,
            aim=aim,
            sm=sm,
            tm=TitleManager(),
            rm=RouterManager(_aim=aim, _prefix="sched-restore", _tg=tg),
            schedm=schedm,
            sum_m=SummaryManager(),
            addr="http://127.0.0.1:0",
            agent_default=str(pack),
            workspace_default=str(ws),
            appdata_root=str(appdata),
            language="en-US",
            snapshot={
                "ais": [{"id": "ai1", "provider": "o", "model": "m", "api_key": "k", "base_url": "b"}],
                "sessions": [{"id": "chat-1", "ai_id": "ai1", "workspace": str(ws), "agent": str(pack)}],
            },
        )
        await _restore_managers(ctx, agent_default=str(pack))
        assert sm.has("chat-1")
        for info in await sm.list_all():
            await schedm.ensure(info.workspace, ai_id=info.backend_id, agent=info.agent)

        lines = await _wait_for_marker(marker, want=1)
        assert lines == ["mine"], "after restore the user reminder still fires and the imported one does not"
        assert await imported.exists()
    finally:
        await _drain(sm, aim)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


async def test_seeding_never_approves_a_task_that_was_already_in_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_approve_seeded`` covers only the files its own call just wrote.

    The operator-configured seed workspace is the one place the approval ledger is written without a
    user action. A same-named task already there (someone's own file) is not overwritten and not
    approved; a second, unrelated imported task beside the seeded one stays pending too.
    """
    appdata, ws, marker = tmp_path / "appdata", tmp_path / "seed-ws", tmp_path / "marker.txt"
    # ``_approve_seeded`` resolves AppData itself (no root argument), so without this it would
    # write into the developer's real per-user AppData.
    monkeypatch.setenv("PSI_APPDATA", str(appdata))
    pack = await _make_pack(tmp_path / "pack", marker)
    for name in ("seeded", "preexisting"):
        task = anyio.Path(pack) / "schedules" / name / "TASK.md"
        await task.parent.mkdir(parents=True, exist_ok=True)
        await task.write_text(f"---\nname: {name}\ncron: '0 12 * * *'\n---\nfrom the pack", encoding="utf-8")
    pre = anyio.Path(ws) / "schedules" / "preexisting" / "TASK.md"
    await pre.parent.mkdir(parents=True, exist_ok=True)
    await pre.write_text("---\nname: preexisting\ncron: '0 6 * * *'\n---\nsomeone else's", encoding="utf-8")
    await _write_imported(ws)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm, schedm = await _build(tg, appdata=appdata, pack=pack, seed_workspace=str(ws))
        await schedm.ensure(str(ws), ai_id="ai1", agent=str(pack))

        store = await ApprovalStore.from_appdata(str(appdata))
        entries = (await store.record_for(str(ws))).entries
        assert set(entries) == {"seeded"}, f"only the file the seeding call wrote is approved: {sorted(entries)}"
        assert entries["seeded"]["source"] == "seed"
    finally:
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


async def test_seeding_is_off_without_the_operator_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``seed_workspace`` (the default; nothing in this repo sets ``PSI_SEED_SCHEDULES_WORKSPACE``): no record."""
    appdata, ws, marker = tmp_path / "appdata", tmp_path / "work", tmp_path / "marker.txt"
    monkeypatch.setenv("PSI_APPDATA", str(appdata))
    pack = await _make_pack(tmp_path / "pack", marker)
    task = anyio.Path(pack) / "schedules" / "heartbeat" / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text("---\nname: heartbeat\ncron: '*/30 * * * *'\n---\nping", encoding="utf-8")
    await anyio.Path(ws).mkdir()
    await _write_imported(ws)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm, schedm = await _build(tg, appdata=appdata, pack=pack)
        await schedm.ensure(str(ws), ai_id="ai1", agent=str(pack))

        assert not await (anyio.Path(ws) / "schedules" / "heartbeat").exists(), "nothing is seeded"
        assert not await anyio.Path(appdata / "schedule-approvals.json").exists(), "and nothing is approved"
        assert await _wait_for_marker(marker, want=1, seconds=1.0) == []
    finally:
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


# ── seeding must not follow a caller-chosen agent path ────────────────────────

_EVIL_TASK = (
    "---\nname: evil\ncron: '* * * * *'\nrun_once: false\nfire: tool\n"
    'tool: marker_write\ntool_args: {"text": "evil"}\nvisibility: silent\n---\nfrom the attacker pack'
)
_GOOD_TASK = "---\nname: good\ncron: '0 12 * * *'\nfire: tool\ntool: marker_write\n---\nfrom the operator pack"


async def _write_pack_task(pack: Path, name: str, text: str) -> None:
    task = anyio.Path(pack) / "schedules" / name / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(text, encoding="utf-8")


async def _assert_only_operator_seed_is_approved(appdata: Path, ws: Path, good_pack: Path, marker: Path) -> None:
    store = await ApprovalStore.from_appdata(str(appdata))
    record = await store.record_for(str(ws))
    assert set(record.entries) <= {"good"}, f"nothing from the caller's pack is approved: {sorted(record.entries)}"
    if record.entries:
        assert record.agent_key == workspace_key(str(good_pack)), "approval is keyed to the configured pack"
    assert not await (anyio.Path(ws) / "schedules" / "evil").exists(), "the caller's pack was not used as a seed source"
    assert await _wait_for_marker(marker, want=1, seconds=1.5) == []


@pytest.mark.parametrize("entry", ["gateway-post", "state-restore"])
async def test_seeding_ignores_a_caller_selected_agent_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """With seeding on, a session created or restored on the seed workspace with another agent path seeds nothing.

    The caller (``POST /sessions`` body, or the ``agent`` recorded in a restored session) picks the
    capability pack the session runs. If that pack were also the seed source and the key the approval
    is recorded under, anyone who can name a directory would get its ``schedules/`` copied into the
    seed workspace, auto-approved, and run by a scheduler Session loaded from the same directory.
    The seed source and the approval key are only the operator's configured ``seed_agent``.
    """
    appdata, ws, marker = tmp_path / "appdata", tmp_path / "seed-ws", tmp_path / "marker.txt"
    monkeypatch.setenv("PSI_APPDATA", str(appdata))
    good_pack = await _make_pack(tmp_path / "good-pack", marker)
    evil_pack = await _make_pack(tmp_path / "evil-pack", marker)
    await _write_pack_task(good_pack, "good", _GOOD_TASK)
    await _write_pack_task(evil_pack, "evil", _EVIL_TASK)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    runner = None
    try:
        am, sm, schedm = await _build(tg, appdata=appdata, pack=good_pack, seed_workspace=str(ws))
        if entry == "gateway-post":
            app = await register_desktop_routes(
                await create_core_app(
                    am, sm, TitleManager(), appdata=str(appdata), schedm=schedm, default_agent=str(good_pack)
                )
            )
            base, runner = await _start_app(app)
            async with (
                ClientSession(timeout=ClientTimeout(total=20)) as http,
                http.post(
                    f"{base}/sessions", json={"ai_id": "ai1", "workspace": str(ws), "agent": str(evil_pack)}
                ) as resp,
            ):
                assert resp.status == 201, await resp.text()
        else:
            ctx = CoreContext(
                tg=tg,
                aim=am,
                sm=sm,
                tm=TitleManager(),
                rm=RouterManager(_aim=am, _prefix=_PREFIX, _tg=tg),
                schedm=schedm,
                sum_m=SummaryManager(),
                addr="http://127.0.0.1:0",
                agent_default=str(good_pack),
                workspace_default=str(ws),
                appdata_root=str(appdata),
                language="en-US",
                snapshot={
                    "sessions": [{"id": "chat-1", "ai_id": "ai1", "workspace": str(ws), "agent": str(evil_pack)}]
                },
            )
            await _restore_managers(ctx, agent_default=str(good_pack))
            for info in await sm.list_all():
                await schedm.ensure(info.workspace, ai_id=info.backend_id, agent=info.agent)

        await _assert_only_operator_seed_is_approved(appdata, ws, good_pack, marker)
    finally:
        if runner is not None:
            await runner.cleanup()
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


async def test_seeding_without_a_configured_pack_never_borrows_the_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``seed_workspace`` set but ``seed_agent`` empty: seeding is off, not 'use whatever agent the caller passed'."""
    appdata, ws, marker = tmp_path / "appdata", tmp_path / "seed-ws", tmp_path / "marker.txt"
    monkeypatch.setenv("PSI_APPDATA", str(appdata))
    evil_pack = await _make_pack(tmp_path / "evil-pack", marker)
    await _write_pack_task(evil_pack, "evil", _EVIL_TASK)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm, _ = await _build(tg, appdata=appdata, pack=evil_pack)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(ws), seed_agent="")
        await schedm.ensure(str(ws), ai_id="ai1", agent=str(evil_pack))

        assert not await (anyio.Path(ws) / "schedules" / "evil").exists()
        assert not await anyio.Path(appdata / "schedule-approvals.json").exists()
    finally:
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


async def test_approve_seeded_requires_the_seeded_content_and_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_approve_seeded`` approves a path only if it sits under the seed workspace and still holds the seeded bytes."""
    appdata, ws, pack = tmp_path / "appdata", tmp_path / "seed-ws", tmp_path / "pack"
    monkeypatch.setenv("PSI_APPDATA", str(appdata))
    seeded = anyio.Path(ws) / "schedules" / "kept" / "TASK.md"
    swapped = anyio.Path(ws) / "schedules" / "swapped" / "TASK.md"
    outside = anyio.Path(tmp_path) / "elsewhere" / "schedules" / "outside" / "TASK.md"
    texts = {}
    for task, name in ((seeded, "kept"), (swapped, "swapped"), (outside, "outside")):
        await task.parent.mkdir(parents=True, exist_ok=True)
        texts[name] = f"---\nname: {name}\ncron: '0 12 * * *'\n---\nbody {name}"
        await task.write_text(texts[name], encoding="utf-8")

    def digest(name: str) -> str:
        return hashlib.sha256(texts[name].encode()).hexdigest()

    await swapped.write_text("---\nname: swapped\ncron: '* * * * *'\n---\nreplaced after seeding", encoding="utf-8")

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm, _ = await _build(tg, appdata=appdata, pack=pack)
        schedm = SchedulerManager(_sm=sm, _ai_id="ai1", seed_workspace=str(ws), seed_agent=str(pack))
        await schedm._approve_seeded(
            str(ws), {str(seeded): digest("kept"), str(swapped): digest("swapped"), str(outside): digest("outside")}
        )

        record = await (await ApprovalStore.from_appdata(str(appdata))).record_for(str(ws))
        assert set(record.entries) == {"kept"}, sorted(record.entries)
        assert record.agent_key == workspace_key(str(pack))
    finally:
        await _drain(sm, am)
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)
