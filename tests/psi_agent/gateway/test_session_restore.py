"""A hand-written snapshot restores sessions with the right pack, history and bindings.

Drives the real start-up sequence (``run_core_gateway``: migrate, load, restore, persist)
against a ``state/latest.json`` written by hand, so the shape of the snapshot is the
test's input rather than something the current writer produced. The ``serve`` hook is the
observation point: it copies what it sees into plain data and returns, which makes the
gateway shut itself down. Assertions run **after** ``run_core_gateway`` returns, because
anyio wraps an assertion raised inside the gateway's task group in an exception group.

No OS keychain is touched: every AI entry carries an empty key (nothing to migrate or
persist), and ``SecretStore._load_keyring`` is forced to "unavailable" as a second guard.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import pytest

from psi_agent.gateway._core_entry import CoreContext, GatewayCore, run_core_gateway
from psi_agent.gateway._secret_store import SecretStore
from psi_agent.runtime._history_manager import HistoryManager
from psi_agent.runtime._scheduler_manager import SchedulerManager
from psi_agent.session import live_agent

_TOOL_SOURCE = """from __future__ import annotations


async def {name}() -> str:
    \"\"\"A harmless tool.\"\"\"
    return "ok"
"""

_HISTORY = [
    {"role": "user", "content": "restore me"},
    {"role": "assistant", "content": "restored"},
]


@dataclass
class Observed:
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    listed_ids: list[str] = field(default_factory=list)
    scheduler_ids: list[str] = field(default_factory=list)
    scheduler_infos: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_workspaces: list[str] = field(default_factory=list)
    titles: dict[str, str] = field(default_factory=dict)
    summaries: dict[str, str] = field(default_factory=dict)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The gateway writes these into ``os.environ``; registering them first makes
    # monkeypatch put the old values back.
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("HAITUN_LANG", "zh-CN")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(SecretStore, "_load_keyring", lambda self: False)
    live_agent.reset_all()


async def _make_pack(root: anyio.Path, tool: str) -> str:
    await (root / "tools").mkdir(parents=True)
    await (root / "tools" / f"{tool}.py").write_text(_TOOL_SOURCE.format(name=tool), encoding="utf-8")
    return str(await root.resolve())


async def _write_snapshot(appdata: anyio.Path, sessions: list[dict[str, Any]], **extra: Any) -> None:
    state = appdata / "state"
    await state.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "ais": [
            {
                "id": "ai1",
                "provider": "openai",
                "model": "m",
                "api_key": "",
                "base_url": "http://127.0.0.1:1/v1",
                "max_context_tokens": -1,
            }
        ],
        "routers": [],
        "sessions": sessions,
        "titles": [],
        "summaries": [],
        "routes": {},
        **extra,
    }
    await (state / "latest.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")


async def _write_history(appdata: anyio.Path, session_id: str, rows: list[dict[str, Any]]) -> None:
    path = appdata / "histories" / f"{session_id}.jsonl"
    await path.parent.mkdir(parents=True, exist_ok=True)
    await path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


async def _boot(
    appdata: anyio.Path,
    *,
    default_agent: str,
    default_workspace: str,
    prefix: str,
    seen: Callable[[CoreContext], Awaitable[Observed]],
) -> Observed:
    """Start the gateway once on *appdata*, observe through ``serve``, and shut it down."""
    result: list[Observed] = []

    async def register(app: Any, ctx: CoreContext) -> None:
        del app, ctx

    async def serve(ctx: CoreContext) -> None:
        result.append(await seen(ctx))

    await run_core_gateway(
        GatewayCore(
            socket_path=prefix,
            default_agent=default_agent,
            default_workspace=default_workspace,
            appdata=str(appdata),
        ),
        register=register,
        serve=serve,
    )
    assert result, "the serve hook never ran: the gateway did not get as far as serving"
    return result[0]


async def _observe(ctx: CoreContext) -> Observed:
    observed = Observed()
    hm = HistoryManager()
    for info in await ctx.sm.list_all():
        agent = live_agent.get(info.id)
        conversation = agent._conversation.messages if agent is not None else []
        observed.sessions[info.id] = {
            "agent": info.agent,
            "agent_missing": info.agent_missing,
            "workspace": info.workspace,
            "backend_id": info.backend_id,
            "active_schedules": tuple(info.active_schedules),
            "tools": sorted(agent._tool_registry.tools) if agent is not None else None,
            "conversation": [{"role": m["role"], "content": m["content"]} for m in conversation],
            "history": [
                {"role": m["role"], "text": m["text"]}
                for m in await hm.get(info.workspace, info.id, appdata=ctx.appdata_root)
            ],
        }
    observed.listed_ids = [info.id for info in await ctx.sm.list_all()]
    for info in await ctx.sm.list_all(include_scheduler=True):
        if info.scheduler:
            observed.scheduler_ids.append(info.id)
            observed.scheduler_infos[info.id] = {
                "workspace": info.workspace,
                "agent": info.agent,
                "active_schedules": tuple(info.active_schedules),
            }
    observed.pending_workspaces = sorted(workspace for workspace, _ai, _agent in ctx.schedm._pending.values())
    observed.titles = dict(ctx.tm.get_all())
    observed.summaries = dict(ctx.sum_m.get_all())
    return observed


async def _write_schedule(workspace: anyio.Path) -> None:
    task_dir = workspace / "schedules" / "daily"
    await task_dir.mkdir(parents=True)
    await (task_dir / "TASK.md").write_text('---\nname: daily\ncron: "0 12 * * *"\n---\nTask body', encoding="utf-8")


@pytest.mark.anyio
async def test_legacy_snapshot_restores_with_the_default_pack(tmp_path: Path, sock_prefix: str) -> None:
    """A snapshot with no ``agent`` field comes back on the default pack, not flagged missing."""
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    workspace = root / "ws-legacy"
    await workspace.mkdir()
    await _write_snapshot(
        appdata,
        # The oldest row shape: ``ai_id`` instead of ``backend_type`` + ``backend_id``, no ``agent``.
        [{"id": "legacy", "ai_id": "ai1", "workspace": str(workspace)}],
        titles=[{"id": "legacy", "title": "Old chat"}],
        summaries=[{"id": "legacy", "summary": "Old summary"}],
    )
    await _write_history(appdata, "legacy", _HISTORY)

    observed = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    session = observed.sessions["legacy"]
    assert session["agent"] == default_pack
    assert session["agent_missing"] is False
    assert session["tools"] == ["default_tool"]
    assert session["workspace"] == str(await workspace.resolve())
    assert session["backend_id"] == "ai1"
    assert session["active_schedules"] == ()
    assert observed.listed_ids == ["legacy"]
    # History: the live conversation and the ``/history`` projection both match the file.
    assert session["conversation"] == _HISTORY
    assert session["history"] == [{"role": r["role"], "text": r["content"]} for r in _HISTORY]
    assert observed.titles == {"legacy": "Old chat"}
    assert observed.summaries == {"legacy": "Old summary"}


@pytest.mark.anyio
async def test_recorded_pack_is_used_instead_of_the_default(tmp_path: Path, sock_prefix: str) -> None:
    """A row that names an existing pack restores onto that pack, and only that pack's tools."""
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    recorded_pack = await _make_pack(root / "recorded-pack", "custom_tool")
    workspace = root / "ws-recorded"
    await workspace.mkdir()
    await _write_snapshot(
        appdata,
        [
            {
                "id": "recorded",
                "backend_type": "ai",
                "backend_id": "ai1",
                "workspace": str(workspace),
                "agent": recorded_pack,
            }
        ],
    )
    await _write_history(appdata, "recorded", _HISTORY)

    observed = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    session = observed.sessions["recorded"]
    assert session["agent"] == recorded_pack
    assert session["agent_missing"] is False
    assert session["tools"] == ["custom_tool"], "the default pack's tools must not leak in"
    assert session["workspace"] == str(await workspace.resolve())
    assert session["conversation"] == _HISTORY


@pytest.mark.anyio
async def test_missing_recorded_pack_is_flagged_and_not_replaced(tmp_path: Path, sock_prefix: str) -> None:
    """Control for ``agent_missing is False`` above: a recorded pack that is gone is flagged.

    The default pack must not silently stand in for it (AGENTS.md, three-zone paths).
    """
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    workspace = root / "ws-gone"
    await workspace.mkdir()
    gone = str(root / "pack-that-is-gone")
    await _write_snapshot(
        appdata,
        [{"id": "gone", "backend_type": "ai", "backend_id": "ai1", "workspace": str(workspace), "agent": gone}],
    )

    observed = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    assert observed.sessions["gone"]["agent"] == gone
    assert observed.sessions["gone"]["agent_missing"] is True
    assert "default_tool" not in (observed.sessions["gone"]["tools"] or [])


@pytest.mark.anyio
async def test_legacy_and_recorded_sessions_restore_side_by_side(tmp_path: Path, sock_prefix: str) -> None:
    """Two rows in one snapshot keep their own pack, workspace and history (no cross-talk)."""
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    recorded_pack = await _make_pack(root / "recorded-pack", "custom_tool")
    ws_a, ws_b = root / "ws-a", root / "ws-b"
    await ws_a.mkdir()
    await ws_b.mkdir()
    await _write_snapshot(
        appdata,
        [
            {"id": "a", "backend_type": "ai", "backend_id": "ai1", "workspace": str(ws_a)},
            {"id": "b", "backend_type": "ai", "backend_id": "ai1", "workspace": str(ws_b), "agent": recorded_pack},
        ],
    )
    await _write_history(appdata, "a", [{"role": "user", "content": "history of a"}])
    await _write_history(appdata, "b", [{"role": "user", "content": "history of b"}])

    observed = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    assert sorted(observed.listed_ids) == ["a", "b"]
    assert observed.sessions["a"]["tools"] == ["default_tool"]
    assert observed.sessions["b"]["tools"] == ["custom_tool"]
    assert observed.sessions["a"]["conversation"] == [{"role": "user", "content": "history of a"}]
    assert observed.sessions["b"]["conversation"] == [{"role": "user", "content": "history of b"}]
    assert observed.sessions["a"]["workspace"] == str(await ws_a.resolve())
    assert observed.sessions["b"]["workspace"] == str(await ws_b.resolve())


@pytest.mark.anyio
async def test_scheduler_binding_follows_the_restored_workspace(tmp_path: Path, sock_prefix: str) -> None:
    """A restored session's workspace gets exactly one fully-activated scheduler session.

    The user session itself activates nothing, the scheduler session is hidden from the
    session list, and a workspace without ``schedules/`` is queued rather than spawned.
    """
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    with_schedule, without_schedule = root / "ws-with", root / "ws-without"
    await with_schedule.mkdir()
    await without_schedule.mkdir()
    await _write_schedule(with_schedule)
    await _write_snapshot(
        appdata,
        [
            {"id": "s-with", "backend_type": "ai", "backend_id": "ai1", "workspace": str(with_schedule)},
            {"id": "s-without", "backend_type": "ai", "backend_id": "ai1", "workspace": str(without_schedule)},
        ],
    )

    observed = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    expected_id = SchedulerManager._session_id_from_key(await SchedulerManager._workspace_key(str(with_schedule)))
    assert observed.scheduler_ids == [expected_id]
    assert observed.scheduler_infos[expected_id] == {
        "workspace": str(await with_schedule.resolve()),
        "agent": default_pack,
        "active_schedules": ("*",),
    }
    assert sorted(observed.listed_ids) == ["s-with", "s-without"], "the scheduler session stays hidden"
    assert observed.sessions["s-with"]["active_schedules"] == ()
    assert observed.sessions["s-without"]["active_schedules"] == ()
    assert observed.pending_workspaces == [str(without_schedule)], "no schedules yet: queued, not spawned"


@pytest.mark.anyio
async def test_a_second_restart_restores_the_same_registry(tmp_path: Path, sock_prefix: str) -> None:
    """After the first restore rewrites the snapshot, booting again gives the same sessions."""
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    workspace = root / "ws-legacy"
    await workspace.mkdir()
    await _write_snapshot(appdata, [{"id": "legacy", "ai_id": "ai1", "workspace": str(workspace)}])
    await _write_history(appdata, "legacy", _HISTORY)

    first = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )
    persisted = json.loads(await (appdata / "state" / "latest.json").read_text(encoding="utf-8"))
    # The rewritten snapshot records the pack the session actually runs on.
    assert [(row["id"], row["agent"]) for row in persisted["sessions"]] == [("legacy", default_pack)]

    second = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    assert second.sessions == first.sessions
    assert second.listed_ids == first.listed_ids == ["legacy"]


@pytest.mark.anyio
async def test_a_malformed_title_or_summary_row_is_skipped_not_fatal(tmp_path: Path, sock_prefix: str) -> None:
    """One row missing a key must not stop the Gateway from starting; the good rows still restore."""
    root = anyio.Path(tmp_path)
    appdata = root / "appdata"
    default_pack = await _make_pack(root / "default-pack", "default_tool")
    await _write_snapshot(
        appdata,
        [],
        titles=[{"id": "broken"}, {"id": "s1", "title": "Kept"}],
        summaries=[{"summary": "no id"}, {"id": "s1", "summary": "Kept summary"}],
    )

    observed = await _boot(
        appdata,
        default_agent=default_pack,
        default_workspace=str(root / "ws-default"),
        prefix=sock_prefix,
        seen=_observe,
    )

    assert observed.titles == {"s1": "Kept"}
    assert observed.summaries == {"s1": "Kept summary"}
