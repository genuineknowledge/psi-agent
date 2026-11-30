from __future__ import annotations

import hashlib
import importlib
import json
import socket
import textwrap
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from aiohttp import web
from croniter import croniter

from psi_agent._yaml import parse_yaml_header
from psi_agent.session import schedule_registry as schedule_registry_module
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.protocol import AgentRunResult, AgentRunStatus, AgentStopCause
from psi_agent.session.runtime_context import get_workspace
from psi_agent.session.schedule_registry import ACTIVATE_ALL, Schedule, ScheduleEntry, ScheduleRegistry
from psi_agent.session.tool_ai_socket import current_tool_ai_socket
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

# ── helpers ───────────────────────────────────────────────────────────────────


class _MockAgent:
    _lock = anyio.Lock()

    def __init__(self) -> None:
        # The schedule fires after truncating the session history (fresh context each turn); mock a real Conversation
        # whose messages include a system row, to mimic the real session structure.
        self._conversation = Conversation(messages=[{"role": "system", "content": "sys"}])
        self._conversation._persisted_bytes = 0  # no on-disk target, to avoid writing files

    @asynccontextmanager
    async def turn_lock(self) -> Any:
        yield

    async def run(self, msg: object, **_kwargs: object) -> Any:  # type: ignore[return]
        if False:
            yield

    def set_pending_schedule_chunks(self, chunks: object) -> None:
        pass


class _RaisingAgent:
    _lock = anyio.Lock()

    async def run(self, msg: object, **_kwargs: object) -> Any:  # type: ignore[return]
        if False:
            yield
        raise RuntimeError("test error")

    def set_pending_schedule_chunks(self, chunks: object) -> None:
        pass


# ── Schedule dataclass ────────────────────────────────────────────────────────


def test_schedule_dataclass_fields() -> None:
    s = Schedule(name="test", cron="* * * * *", task_content="Run")
    assert s.name == "test"
    assert s.cron == "* * * * *"
    assert s.task_content == "Run"
    assert s.visibility == "display"


# ── ScheduleEntry ─────────────────────────────────────────────────────────────


def test_schedule_entry_defaults() -> None:
    s = Schedule(name="t", cron="* * * * *", task_content="x")
    entry = ScheduleEntry(file_hash="abc", schedule=s)
    assert entry.file_hash == "abc"
    assert entry.schedule is s
    assert entry.fresh is False


def test_schedule_entry_fresh_flag() -> None:
    s = Schedule(name="t", cron="* * * * *", task_content="x")
    entry = ScheduleEntry(file_hash="abc", schedule=s, fresh=True)
    assert entry.fresh is True


# ── _load_from_dir ────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_load_schedule_with_yaml_header(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "daily-report"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text(
        textwrap.dedent("""\
        ---
        name: daily-report
        cron: "0 12 * * *"
        ---
        请生成项目进展日报。
    """),
        encoding="utf-8",
    )

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    assert len(files) == 1
    entry = next(iter(files.values()))
    assert entry.fresh is True
    assert entry.schedule.name == "daily-report"
    assert entry.schedule.cron == "0 12 * * *"
    assert entry.schedule.visibility == "display"
    assert "请生成项目进展日报" in entry.schedule.task_content


@pytest.mark.anyio
async def test_load_schedule_visibility_silent(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "heartbeat"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text(
        textwrap.dedent("""\
        ---
        name: heartbeat
        cron: "*/30 * * * *"
        visibility: silent
        ---
        Respond with HEARTBEAT_OK
    """),
        encoding="utf-8",
    )

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    entry = next(iter(files.values()))
    assert entry.schedule.visibility == "silent"


@pytest.mark.anyio
async def test_load_schedule_missing_yaml_header(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "no-header"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text("Just a task without header.", encoding="utf-8")

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    assert len(files) == 0


@pytest.mark.anyio
async def test_load_multiple_schedules(tmp_path: Path) -> None:
    for name in ["daily", "weekly"]:
        d = tmp_path / "schedules" / name
        await anyio.Path(d).mkdir(parents=True)
        await anyio.Path(d / "TASK.md").write_text(
            f'---\nname: {name}\ncron: "0 12 * * *"\n---\nTask: {name}', encoding="utf-8"
        )

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    assert len(files) == 2
    names = {entry.schedule.name for entry in files.values()}
    assert names == {"daily", "weekly"}


@pytest.mark.anyio
async def test_load_schedules_missing_dir(tmp_path: Path) -> None:
    files = await ScheduleRegistry._load_from_dir(tmp_path / "nonexistent")
    assert len(files) == 0


@pytest.mark.anyio
async def test_load_schedule_missing_name(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "bad"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text('---\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8")

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    assert len(files) == 0


@pytest.mark.anyio
async def test_load_schedule_invalid_cron_skipped(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "bad"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text(
        '---\nname: bad\ncron: "not a cron"\n---\nTask', encoding="utf-8"
    )

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    assert len(files) == 0


@pytest.mark.anyio
async def test_load_from_dir_skip_unchanged(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    old_files = files

    result = await ScheduleRegistry._load_from_dir(tmp_path / "schedules", old_files)
    assert len(result) == 1
    entry = next(iter(result.values()))
    assert entry.fresh is False
    assert entry.schedule.name == "daily"


@pytest.mark.anyio
async def test_load_from_dir_imports_changed(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    old_files = files

    await anyio.Path(schedules_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 6 * * *"\n---\nUpdated task', encoding="utf-8"
    )

    result = await ScheduleRegistry._load_from_dir(tmp_path / "schedules", old_files)
    entry = next(iter(result.values()))
    assert entry.fresh is True
    assert entry.schedule.cron == "0 6 * * *"


# ── ScheduleRegistry factory ──────────────────────────────────────────────────


@pytest.mark.anyio
async def test_registry_load(tmp_path: Path) -> None:
    sched_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(sched_dir).mkdir(parents=True)
    await anyio.Path(sched_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    sr = await ScheduleRegistry.load(tmp_path / "schedules")
    assert len(sr.schedules) == 1
    assert sr.schedules[0].name == "daily"
    assert sr._work_dir == tmp_path / "schedules"


@pytest.mark.anyio
async def test_registry_load_missing_dir(tmp_path: Path) -> None:
    sr = await ScheduleRegistry.load(tmp_path / "nonexistent")
    assert sr.schedules == []
    assert sr._work_dir == tmp_path / "nonexistent"


# ── ScheduleRegistry.refresh ──────────────────────────────────────────────────


@pytest.mark.anyio
async def test_refresh_no_work_dir() -> None:
    sr = ScheduleRegistry()
    assert await sr.refresh() == {}


@pytest.mark.anyio
async def test_refresh_no_task_group() -> None:
    sched_dir = Path("/tmp")
    sr = ScheduleRegistry(work_dir=sched_dir)
    assert await sr.refresh() == {}


@pytest.mark.anyio
async def test_refresh_adds_new_schedule(tmp_path: Path) -> None:
    sr = await ScheduleRegistry.load(tmp_path / "nonexistent")
    sched_dir = tmp_path / "schedules" / "extra"
    await anyio.Path(sched_dir).mkdir(parents=True)
    await anyio.Path(sched_dir / "TASK.md").write_text(
        '---\nname: extra\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )
    sr._work_dir = tmp_path / "schedules"

    agent = _MockAgent()
    sr._agent = cast(Any, agent)
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        added = await sr.refresh()
        assert added == {"extra": "added"}
        tg.cancel_scope.cancel()
    assert len(sr.schedules) == 1
    assert sr.schedules[0].name == "extra"


@pytest.mark.anyio
async def test_refresh_skips_existing(tmp_path: Path) -> None:
    sched_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(sched_dir).mkdir(parents=True)
    await anyio.Path(sched_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    sr = await ScheduleRegistry.load(tmp_path / "schedules")
    sr._agent = cast(Any, _MockAgent())
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        result = await sr.refresh()
        assert result == {"daily": "skipped"}
        tg.cancel_scope.cancel()
    assert len(sr.schedules) == 1


@pytest.mark.anyio
async def test_refresh_updates_modified_schedule(tmp_path: Path) -> None:
    sched_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(sched_dir).mkdir(parents=True)
    await anyio.Path(sched_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    sr = await ScheduleRegistry.load(tmp_path / "schedules")
    sr._agent = cast(Any, _MockAgent())
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        # initial refresh: skip (unchanged)
        result = await sr.refresh()
        assert result == {"daily": "skipped"}

        # modify
        await anyio.Path(sched_dir / "TASK.md").write_text(
            '---\nname: daily\ncron: "0 6 * * *"\n---\nUpdated', encoding="utf-8"
        )

        result = await sr.refresh()
        assert result == {"daily": "updated"}
        assert sr.schedules[0].cron == "0 6 * * *"
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_refresh_removes_deleted_schedule(tmp_path: Path) -> None:
    sched_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(sched_dir).mkdir(parents=True)
    await anyio.Path(sched_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    sr = await ScheduleRegistry.load(tmp_path / "schedules")
    sr._agent = cast(Any, _MockAgent())
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        # delete the schedule dir
        await anyio.Path(sched_dir / "TASK.md").unlink()
        await anyio.Path(sched_dir).rmdir()

        result = await sr.refresh()
        assert result == {"daily": "removed"}
        assert sr.schedules == []
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_refresh_mixed_changes(tmp_path: Path) -> None:
    """Add, modify, delete, and skip all in one refresh."""
    sched_dir = tmp_path / "schedules"
    await anyio.Path(sched_dir).mkdir()

    for name in ["keep", "modify", "delete"]:
        d = sched_dir / name
        await anyio.Path(d).mkdir()
        await anyio.Path(d / "TASK.md").write_text(
            f'---\nname: {name}\ncron: "0 12 * * *"\n---\nTask: {name}', encoding="utf-8"
        )

    sr = await ScheduleRegistry.load(tmp_path / "schedules")
    sr._agent = cast(Any, _MockAgent())
    async with anyio.create_task_group() as tg:
        sr._task_group = tg

        # modify
        await anyio.Path(sched_dir / "modify" / "TASK.md").write_text(
            '---\nname: modify\ncron: "0 6 * * *"\n---\nChanged', encoding="utf-8"
        )
        # delete
        await anyio.Path(sched_dir / "delete" / "TASK.md").unlink()
        await anyio.Path(sched_dir / "delete").rmdir()
        # add
        d = sched_dir / "newone"
        await anyio.Path(d).mkdir()
        await anyio.Path(d / "TASK.md").write_text(
            '---\nname: newone\ncron: "0 12 * * *"\n---\nFresh', encoding="utf-8"
        )

        result = await sr.refresh()
        assert result == {"keep": "skipped", "modify": "updated", "delete": "removed", "newone": "added"}
        names = {s.name for s in sr.schedules}
        assert names == {"keep", "modify", "newone"}
        tg.cancel_scope.cancel()


# ── _run_one error handling ───────────────────────────────────────────────────


@pytest.mark.anyio
async def test_reset_schedule_context_drops_previous_round() -> None:
    """Session history is truncated before each scheduled fire: the previous turn's messages must not leak into the next
    (only the system row stays).

    Tests ``_reset_schedule_context`` directly (``_run_one`` calls it before firing) and not ``_run_one`` itself,
    to avoid waiting for a real cron boundary.
    """
    agent = _MockAgent()
    # simulate leftovers from the previous turn: the conversation already has history messages
    agent._conversation.messages.append({"role": "user", "content": "14:30 的旧读表名单"})
    agent._conversation.messages.append({"role": "assistant", "content": "上一轮的结论"})
    assert len(agent._conversation.messages) == 3

    await ScheduleRegistry._reset_schedule_context(cast(Any, agent))
    assert len(agent._conversation.messages) == 1
    assert agent._conversation.messages[0]["role"] == "system"
    assert "14:30 的旧读表名单" not in str(agent._conversation.messages[0].get("content", ""))


async def test_run_one_handles_agent_error() -> None:
    s = Schedule(name="test", cron="* * * * * *", task_content="ping")
    agent = _RaisingAgent()
    cancel_scope = anyio.CancelScope()
    registry = ScheduleRegistry()
    with anyio.move_on_after(3):
        await ScheduleRegistry._run_one(s, cast(Any, agent), cancel_scope, registry)


def test_seconds_until_next_uses_local_wall_clock() -> None:
    """once_at cron fields are local; must not treat Unix epoch as UTC base.

    On a UTC+N machine, croniter(cron, time.time()) would sleep ~N hours past
    a same-day local minute; datetime.now() base keeps wait under one minute.
    """
    now = datetime.now().replace(second=0, microsecond=0)
    target = now + timedelta(minutes=1)
    cron = f"{target.minute} {target.hour} {target.day} {target.month} *"
    wait = ScheduleRegistry._seconds_until_next(cron, now=now)
    assert 0.0 <= wait <= 60.0, f"expected local next-minute wait, got {wait}"


def test_schedule_tz_unset_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TZ", raising=False)
    assert ScheduleRegistry._schedule_tz() is None


def test_schedule_tz_invalid_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Not/AZone")
    assert ScheduleRegistry._schedule_tz() is None


def test_schedule_tz_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    tz = ScheduleRegistry._schedule_tz()
    assert tz is not None
    assert str(tz) == "Asia/Shanghai"


def test_cron_anchored_to_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    """With TZ set, cron fields mean wall time in that zone, not UTC.

    ``0 9 * * *`` must resolve to 09:00 in Asia/Shanghai regardless of the
    host clock's zone — the next fire's local hour is 9.
    """
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    tz = ScheduleRegistry._schedule_tz()
    assert tz is not None
    base = datetime.now(tz)
    nxt = croniter("0 9 * * *", base).get_next(datetime)
    assert nxt.hour == 9, f"expected 09:00 local, got {nxt.hour}"


@pytest.mark.anyio
async def test_load_fire_tool_header(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "ping"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    await anyio.Path(schedules_dir / "TASK.md").write_text(
        textwrap.dedent("""\
        ---
        name: ping
        cron: "0 12 * * *"
        fire: tool
        tool: chat_message_send
        tool_args:
          target_id: room-0001
          text: hello
          target_type: chat_id
        run_once: true
        visibility: silent
        ---
        notes ignored for tool fire
    """),
        encoding="utf-8",
    )
    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    entry = next(iter(files.values()))
    assert entry.schedule.fire == "tool"
    assert entry.schedule.tool_name == "chat_message_send"
    assert entry.schedule.tool_args["target_id"] == "room-0001"
    assert entry.schedule.run_once is True


@pytest.mark.anyio
async def test_fire_tool_calls_registry_directly() -> None:
    called: dict[str, object] = {}

    async def chat_message_send(target_id: str, text: str, target_type: str = "chat_id") -> str:
        called["target_id"] = target_id
        called["text"] = text
        called["target_type"] = target_type
        called["ai_socket"] = current_tool_ai_socket()
        return '{"ok": true}'

    class _ToolAgent:
        _lock = anyio.Lock()

        def __init__(self) -> None:
            self._conversation = Conversation()
            self._tool_registry = ToolRegistry()
            self._ai_client = type("_AI", (), {"ai_socket": "ai://scheduler"})()
            tf = ToolFunction.from_callable(chat_message_send)
            self._tool_registry._files["x"] = FileEntry(
                file_hash="h",
                tools={tf.name: tf},
                funcs={tf.name: chat_message_send},
                fresh=True,
            )

        async def reload_tools(self) -> dict[str, str]:
            return {}

        def set_pending_schedule_chunks(self, chunks: object) -> None:
            pass

    agent = _ToolAgent()
    s = Schedule(
        name="r1",
        cron="0 12 * * *",
        task_content="",
        fire="tool",
        tool_name="chat_message_send",
        tool_args={"target_id": "room-0002", "text": "hi", "target_type": "chat_id"},
        visibility="silent",
    )
    chunks, ok, effect_unknown = await ScheduleRegistry._fire_tool(s, cast(Any, agent), "schedule.silent")
    assert ok
    assert not effect_unknown
    assert called["target_id"] == "room-0002"
    assert called["text"] == "hi"
    assert called["ai_socket"] == "ai://scheduler"
    assert any(c.reasoning and "Tool Call" in c.reasoning for c in chunks)

    # A scheduled tool fire must also carry structured ``tool_name`` / ``tool_args``. ``kind`` alone is not enough:
    # consumers no longer regex tool names out of reasoning text, so without them the UI shows a nameless "?", and
    # this is exactly the path the user cannot see being triggered.
    calls = [c for c in chunks if c.kind == "tool_call"]
    assert [c.tool_name for c in calls] == ["chat_message_send"]
    assert [c.tool_args for c in calls] == [
        json.dumps({"target_id": "room-0002", "text": "hi", "target_type": "chat_id"}, ensure_ascii=False)
    ]
    assert [c.tool_name for c in chunks if c.kind == "tool_result"] == ["chat_message_send"]


@pytest.mark.anyio
async def test_load_run_once_and_task_path(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "once-job"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    task = schedules_dir / "TASK.md"
    await anyio.Path(task).write_text(
        textwrap.dedent("""\
        ---
        name: once-job
        cron: "0 12 1 1 *"
        run_once: true
        visibility: display
        ---
        Remind once.
    """),
        encoding="utf-8",
    )
    files = await ScheduleRegistry._load_from_dir(tmp_path / "schedules")
    entry = next(iter(files.values()))
    assert entry.schedule.run_once is True
    assert entry.schedule.task_path.endswith("TASK.md")


@pytest.mark.anyio
async def test_consume_run_once_deletes_task(tmp_path: Path) -> None:
    schedules_dir = tmp_path / "schedules" / "once-job"
    await anyio.Path(schedules_dir).mkdir(parents=True)
    task = schedules_dir / "TASK.md"
    await anyio.Path(task).write_text("x", encoding="utf-8")
    s = Schedule(
        name="once-job",
        cron="0 12 1 1 *",
        task_content="hi",
        run_once=True,
        task_path=str(task),
    )
    registry = ScheduleRegistry(
        files={str(task): ScheduleEntry(file_hash="a", schedule=s)},
        work_dir=tmp_path / "schedules",
    )
    await ScheduleRegistry._consume_run_once(s, registry)
    assert not await anyio.Path(task).exists()
    assert str(task) not in registry._files


# ── watcher — the only way a scheduler Session sees TASK.md changes ───────────


@pytest.mark.anyio
async def test_watcher_picks_up_schedule_created_after_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scheduler Session has no channel, so neither in-turn refresh ever happens.

    Without the watcher, a schedule created through ``schedule_manage`` would
    never be loaded.
    """
    monkeypatch.setattr(schedule_registry_module, "_WATCH_INTERVAL_SECONDS", 0.05)
    sched_root = tmp_path / "schedules"
    await anyio.Path(sched_root / "first").mkdir(parents=True)
    await anyio.Path(sched_root / "first" / "TASK.md").write_text(
        '---\nname: first\ncron: "0 12 * * *"\n---\nT', encoding="utf-8"
    )

    sr = await ScheduleRegistry.load(sched_root, active_names={ACTIVATE_ALL})
    seen_second = anyio.Event()
    real_refresh = sr.refresh

    async def _signalling_refresh() -> dict[str, str]:
        result = await real_refresh()
        if "second" in {s.name for s in sr.schedules}:
            seen_second.set()
        return result

    monkeypatch.setattr(sr, "refresh", _signalling_refresh)
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert {s.name for s in sr.schedules} == {"first"}

        # A second task appearing only after start — only the watcher finds it.
        await anyio.Path(sched_root / "second").mkdir(parents=True)
        await anyio.Path(sched_root / "second" / "TASK.md").write_text(
            '---\nname: second\ncron: "5 12 * * *"\n---\nT2', encoding="utf-8"
        )
        with anyio.fail_after(5):
            await seen_second.wait()
        assert {s.name for s in sr.schedules} == {"first", "second"}
        assert "second" in sr._runner_scopes
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_empty_registry_starts_no_watcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-scheduler Session must not poll the disk - an empty registry starts no watcher."""
    monkeypatch.setattr(schedule_registry_module, "_WATCH_INTERVAL_SECONDS", 0.05)
    refreshed = 0
    sr = ScheduleRegistry()

    async def _counting_refresh() -> dict[str, str]:
        nonlocal refreshed
        refreshed += 1
        return {}

    monkeypatch.setattr(sr, "refresh", _counting_refresh)
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        await anyio.sleep(0.3)
        assert refreshed == 0
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_watcher_survives_refresh_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The watcher hangs off the Session's task group via start_soon, so an escaping
    exception would take the whole scheduler Session down. A single failed refresh
    must only log ERROR and retry next cycle."""
    monkeypatch.setattr(schedule_registry_module, "_WATCH_INTERVAL_SECONDS", 0.02)
    await anyio.Path(tmp_path / "schedules").mkdir(parents=True)
    sr = await ScheduleRegistry.load(tmp_path / "schedules", active_names={ACTIVATE_ALL})

    calls = 0
    third_call = anyio.Event()

    async def _boom() -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls >= 3:
            third_call.set()
        raise RuntimeError("unexpected error outside refresh")

    monkeypatch.setattr(sr, "refresh", _boom)
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        # Still alive after 3 consecutive failures -> nothing escaped to the task group.
        with anyio.fail_after(5):
            await third_call.wait()
        assert calls >= 3
        tg.cancel_scope.cancel()


# ── activation is (session x schedule) — each entry picks its own Session ──────


async def _load_three(
    tmp_path: Path,
    active: set[str] | None,
    *,
    deactive: set[str] | None = None,
) -> ScheduleRegistry:
    sched_root = tmp_path / "schedules"
    for name in ("alpha", "beta", "gamma"):
        d = sched_root / name
        await anyio.Path(d).mkdir(parents=True)
        await anyio.Path(d / "TASK.md").write_text(
            f'---\nname: {name}\ncron: "0 12 * * *"\n---\nTask {name}', encoding="utf-8"
        )
    return await ScheduleRegistry.load(sched_root, active_names=active, deactive_names=deactive)


@pytest.mark.anyio
async def test_start_all_starts_one_runner_per_active_schedule(tmp_path: Path) -> None:
    sched_dir = tmp_path / "schedules" / "daily"
    await anyio.Path(sched_dir).mkdir(parents=True)
    await anyio.Path(sched_dir / "TASK.md").write_text(
        '---\nname: daily\ncron: "0 12 * * *"\n---\nTask', encoding="utf-8"
    )

    sr = await ScheduleRegistry.load(tmp_path / "schedules", active_names={ACTIVATE_ALL})
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert len(sr._runner_scopes) == 1
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_named_subset_starts_only_those_runners(tmp_path: Path) -> None:
    """Core contract: two Sessions on one workspace may activate disjoint subsets.

    One boolean per Session could only say "fire all / fire none" and cannot
    express this split.
    """
    sr = await _load_three(tmp_path, {"alpha", "gamma"})
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert set(sr._runner_scopes) == {"alpha", "gamma"}
        # Non-activated entries stay readable in the registry — they just don't fire.
        assert {s.name for s in sr.schedules} == {"alpha", "beta", "gamma"}
        assert {s.name for s in sr.active_schedules} == {"alpha", "gamma"}
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_disjoint_subsets_fire_each_schedule_exactly_once(tmp_path: Path) -> None:
    """With disjoint lists, each schedule is fired by exactly one of the two Sessions."""
    a = await _load_three(tmp_path, {"alpha"})
    b = await ScheduleRegistry.load(tmp_path / "schedules", active_names={"beta", "gamma"})
    async with anyio.create_task_group() as tg:
        a.start_all(tg, cast(Any, _MockAgent()))
        b.start_all(tg, cast(Any, _MockAgent()))
        assert set(a._runner_scopes) == {"alpha"}
        assert set(b._runner_scopes) == {"beta", "gamma"}
        assert set(a._runner_scopes) & set(b._runner_scopes) == set()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_no_active_names_starts_nothing_but_still_loads(tmp_path: Path) -> None:
    """An ordinary user Session reads every entry but fires none (deliberate)."""
    sr = await _load_three(tmp_path, None)
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert sr._runner_scopes == {}
        assert sr.active_schedules == []
        assert len(sr.schedules) == 3
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_refresh_only_starts_runners_for_active_names(tmp_path: Path) -> None:
    """refresh's add/update counts ignore activation, but only activated entries get a runner."""
    sr = await ScheduleRegistry.load(tmp_path / "schedules", active_names={"wanted"})
    sched_root = tmp_path / "schedules"
    for name in ("wanted", "unwanted"):
        d = sched_root / name
        await anyio.Path(d).mkdir(parents=True)
        await anyio.Path(d / "TASK.md").write_text(f'---\nname: {name}\ncron: "0 12 * * *"\n---\nT', encoding="utf-8")
    sr._work_dir = sched_root
    sr._agent = cast(Any, _MockAgent())
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        result = await sr.refresh()
        # Both are registered (counts and listing ignore activation)
        assert result == {"wanted": "added", "unwanted": "added"}
        # but only the activated one got a runner
        assert set(sr._runner_scopes) == {"wanted"}
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_empty_whitelist_starts_no_watcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Session that activates nothing must not poll the disk."""
    monkeypatch.setattr(schedule_registry_module, "_WATCH_INTERVAL_SECONDS", 0.05)
    refreshed = 0
    sr = await _load_three(tmp_path, None)

    async def _counting_refresh() -> dict[str, str]:
        nonlocal refreshed
        refreshed += 1
        return {}

    monkeypatch.setattr(sr, "refresh", _counting_refresh)
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        await anyio.sleep(0.3)
        assert refreshed == 0
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_is_active_wildcard_and_names() -> None:
    assert ScheduleRegistry(active_names={ACTIVATE_ALL}).is_active("anything") is True
    assert ScheduleRegistry(active_names={"a"}).is_active("a") is True
    assert ScheduleRegistry(active_names={"a"}).is_active("b") is False
    assert ScheduleRegistry().is_active("a") is False


@pytest.mark.anyio
async def test_deactive_names_win_over_active() -> None:
    """The blacklist wins: even a wildcard whitelist yields to it."""
    sr = ScheduleRegistry(active_names={ACTIVATE_ALL}, deactive_names={"skip"})
    assert sr.is_active("skip") is False
    assert sr.is_active("other") is True
    # One name in both lists -> does not fire.
    assert ScheduleRegistry(active_names={"x"}, deactive_names={"x"}).is_active("x") is False
    # Wildcard blacklist = fire nothing.
    assert ScheduleRegistry(active_names={ACTIVATE_ALL}, deactive_names={ACTIVATE_ALL}).is_active("x") is False


@pytest.mark.anyio
async def test_blacklist_excludes_named_entry_only(tmp_path: Path) -> None:
    """Everything-except-beta is mine - a split an enumerated whitelist cannot express."""
    sr = await _load_three(tmp_path, {ACTIVATE_ALL}, deactive={"beta"})
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert set(sr._runner_scopes) == {"alpha", "gamma"}
        assert len(sr.schedules) == 3
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_wildcard_picks_up_schedule_created_after_start(tmp_path: Path) -> None:
    """A wildcard whitelist fires entries created after start - an enumerated one does not.

    This is why the blacklist exists: "everything except these few" can only be
    written as ``*`` plus a blacklist.
    """
    wild = await _load_three(tmp_path, {ACTIVATE_ALL}, deactive={"beta"})
    enumerated = await ScheduleRegistry.load(tmp_path / "schedules", active_names={"alpha", "gamma"})
    sched_root = tmp_path / "schedules"
    d = sched_root / "delta"
    await anyio.Path(d).mkdir(parents=True)
    await anyio.Path(d / "TASK.md").write_text('---\nname: delta\ncron: "0 12 * * *"\n---\nT', encoding="utf-8")

    async with anyio.create_task_group() as tg:
        for sr in (wild, enumerated):
            sr._agent = cast(Any, _MockAgent())
            sr._task_group = tg
            await sr.refresh()
        assert "delta" in wild._runner_scopes
        assert "delta" not in enumerated._runner_scopes
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_named_whitelist_with_no_match_still_starts_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-empty whitelist matching nothing yet must still start the watcher (deliberate).

    The gate is "whitelist is non-empty", not "there are activated entries": the
    named ``TASK.md`` may be created later, and without the watcher it would never
    be discovered.
    """
    monkeypatch.setattr(schedule_registry_module, "_WATCH_INTERVAL_SECONDS", 0.05)
    refreshed = anyio.Event()
    sr = await _load_three(tmp_path, {"not-on-disk-yet"})
    assert sr.active_schedules == []

    async def _signal_refresh() -> dict[str, str]:
        refreshed.set()
        return {}

    monkeypatch.setattr(sr, "refresh", _signal_refresh)
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert sr._runner_scopes == {}
        with anyio.fail_after(2):
            await refreshed.wait()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_empty_registry_start_all_is_noop(tmp_path: Path) -> None:
    """Empty registry (no work_dir): loads nothing, fires nothing."""
    sr = ScheduleRegistry()
    async with anyio.create_task_group() as tg:
        sr.start_all(tg, cast(Any, _MockAgent()))
        assert sr.schedules == []
        assert sr._runner_scopes == {}
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_empty_registry_refresh_is_noop() -> None:
    """An empty registry's refresh does not scan the disk - non-scheduler Sessions call it every turn."""
    sr = ScheduleRegistry()
    sr._agent = cast(Any, _MockAgent())
    async with anyio.create_task_group() as tg:
        sr._task_group = tg
        assert await sr.refresh() == {}
        assert sr.schedules == []
        tg.cancel_scope.cancel()


# ── YAML parse helper ─────────────────────────────────────────────────────────


def test_parse_yaml_header_error() -> None:
    content = "---\n: invalid yaml: :\n---\nbody"
    header, body = parse_yaml_header(content)
    assert header is None
    assert body == content


def test_parse_yaml_header_success() -> None:
    content = "---\nname: daily-report\ncron: '0 12 * * *'\n---\n请生成日报。"
    header, body = parse_yaml_header(content)
    assert header == {"name": "daily-report", "cron": "0 12 * * *"}
    assert body == "请生成日报。"


@pytest.mark.anyio
async def test_fire_tool_binds_the_session_workspace(tmp_path: Path) -> None:
    seen: dict[str, str] = {}

    async def marker() -> str:
        seen["workspace"] = get_workspace()
        return "done"

    class _Agent:
        def __init__(self) -> None:
            self._conversation = Conversation()
            self._tool_registry = ToolRegistry()
            self._workspace_path = tmp_path / "work"
            self._agent_path = tmp_path / "pack"
            self.session_id = "sched-1"
            tf = ToolFunction.from_callable(marker)
            self._tool_registry._files["x"] = FileEntry(
                file_hash="h",
                tools={tf.name: tf},
                funcs={tf.name: marker},
                fresh=True,
            )

        async def reload_tools(self) -> dict[str, str]:
            return {}

    schedule = Schedule(
        name="where",
        cron="0 12 * * *",
        task_content="",
        fire="tool",
        tool_name="marker",
        tool_args={},
        visibility="silent",
    )
    _chunks, ok, _unknown = await ScheduleRegistry._fire_tool(schedule, cast(Any, _Agent()), "schedule.silent")
    assert ok
    assert seen["workspace"] == str(tmp_path / "work")


@pytest.mark.anyio
async def test_failed_run_once_is_not_ok_and_does_not_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ScheduleRegistry, "_seconds_until_next", staticmethod(lambda *_a, **_k: 0.01))

    async def _approved(self: ScheduleRegistry, schedule: Schedule) -> bool:
        return True

    monkeypatch.setattr(ScheduleRegistry, "_is_approved", _approved)
    calls = 0

    async def boom() -> str:
        nonlocal calls
        calls += 1
        raise RuntimeError("disk full")

    class _Agent:
        def __init__(self) -> None:
            self._conversation = Conversation(messages=[{"role": "system", "content": "sys"}])
            self._tool_registry = ToolRegistry()
            self._workspace_path = tmp_path
            self._agent_path = tmp_path
            self.session_id = "sched-2"
            tf = ToolFunction.from_callable(boom)
            self._tool_registry._files["x"] = FileEntry(
                file_hash="h",
                tools={tf.name: tf},
                funcs={tf.name: boom},
                fresh=True,
            )

        @asynccontextmanager
        async def turn_lock(self) -> Any:
            yield

        async def reload_tools(self) -> dict[str, str]:
            return {}

        def set_pending_schedule_chunks(self, chunks: object) -> None:
            return None

    task = tmp_path / "once" / "TASK.md"
    task.parent.mkdir()
    task.write_text("once", encoding="utf-8")
    schedule = Schedule(
        name="once",
        cron="* * * * *",
        task_content="",
        fire="tool",
        tool_name="boom",
        tool_args={},
        visibility="silent",
        run_once=True,
        task_path=str(task),
    )
    registry = ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path))
    agent = _Agent()
    scope = anyio.CancelScope()
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, schedule, cast(Any, agent), scope, registry)
        for _ in range(30):
            await anyio.sleep(0.02)
            if calls:
                break
        await anyio.sleep(0.05)
        scope.cancel()
        tg.cancel_scope.cancel()
    assert calls == 1
    assert task.is_file()
    receipt = agent._conversation.messages[-1]["content"]
    assert "disk full" in receipt
    assert "] ok" not in receipt
    hold = json.loads((task.parent / "HELD.json").read_text(encoding="utf-8"))
    # The tool body was entered and raised, so whether its effect happened is unknown.
    assert hold["status"] == "uncertain"


class _PromptRun:
    def __init__(self, result: object) -> None:
        self.result = result

    def __aiter__(self) -> _PromptRun:
        return self

    async def __anext__(self) -> object:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None


def _prompt_agent(uncertain: bool) -> Any:
    class _Agent:
        def __init__(self) -> None:
            self._conversation = Conversation(messages=[{"role": "system", "content": "sys"}])
            self._conversation._persisted_bytes = 0
            self._uncertain = uncertain

        @asynccontextmanager
        async def turn_lock(self) -> Any:
            yield

        def run_streamed(self, user_message: dict[str, Any], *, response_kind: str | None = None) -> _PromptRun:
            self._conversation.add(user_message)
            if self._uncertain:
                self._conversation.annotate(
                    len(self._conversation.messages) - 1,
                    turn_effects=[{"certainty": "uncertain", "tool": "send"}],
                )
            return _PromptRun(
                AgentRunResult(
                    status=AgentRunStatus.COMPLETED,
                    stop_cause=AgentStopCause.MODEL_COMPLETED,
                    model_finish_reason="stop",
                    model_turns=1,
                    uncertain_effects=self._uncertain,
                )
            )

        def set_pending_schedule_chunks(self, chunks: object) -> None:
            return None

    return _Agent()


async def _run_prompt_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, uncertain: bool) -> Any:
    monkeypatch.setattr(ScheduleRegistry, "_seconds_until_next", staticmethod(lambda *_a, **_k: 0.01))

    async def _approved(self: ScheduleRegistry, schedule: Schedule) -> bool:
        return True

    monkeypatch.setattr(ScheduleRegistry, "_is_approved", _approved)
    task = tmp_path / "once" / "TASK.md"
    task.parent.mkdir()
    task.write_text("ping", encoding="utf-8")
    schedule = Schedule(
        name="once",
        cron="* * * * *",
        task_content="ping",
        visibility="silent",
        run_once=True,
        task_path=str(task),
    )
    registry = ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path))
    agent = _prompt_agent(uncertain)
    scope = anyio.CancelScope()
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, schedule, agent, scope, registry)
        for _ in range(40):
            await anyio.sleep(0.02)
            held = (task.parent / "HELD.json").is_file()
            if held or not task.is_file():
                break
        scope.cancel()
        tg.cancel_scope.cancel()
    return task, agent


@pytest.mark.anyio
async def test_prompt_one_shot_with_uncertain_effect_is_not_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, agent = await _run_prompt_once(tmp_path, monkeypatch, uncertain=True)
    assert task.is_file()
    hold = json.loads((task.parent / "HELD.json").read_text(encoding="utf-8"))
    assert hold["status"] == "uncertain"
    effects = agent._conversation.messages[-1]["turn_effects"]
    assert effects[0]["certainty"] == "uncertain"


@pytest.mark.anyio
async def test_prompt_one_shot_without_uncertain_effect_is_consumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _agent = await _run_prompt_once(tmp_path, monkeypatch, uncertain=False)
    assert not task.is_file()
    assert not (tmp_path / "once" / "HELD.json").is_file()


# ── workspace boundaries and held one-shots ─────────────────────────


@pytest.fixture
def _fast_and_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Collapse the cron wait and treat every schedule as approved (the gate has its own tests)."""
    monkeypatch.setattr(ScheduleRegistry, "_seconds_until_next", staticmethod(lambda *_a, **_k: 0.01))

    async def _approved(self: ScheduleRegistry, schedule: Schedule) -> bool:
        return True

    monkeypatch.setattr(ScheduleRegistry, "_is_approved", _approved)


def _sse_frame(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _tool_call_frame(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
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
                            "id": "c0",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


_STOP_FRAME: dict[str, Any] = {
    "id": "mock",
    "object": "chat.completion.chunk",
    "created": 0,
    "model": "test",
    "choices": [{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}],
}


class _ScriptedAi:
    """Mock upstream: one scripted SSE response per request, the last one repeats."""

    def __init__(self, scripts: list[dict[str, Any]]) -> None:
        self._scripts = scripts
        self.requests = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> str:
        async def handler(request: web.Request) -> web.StreamResponse:
            await request.json()
            index = min(self.requests, len(self._scripts) - 1)
            self.requests += 1
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(_sse_frame(self._scripts[index]))
            await response.write(b"data: [DONE]\n\n")
            return response

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        await web.SockSite(self._runner, sock).start()
        return f"http://127.0.0.1:{port}"

    async def cleanup(self) -> None:
        if self._runner is not None:
            with anyio.CancelScope(shield=True):
                await self._runner.cleanup()


# One tool file in the shared pack.  Three callers (two scheduled fires, one chat turn) each write a
# relative path under their own workspace.  The barrier is owned by the test, not by the tool module:
# every call drops an ``arrived-<workspace>`` file in ``PSI_TEST_BARRIER`` and waits (5s bound) until
# three exist, so the test passes only if the three calls really overlap, and it does so no matter
# how many module objects the loader creates for the pack.
_WRITE_NOTE_TOOL = textwrap.dedent(
    """
    import os

    import anyio

    from psi_agent.session.runtime_context import get_workspace

    async def write_note(text: str, rel_path: str = "out/note.txt") -> str:
        workspace = anyio.Path(get_workspace())
        barrier = anyio.Path(os.environ["PSI_TEST_BARRIER"])
        await barrier.mkdir(parents=True, exist_ok=True)
        await (barrier / f"arrived-{workspace.name}").write_text("x", encoding="utf-8")
        seen = 0
        with anyio.fail_after(5):
            while seen < 3:
                seen = len([p async for p in barrier.glob("arrived-*")])
                if seen < 3:
                    await anyio.sleep(0.01)
        await (barrier / f"seen-{workspace.name}").write_text(str(seen), encoding="utf-8")
        target = workspace / rel_path
        await target.parent.mkdir(parents=True, exist_ok=True)
        await target.write_text(text, encoding="utf-8")
        return str(target)
    """
)


async def _tree_digest(root: Path) -> dict[str, str]:
    """Every entry under *root* (files with sha256, directories marked), nothing excluded."""
    entries: dict[str, str] = {}
    async for path in anyio.Path(root).rglob("*"):
        rel = Path(str(path)).relative_to(root).as_posix()
        if await path.is_file():
            entries[rel] = hashlib.sha256(await path.read_bytes()).hexdigest()
        else:
            entries[rel + "/"] = "dir"
    return dict(sorted(entries.items()))


async def _wait_until_gone(path: anyio.Path, *, seconds: float = 15.0) -> None:
    """Return once *path* no longer exists; fail the test after *seconds*."""
    for _ in range(int(seconds / 0.02)):
        if not await path.exists():
            return
        await anyio.sleep(0.02)
    raise AssertionError(f"{path} still exists after {seconds}s")


def _write_note_schedule(name: str, text: str, task_path: anyio.Path) -> Schedule:
    return Schedule(
        name=name,
        cron="* * * * *",
        task_content="",
        fire="tool",
        tool_name="write_note",
        tool_args={"text": text},
        visibility="silent",
        run_once=True,
        task_path=str(task_path),
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_two_workspaces_sharing_a_pack_write_only_to_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One capability pack, three workspaces, three overlapping tool calls.

    Two workspaces fire a ``fire: tool`` one-shot (relative path) through ``_run_one``; a third
    runs a real ``SessionAgent`` chat turn whose scripted model calls the same tool.  All three
    calls sit inside the tool at the same moment (barrier, 5s bound), then write.  Each file must
    land under its own workspace, nothing in the process cwd, and the pack tree (every file and
    directory, with hashes) must be identical before and after.
    """
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("PSI_METRICS", "0")
    barrier = tmp_path / "barrier"
    monkeypatch.setenv("PSI_TEST_BARRIER", str(barrier))
    pack = tmp_path / "pack"
    await anyio.Path(pack / "tools").mkdir(parents=True)
    await anyio.Path(pack / "tools" / "write_note.py").write_text(_WRITE_NOTE_TOOL, encoding="utf-8")
    await anyio.Path(pack / "SOUL.md").write_text("shared pack\n", encoding="utf-8")
    cwd = tmp_path / "cwd"
    await anyio.Path(cwd).mkdir()
    monkeypatch.chdir(cwd)

    # Snapshot first: nothing has loaded or run yet, so any later difference came from running.
    pack_before = await _tree_digest(pack)

    server = _ScriptedAi([_tool_call_frame("write_note", {"text": "from-chat"}), _STOP_FRAME])
    base = await server.start()
    try:
        workspaces = {label: tmp_path / f"ws-{label}" for label in ("a", "b", "chat")}
        agents: dict[str, SessionAgent] = {}
        for label, ws in workspaces.items():
            await anyio.Path(ws).mkdir()
            # As in production (agent.py), each Session loads its own registry from the pack.
            own_tools = await ToolRegistry.load(pack / "tools", f"share-{label}-{tmp_path.name}")
            agents[label] = SessionAgent(
                ai_client=AiClient(base),
                conversation=Conversation(path=tmp_path / f"{label}.jsonl"),
                tool_registry=own_tools,
                workspace_path=ws,
                agent_path=pack,
            )
        tasks: dict[str, anyio.Path] = {}
        for label in ("a", "b"):
            tasks[label] = anyio.Path(workspaces[label]) / "schedules" / "note" / "TASK.md"
            await tasks[label].parent.mkdir(parents=True)
            await tasks[label].write_text("note", encoding="utf-8")

        async def run_scheduler(label: str) -> None:
            schedule = _write_note_schedule("note", f"from-{label}", tasks[label])
            registry = ScheduleRegistry(workspace=str(workspaces[label]), agent=str(pack))
            scope = anyio.CancelScope()
            async with anyio.create_task_group() as inner:
                inner.start_soon(ScheduleRegistry._run_one, schedule, agents[label], scope, registry)
                await _wait_until_gone(tasks[label])
                scope.cancel()
                inner.cancel_scope.cancel()

        async def ordinary_chat() -> None:
            async with aclosing(agents["chat"].run({"role": "user", "content": "write the note"})) as stream:
                async for _chunk in stream:
                    pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_scheduler, "a")
            tg.start_soon(run_scheduler, "b")
            tg.start_soon(ordinary_chat)
    finally:
        await server.cleanup()

    seen = {p.name: await p.read_text(encoding="utf-8") async for p in anyio.Path(barrier).glob("seen-*")}
    assert seen == {"seen-ws-a": "3", "seen-ws-b": "3", "seen-ws-chat": "3"}, (
        f"each call must have seen all three arrivals before writing: {seen}"
    )
    assert len({id(a._tool_registry) for a in agents.values()}) == 3, "each Session has its own registry"
    assert server.requests == 2, "the chat turn is one tool round plus the final answer"
    for label in ("a", "b", "chat"):
        out = anyio.Path(workspaces[label]) / "out"
        assert await (out / "note.txt").read_text(encoding="utf-8") == f"from-{label}", f"{label}: wrong file"
        assert [p.name async for p in out.iterdir()] == ["note.txt"]
    assert [p.name async for p in anyio.Path(cwd).iterdir()] == [], "a relative path leaked into the process cwd"
    assert await _tree_digest(pack) == pack_before, "the shared capability pack changed"
    for label in ("a", "b"):
        assert not await tasks[label].exists(), "the one-shot is consumed after its successful fire"


async def _drive(schedule: Schedule, agent: Any, registry: ScheduleRegistry, *, seconds: float) -> None:
    """Run one ``_run_one`` runner for *seconds*, then stop it (a process lifetime in miniature)."""
    scope = anyio.CancelScope()
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, schedule, agent, scope, registry)
        await anyio.sleep(seconds)
        scope.cancel()
        tg.cancel_scope.cancel()


class _FlakyToolAgent:
    """Just enough of a SessionAgent for ``_run_one``/``_fire_tool``; ``flaky`` fails *failures* times."""

    def __init__(self, tmp_path: Path, *, failures: int, installed: bool = True) -> None:
        self.calls = 0
        self._conversation = Conversation(messages=[{"role": "system", "content": "sys"}])
        self._conversation._persisted_bytes = 0
        self._workspace_path = tmp_path
        self._agent_path = tmp_path
        self.session_id = "sched"

        async def flaky() -> str:
            self.calls += 1
            if self.calls <= failures:
                raise RuntimeError("upstream refused")
            return "delivered"

        self._flaky = flaky
        self._tool_registry = ToolRegistry()
        if installed:
            self.install()

    def install(self) -> None:
        """Make the ``flaky`` tool callable (before this, a fire fails with "tool not found")."""
        tf = ToolFunction.from_callable(self._flaky)
        self._tool_registry._files["x"] = FileEntry(
            file_hash="h", tools={tf.name: tf}, funcs={tf.name: self._flaky}, fresh=True
        )

    @asynccontextmanager
    async def turn_lock(self) -> Any:
        yield

    async def reload_tools(self) -> dict[str, str]:
        return {}

    def set_pending_schedule_chunks(self, chunks: object) -> None:
        return None


def _flaky_schedule(task: anyio.Path) -> Schedule:
    return Schedule(
        name="once",
        cron="* * * * *",
        task_content="",
        fire="tool",
        tool_name="flaky",
        tool_args={},
        visibility="silent",
        run_once=True,
        task_path=str(task),
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_failed_one_shot_is_visible_after_restart_and_can_be_retried(tmp_path: Path) -> None:
    """A: fails -> HELD.json ``failed``.  B: a restarted runner is *kept alive* and still does not
    fire.  C: the user removes HELD.json while that runner is alive -> it fires on a later tick
    exactly once and the task is consumed."""
    task = anyio.Path(tmp_path) / "once" / "TASK.md"
    await task.parent.mkdir()
    await task.write_text("once", encoding="utf-8")
    held = task.parent / "HELD.json"
    # The tool is not installed yet, so the fire fails before the tool body runs: ``failed``.
    agent = _FlakyToolAgent(tmp_path, failures=0, installed=False)

    await _drive(
        _flaky_schedule(task), agent, ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path)), seconds=0.3
    )
    assert agent.calls == 0, "the tool never started"
    assert json.loads(await held.read_text(encoding="utf-8")) == {"status": "failed"}
    assert await task.exists(), "a failed one-shot keeps its TASK.md"

    # Restart: nothing in memory survives; only the files do.  The new runner stays alive from
    # here on, so what it does after the hold is removed is what a user would actually get.
    restarted = _FlakyToolAgent(tmp_path, failures=0)
    scope = anyio.CancelScope()
    registry = ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path))
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, _flaky_schedule(task), restarted, scope, registry)
        await anyio.sleep(0.3)
        assert restarted.calls == 0, "a restarted runner must not fire a held one-shot"
        assert json.loads(await held.read_text(encoding="utf-8")) == {"status": "failed"}

        await held.unlink()
        await _wait_until_gone(task, seconds=5.0)
        await anyio.sleep(0.2)  # room for a wrong second fire
        scope.cancel()
        tg.cancel_scope.cancel()

    assert restarted.calls == 1, "removing HELD.json must allow exactly one attempt by the live runner"
    assert not await held.exists()


async def test_held_one_shot_is_visible_through_schedule_manage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's window onto schedules is ``schedule_manage list`` / ``view``.

    One workspace holds three one-shots: ``held-a`` with a ``failed`` hold, ``held-b`` with an
    ``uncertain`` hold, and ``fine`` with none.  All four checks (list and view, each for both
    statuses) must hold, so the strict xfail flips only when every one of them is visible:

    - the ``list`` line of ``held-a`` carries ``failed`` (and not ``uncertain``), that of ``held-b``
      carries ``uncertain`` (and not ``failed``), and the ``fine`` line carries neither;
    - ``view held-a`` shows ``failed`` and ``view held-b`` shows ``uncertain``.
    """
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / "agents" / "desktop" / "tools"))
    tool = importlib.import_module("schedule_manage")
    ws = anyio.Path(tmp_path) / "work"
    holds = {"held-a": "failed", "held-b": "uncertain", "fine": ""}
    for name, status in holds.items():
        task = ws / "schedules" / name / "TASK.md"
        await task.parent.mkdir(parents=True)
        await task.write_text(
            f"---\nname: {name}\ndescription: send the note\ncron: '* * * * *'\nrun_once: true\n"
            "fire: tool\ntool: flaky\n---\n",
            encoding="utf-8",
        )
        if status:
            await (task.parent / "HELD.json").write_text(json.dumps({"status": status}), encoding="utf-8")

    listing = await tool.schedule_manage(action="list", workspace=str(ws))
    lines = {line.split(" ", 2)[1]: line for line in listing.splitlines() if line.startswith("- ")}
    assert set(lines) == set(holds), f"unexpected listing: {listing!r}"
    for name, status in holds.items():
        other = {"failed": "uncertain", "uncertain": "failed", "": ""}[status]
        if status:
            assert status in lines[name], f"list does not show the {status} hold on {name}: {listing!r}"
            assert other not in lines[name], f"list shows the wrong status on {name}: {listing!r}"
        else:
            assert "failed" not in lines[name], f"list shows a hold on a task that has none: {listing!r}"
            assert "uncertain" not in lines[name], f"list shows a hold on a task that has none: {listing!r}"

    for name in ("held-a", "held-b"):
        viewed = await tool.schedule_manage(action="view", schedule_name=name, workspace=str(ws))
        assert holds[name] in viewed, f"view does not show the {holds[name]} hold on {name}: {viewed!r}"


def _load_schedule_manage(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / "agents" / "desktop" / "tools"))
    return importlib.import_module("schedule_manage")


async def _held_task(ws: anyio.Path, name: str, status: str | None) -> anyio.Path:
    """Create ``ws/schedules/<name>/TASK.md`` (a ``fire: tool`` one-shot) and, if *status*, its hold."""
    task = ws / "schedules" / name / "TASK.md"
    await task.parent.mkdir(parents=True, exist_ok=True)
    await task.write_text(
        f"---\nname: {name}\ndescription: send the note\ncron: '* * * * *'\nrun_once: true\n"
        "fire: tool\ntool: flaky\n---\n",
        encoding="utf-8",
    )
    if status is not None:
        await (task.parent / "HELD.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    return task


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_failed_one_shot_can_be_retried_deliberately_and_fires_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live runner fails the one-shot before the tool starts (not installed yet) and holds it as
    ``failed``.  ``schedule_manage retry`` clears the hold; the same runner then fires it exactly
    once and the task is consumed."""
    tool = _load_schedule_manage(monkeypatch)
    ws = anyio.Path(tmp_path) / "work"
    task = await _held_task(ws, "once", None)
    held = task.parent / "HELD.json"
    agent = _FlakyToolAgent(tmp_path, failures=0, installed=False)

    scope = anyio.CancelScope()
    registry = ScheduleRegistry(workspace=str(ws), agent=str(tmp_path))
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, _flaky_schedule(task), agent, scope, registry)
        for _ in range(250):
            if await held.exists():
                break
            await anyio.sleep(0.02)
        assert json.loads(await held.read_text(encoding="utf-8")) == {"status": "failed"}
        await anyio.sleep(0.2)
        assert agent.calls == 0, "a held one-shot must not fire again by itself"
        agent.install()

        result = await tool.schedule_manage(action="retry", schedule_name="once", workspace=str(ws))
        assert "[Error]" not in result, result
        assert not await held.exists(), "retry must clear the hold"

        await _wait_until_gone(task, seconds=5.0)
        await anyio.sleep(0.2)  # room for a wrong second fire
        scope.cancel()
        tg.cancel_scope.cancel()

    assert agent.calls == 1, "exactly one deliberate retry after the pre-effect failure"
    assert not await held.exists()


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_uncertain_one_shot_retry_is_refused_without_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uncertain outcome may already have happened.  Without ``confirm_uncertain`` the hold
    stays, a live runner does not fire, and the refusal says why; with it the hold is cleared."""
    tool = _load_schedule_manage(monkeypatch)
    ws = anyio.Path(tmp_path) / "work"
    task = await _held_task(ws, "once", "uncertain")
    held = task.parent / "HELD.json"
    agent = _FlakyToolAgent(tmp_path, failures=0)

    scope = anyio.CancelScope()
    registry = ScheduleRegistry(workspace=str(ws), agent=str(tmp_path))
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, _flaky_schedule(task), agent, scope, registry)
        refused = await tool.schedule_manage(action="retry", schedule_name="once", workspace=str(ws))
        await anyio.sleep(0.3)
        assert "confirm_uncertain" in refused, refused
        assert "[Error]" in refused, refused
        assert json.loads(await held.read_text(encoding="utf-8")) == {"status": "uncertain"}
        assert agent.calls == 0, "a refused retry must not let the runner fire"
        assert await task.exists()

        accepted = await tool.schedule_manage(
            action="retry", schedule_name="once", workspace=str(ws), confirm_uncertain=True
        )
        assert "[Error]" not in accepted, accepted
        assert not await held.exists()
        await _wait_until_gone(task, seconds=5.0)
        await anyio.sleep(0.2)
        scope.cancel()
        tg.cancel_scope.cancel()

    assert agent.calls == 1


@pytest.mark.anyio
async def test_retry_needs_an_existing_held_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry is only for held one-shots: a task with no hold, a missing task and a bad name are all errors."""
    tool = _load_schedule_manage(monkeypatch)
    ws = anyio.Path(tmp_path) / "work"
    await _held_task(ws, "fine", None)

    not_held = await tool.schedule_manage(
        action="retry", schedule_name="fine", workspace=str(ws), confirm_uncertain=True
    )
    assert not_held.startswith("[Error]") and "not held" in not_held, not_held
    missing = await tool.schedule_manage(action="retry", schedule_name="nope", workspace=str(ws))
    assert missing.startswith("[Error]") and "not found" in missing, missing
    bad = await tool.schedule_manage(action="retry", schedule_name="../x", workspace=str(ws))
    assert bad.startswith("[Error]"), bad


@pytest.mark.anyio
async def test_unreadable_hold_still_reads_as_a_hold_and_needs_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner holds on the file's existence, so a garbled HELD.json must not look healthy."""
    tool = _load_schedule_manage(monkeypatch)
    ws = anyio.Path(tmp_path) / "work"
    task = await _held_task(ws, "odd", None)
    await (task.parent / "HELD.json").write_text("{not json", encoding="utf-8")

    listing = await tool.schedule_manage(action="list", workspace=str(ws))
    assert "held:unknown" in listing, listing
    refused = await tool.schedule_manage(action="retry", schedule_name="odd", workspace=str(ws))
    assert refused.startswith("[Error]") and "confirm_uncertain" in refused, refused
    assert await (task.parent / "HELD.json").exists()


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_direct_tool_that_raises_is_held_uncertain(tmp_path: Path) -> None:
    """The tool body ran and raised, so its effect is unknown: ``uncertain``, and no second fire."""
    task = anyio.Path(tmp_path) / "once" / "TASK.md"
    await task.parent.mkdir()
    await task.write_text("once", encoding="utf-8")
    agent = _FlakyToolAgent(tmp_path, failures=5)

    await _drive(
        _flaky_schedule(task), agent, ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path)), seconds=0.3
    )
    assert agent.calls == 1, "an uncertain one-shot must not be retried by later ticks"
    assert json.loads(await (task.parent / "HELD.json").read_text(encoding="utf-8")) == {"status": "uncertain"}
    assert await task.exists()


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_direct_tool_that_never_started_is_held_failed(tmp_path: Path) -> None:
    """Tool not found, and arguments that do not fit the signature, fail before the body runs."""
    for label, schedule_args, installed in (("missing", {}, False), ("badargs", {"nope": 1}, True)):
        root = anyio.Path(tmp_path) / label
        task = root / "once" / "TASK.md"
        await task.parent.mkdir(parents=True)
        await task.write_text("once", encoding="utf-8")
        schedule = _flaky_schedule(task)
        schedule.tool_args = schedule_args
        agent = _FlakyToolAgent(tmp_path, failures=0, installed=installed)

        await _drive(schedule, agent, ScheduleRegistry(workspace=str(root), agent=str(tmp_path)), seconds=0.3)
        assert agent.calls == 0, f"{label}: the tool body must not have run"
        hold = json.loads(await (task.parent / "HELD.json").read_text(encoding="utf-8"))
        assert hold == {"status": "failed"}, f"{label}: {hold}"
        assert await task.exists()


@pytest.mark.anyio
async def test_confirm_uncertain_must_be_a_real_boolean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ``True`` or the exact string ``"true"`` confirms; ``"false"``, ``"0"``, ``"yes"``, ``1``,
    ``""`` and the rest are refused and leave the hold in place."""
    tool = _load_schedule_manage(monkeypatch)
    ws = anyio.Path(tmp_path) / "work"
    task = await _held_task(ws, "once", "uncertain")
    held = task.parent / "HELD.json"

    for bad in ("false", "False", "0", "yes", "1", "TRUE", " true", "", 1, 0, None, "no"):
        refused = await tool.schedule_manage(
            action="retry", schedule_name="once", workspace=str(ws), confirm_uncertain=bad
        )
        assert refused.startswith("[Error]") and "confirm_uncertain" in refused, f"{bad!r}: {refused}"
        assert await held.exists(), f"{bad!r} must not clear the hold"
        assert not await (task.parent / "RETRY").exists()

    ok = await tool.schedule_manage(action="retry", schedule_name="once", workspace=str(ws), confirm_uncertain="true")
    assert not ok.startswith("[Error]"), ok
    assert not await held.exists()

    await (task.parent / "HELD.json").write_text(json.dumps({"status": "uncertain"}), encoding="utf-8")
    ok = await tool.schedule_manage(action="retry", schedule_name="once", workspace=str(ws), confirm_uncertain=True)
    assert not ok.startswith("[Error]"), ok


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_retry_fires_on_the_next_tick_even_when_the_cron_is_a_year_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A passed ``once_at`` leaves a cron that next matches a year from now.  The runner is asleep
    until then; ``retry`` must still make it fire within the next poll slice, exactly once."""
    tool = _load_schedule_manage(monkeypatch)
    monkeypatch.setattr(ScheduleRegistry, "_seconds_until_next", staticmethod(lambda *_a, **_k: 3600.0))
    monkeypatch.setattr(schedule_registry_module, "_RETRY_POLL_SECONDS", 0.02)
    ws = anyio.Path(tmp_path) / "work"
    task = await _held_task(ws, "once", "failed")
    held = task.parent / "HELD.json"
    agent = _FlakyToolAgent(tmp_path, failures=0)

    scope = anyio.CancelScope()
    registry = ScheduleRegistry(workspace=str(ws), agent=str(tmp_path))
    async with anyio.create_task_group() as tg:
        tg.start_soon(ScheduleRegistry._run_one, _flaky_schedule(task), agent, scope, registry)
        await anyio.sleep(0.3)
        assert agent.calls == 0, "control: without a retry the runner sleeps until the cron"

        result = await tool.schedule_manage(action="retry", schedule_name="once", workspace=str(ws))
        assert not result.startswith("[Error]"), result
        assert not await held.exists()

        await _wait_until_gone(task, seconds=3.0)
        await anyio.sleep(0.2)  # room for a wrong second fire
        scope.cancel()
        tg.cancel_scope.cancel()

    assert agent.calls == 1
    assert not await (task.parent / "RETRY").exists(), "the marker is consumed by the wake"


@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_and_approved")
async def test_uncertain_one_shot_is_held_not_retried(tmp_path: Path) -> None:
    """A prompt one-shot that finishes with an uncertain effect is held as ``uncertain``, stays
    on disk, and is not run again by later ticks or by a restarted registry."""
    task = anyio.Path(tmp_path) / "once" / "TASK.md"
    await task.parent.mkdir()
    await task.write_text("ping", encoding="utf-8")
    schedule = Schedule(
        name="once",
        cron="* * * * *",
        task_content="ping",
        visibility="silent",
        run_once=True,
        task_path=str(task),
    )
    agent = _prompt_agent(uncertain=True)
    runs = 0
    original = agent.run_streamed

    def counting(*args: Any, **kwargs: Any) -> Any:
        nonlocal runs
        runs += 1
        return original(*args, **kwargs)

    agent.run_streamed = counting

    await _drive(schedule, agent, ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path)), seconds=0.4)
    assert runs == 1, "later ticks must not run an uncertain one-shot again"
    assert json.loads(await (task.parent / "HELD.json").read_text(encoding="utf-8")) == {"status": "uncertain"}
    assert await task.exists()

    await _drive(schedule, agent, ScheduleRegistry(workspace=str(tmp_path), agent=str(tmp_path)), seconds=0.3)
    assert runs == 1, "a restarted registry must not retry it either"
