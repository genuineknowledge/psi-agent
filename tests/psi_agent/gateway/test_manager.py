from __future__ import annotations

import sys
from typing import cast

import anyio
import pytest
from anyio.abc import TaskGroup

from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._manager import _socket_path, _wait_socket
from psi_agent.runtime._session_manager import SessionInfo, SessionManager, _SessionEntry
from psi_agent.session import live_agent
from psi_agent.session.agent import SessionAgent


def _is_socket_path(path: str) -> bool:
    """Whether *path* looks like the transport the current platform uses.

    ``_socket_path`` yields a ``.sock`` file on POSIX but a ``\\\\.\\pipe\\...``
    Named Pipe on Windows, so asserting on ``.sock`` alone passes in CI (Linux
    only) while failing on every Windows dev machine.
    """
    if sys.platform == "win32":
        return path.startswith("\\\\.\\pipe\\")
    return path.endswith(".sock")


async def _close(tg: TaskGroup) -> None:
    """Cancel the services started under *tg*, then exit the group.

    The managers spawn long-lived server tasks that never return on their own,
    so exiting the group normally would wait for them forever. Cancelling first
    also keeps a failed assertion in the test body a plain failure instead of
    turning it into a hang.
    """
    tg.cancel_scope.cancel()
    await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_aimanager_create_list_delete(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)

        info = await mgr.create(
            provider="openai", model="gpt-4o", api_key="sk-test", base_url="https://api.example.com"
        )
        assert info.provider == "openai"
        assert info.model == "gpt-4o"
        assert _is_socket_path(info.socket)

        items = await mgr.list_all()
        assert len(items) == 1
        assert items[0].id == info.id

        await mgr.delete(info.id)

        items = await mgr.list_all()
        assert len(items) == 0
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_delete_nonexistent(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        with pytest.raises(LookupError, match="not found"):
            await mgr.delete("no-such-id")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_duplicate_id(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        info = await mgr.create(provider="o", model="m", api_key="k", base_url="b", id="dup")
        with pytest.raises(ValueError, match="already exists"):
            await mgr.create(provider="o", model="m", api_key="k", base_url="b", id="dup")
        await mgr.delete(info.id)
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_has_and_get_socket(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        info = await mgr.create(provider="o", model="m", api_key="k", base_url="b")
        assert mgr.has(info.id)
        assert not mgr.has("nonexistent")
        assert mgr.get_socket(info.id) == info.socket
        socket = mgr.get_socket("nonexistent")
        assert _is_socket_path(socket)
        await mgr.delete(info.id)
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_auto_uuid(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        info = await mgr.create(provider="o", model="m", api_key="k", base_url="b")
        assert len(info.id) == 32
        await mgr.delete(info.id)
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_sessionmanager_create_delete(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)

        await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")

        info = await sm.create(ai_id="ai1", workspace=str(tmp_path))
        assert info.ai_id == "ai1"
        assert _is_socket_path(info.channel_socket)

        items = await sm.list_all()
        assert len(items) == 1

        await sm.delete(info.id)
        items = await sm.list_all()
        assert len(items) == 0

        await am.delete("ai1")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_list_all_marks_a_missing_recorded_pack(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)
        present = anyio.Path(str(tmp_path)) / "pack"
        await present.mkdir()
        gone = str(anyio.Path(str(tmp_path)) / "gone")
        await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), agent=str(present), id="present")
        missing = await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), agent=gone, id="gone")
        await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), id="empty")
        assert missing.agent_missing is True
        infos = {info.id: info for info in await sm.list_all()}
        assert infos["present"].agent_missing is False
        assert infos["gone"].agent_missing is True
        assert infos["empty"].agent_missing is False
        await sm.delete("present")
        await sm.delete("gone")
        await sm.delete("empty")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_sessionmanager_create_without_ai(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)
        info = await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), id="s1")
        assert info.ai_id == "no-such-ai"
        await sm.delete("s1")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_sessionmanager_duplicate_id(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)

        await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")

        info = await sm.create(ai_id="ai1", workspace=str(tmp_path), id="dup")
        with pytest.raises(ValueError, match="already exists"):
            await sm.create(ai_id="ai1", workspace=str(tmp_path), id="dup")
        await sm.delete(info.id)
        await am.delete("ai1")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_sessionmanager_has_and_get_socket(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)

        await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")

        info = await sm.create(ai_id="ai1", workspace=str(tmp_path))
        assert sm.has(info.id)
        assert not sm.has("nonexistent")
        assert sm.get_socket(info.id) == info.channel_socket
        with pytest.raises(LookupError):
            sm.get_socket("nonexistent")
        await sm.delete(info.id)
        await am.delete("ai1")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_delete_removes_socket_file(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        info = await mgr.create(provider="o", model="m", api_key="k", base_url="b")
        assert await anyio.Path(info.socket).exists()
        await mgr.delete(info.id)
        assert not await anyio.Path(info.socket).exists()
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_recreate_same_id_after_delete(sock_prefix: str) -> None:
    # Regression: delete must remove the socket file so the same id can
    # be recreated without hitting EADDRINUSE on the leftover socket.
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        await mgr.create(provider="o", model="m", api_key="k", base_url="b", id="reuse")
        await mgr.delete("reuse")
        info = await mgr.create(provider="o", model="m", api_key="k", base_url="b", id="reuse")
        assert info.id == "reuse"
        await mgr.delete("reuse")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_sessionmanager_delete_removes_socket_file(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)
        await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")
        info = await sm.create(ai_id="ai1", workspace=str(tmp_path))
        assert await anyio.Path(info.channel_socket).exists()
        await sm.delete(info.id)
        assert not await anyio.Path(info.channel_socket).exists()
        await am.delete("ai1")
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_aimanager_rollback_when_wait_socket_fails(sock_prefix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # G: if the service never becomes ready, create() must roll back the entry
    # and cancel the task instead of leaving a zombie registration.
    async def _never_ready(*args: object, **kwargs: object) -> None:
        raise TimeoutError("not ready")

    monkeypatch.setattr("psi_agent.runtime._ai_manager._wait_socket", _never_ready)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        with pytest.raises(TimeoutError):
            await mgr.create(provider="o", model="m", api_key="k", base_url="b", id="rollback")
        assert not mgr.has("rollback")
        assert await mgr.list_all() == []
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_wait_socket_times_out_on_dead_socket(sock_prefix: str) -> None:
    # An unbounded _wait_socket retries forever, so a service that never
    # comes up hangs its caller instead of letting create() roll back.
    path = _socket_path(sock_prefix, "ais", "never-listens")
    with anyio.fail_after(10):
        with pytest.raises(TimeoutError, match="not ready within"):
            await _wait_socket(path, timeout_sec=0.3)


@pytest.mark.anyio
async def test_aimanager_persist_called_on_create_delete(sock_prefix: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    call_count = 0

    async def fake_persist() -> None:
        nonlocal call_count
        call_count += 1

    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg, _persist=fake_persist)
        info = await mgr.create(provider="o", model="m", api_key="k", base_url="b")
        assert call_count == 1
        await mgr.delete(info.id)
        assert call_count == 2
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_sessionmanager_persist_called_on_create_delete(sock_prefix: str, tmp_path: str) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    call_count = 0

    async def fake_persist() -> None:
        nonlocal call_count
        call_count += 1

    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg, _persist=fake_persist)
        info = await sm.create(ai_id="ai1", workspace=str(tmp_path))
        assert call_count == 1
        await sm.delete(info.id)
        assert call_count == 2
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_agent_id_is_bound_when_the_session_starts_not_re_resolved_on_listing(
    sock_prefix: str, tmp_path: str
) -> None:
    """A pack path that is a symlink can be retargeted after the Session loaded it.

    The Session keeps using the directory it resolved at startup (its tool registry reloads
    from that resolved path), so that is the identity to publish. Re-resolving on every
    listing would report the new target, which the running Session never loaded, and a
    client comparing it with a run's recorded pack would match the wrong thing.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)
        root = anyio.Path(str(tmp_path))
        pack_a, pack_b, link = root / "pack-a", root / "pack-b", root / "pack-link"
        await pack_a.mkdir()
        await pack_b.mkdir()
        await link.symlink_to(pack_a)
        bound = str(await pack_a.resolve())

        created = await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), agent=str(link), id="linked")
        assert created.agent_id == bound
        assert created.agent == str(link), "the recorded path is what the user chose; it is not rewritten"

        await link.unlink()
        await link.symlink_to(pack_b)  # retarget while the Session is running
        (info,) = [i for i in await sm.list_all() if i.id == "linked"]
        assert info.agent_id == bound, "still the pack the Session loaded, not the retargeted one"
        assert info.agent_missing is False

        # The missing-pack check is separate: it still follows the recorded path.
        await link.unlink()
        (info,) = [i for i in await sm.list_all() if i.id == "linked"]
        assert info.agent_missing is True
        assert info.agent_id == bound, "a vanished link does not change what was bound"
        await sm.delete("linked")
    finally:
        await _close(tg)


class _FakeLiveAgent:
    def __init__(self, tools: set[str]) -> None:
        self._tools = tools

    def has_tool(self, name: str) -> bool:
        return name in self._tools


@pytest.mark.anyio
async def test_listing_reports_whether_the_live_session_has_the_resume_tool(sock_prefix: str, tmp_path: str) -> None:
    """``method_resume`` is read from the Session's loaded tools, not guessed from its pack."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)
        for sid in ("with-tool", "without-tool"):
            await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), id=sid)
        # An entry no Session is serving (as between restarts): nothing registered to ask.
        idle = SessionInfo(
            id="not-serving",
            backend_type="ai",
            backend_id="no-such-ai",
            workspace=str(tmp_path),
            channel_socket="unused",
        )
        sm._entries[idle.id] = _SessionEntry(scope=anyio.CancelScope(), info=idle)
        with (
            live_agent.register("with-tool", cast(SessionAgent, _FakeLiveAgent({"run_method_resume"}))),
            live_agent.register("without-tool", cast(SessionAgent, _FakeLiveAgent({"read"}))),
        ):
            seen = {i.id: i.method_resume for i in await sm.list_all()}
        assert seen["with-tool"] is True
        assert seen["without-tool"] is False
        assert seen["not-serving"] is None, "no live Session to ask: unverifiable, not false"
        sm._entries.pop("not-serving")
        for sid in ("with-tool", "without-tool"):
            await sm.delete(sid)
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_agent_id_is_what_the_session_resolved_even_if_the_link_moves_right_after(
    sock_prefix: str, tmp_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retarget lands between the Session's own resolution and any second one.

    The Session resolves ``agent`` itself when it starts. If the Gateway then resolved the
    same path again to label the session, a symlink retargeted in the gap would label it
    with a pack it never loaded. The label must be the Session's own resolved path.
    """
    root = anyio.Path(str(tmp_path))
    pack_a, pack_b, link = root / "pack-a", root / "pack-b", root / "pack-link"
    await pack_a.mkdir()
    await pack_b.mkdir()
    await link.symlink_to(pack_a)
    session_resolved = str(await pack_a.resolve())

    real_resolve = anyio.Path.resolve
    resolutions: list[str] = []

    async def resolve_then_retarget(self: anyio.Path, strict: bool = False) -> anyio.Path:
        result = await real_resolve(self, strict)
        if str(self) == str(link):
            resolutions.append(str(result))
            if len(resolutions) == 1:
                # Immediately after the Session's own resolution, move the link.
                await link.unlink()
                await link.symlink_to(pack_b)
        return result

    monkeypatch.setattr(anyio.Path, "resolve", resolve_then_retarget)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix=sock_prefix, _tg=tg)
        sm = SessionManager(_aim=am, _prefix=sock_prefix, _tg=tg)
        info = await sm.create(ai_id="no-such-ai", workspace=str(tmp_path), agent=str(link), id="racy")
        assert resolutions[0] == session_resolved, "the Session resolved the link while it pointed at pack A"
        assert info.agent_id == session_resolved, "labelled with the Session's own resolution"
        assert info.agent_id != str(await pack_b.resolve())
        assert len(resolutions) == 1, "the Gateway did not resolve the link a second time"
        await sm.delete("racy")
    finally:
        await _close(tg)
