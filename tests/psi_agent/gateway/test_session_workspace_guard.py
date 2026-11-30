"""A session id with a guarded prefix must carry an explicit workspace under the root, or creation is refused.

Failure mode locked here: a call path creates a session with a guarded id
and no workspace, so ``workspace.strip() or self._default_workspace`` in ``SessionManager.create``
silently takes ``--default-workspace`` (the shared root), and that session's output lands in a
directory other sessions can read.

The guard sits in ``SessionManager.create``, which every creation path passes through.

The kernel does not know product names: prefix and root are two injected fields
(``_guarded_id_prefix`` / ``_guarded_workspace_root``) filled by ``Gateway.run``. With both empty the
guard does not exist and behavior is byte-identical to before.
"""

from __future__ import annotations

import os
from typing import Any

import anyio
import pytest

from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._session_manager import SessionManager

_PREFIX = "guarded-"


async def _make(tg: object, *, root: str, default_workspace: str) -> tuple[AIManager, SessionManager]:
    am = AIManager(_prefix="gw-test", _tg=tg)
    sm = SessionManager(
        _aim=am,
        _prefix="gw-test",
        _tg=tg,
        _default_workspace=default_workspace,
        _guarded_id_prefix=_PREFIX,
        _guarded_workspace_root=root,
    )
    await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")
    return am, sm


async def _drain(sm: SessionManager, am: AIManager) -> None:
    for info in await sm.list_all():
        await sm.delete(info.id)
    for info in await am.list_all():
        await am.delete(info.id)


@pytest.mark.anyio
async def test_explicit_workspace_under_root_is_accepted(tmp_path: Any) -> None:
    """An explicit workspace under the root passes (the healthy path)."""
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        good = os.path.join(root, "user-alice")
        info = await sm.create(ai_id="ai1", id="guarded-user-alice", workspace=good)
        assert info.workspace == good
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_missing_workspace_is_rejected_instead_of_eating_the_default(tmp_path: Any) -> None:
    """No workspace is refused, not silently placed in ``--default-workspace``.

    It also asserts nothing was created:
    an error that still leaves a session running in the root changes nothing.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        # Assert the message of this branch, not a generic "workspace". Removing the "empty workspace is
        # refused" branch would drop an empty string into the next check (``is_strictly_under("", root)`` is
        # always false) with a different message, and ``match="workspace"`` would stay green. An empty workspace
        # and a wrong one are different caller errors and the messages must differ.
        with pytest.raises(ValueError, match="refusing to fall back to the default workspace"):
            await sm.create(ai_id="ai1", id="guarded-user-alice")
        assert not sm.has("guarded-user-alice"), "拒绝了却还是把 session 建了出来"
        assert await sm.list_all() == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_workspace_equal_to_root_is_rejected(tmp_path: Any) -> None:
    """A workspace exactly equal to the root is refused.

    That is the faulty state: the workspace is ``/workspace`` itself. "Under the root" excludes the root,
    or the guard would miss this case.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        with pytest.raises(ValueError, match="workspace"):
            await sm.create(ai_id="ai1", id="guarded-user-alice", workspace=root)
        assert not sm.has("guarded-user-alice")
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_workspace_outside_root_is_rejected(tmp_path: Any) -> None:
    """A workspace outside the root is refused, and ``..`` traversal does not get back in.

    The second assertion guards against string-prefix checks: ``<root>/../elsewhere`` starts with the root
    literally but is not under it once normalized.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        outside = os.path.join(str(tmp_path), "elsewhere")
        with pytest.raises(ValueError, match="workspace"):
            await sm.create(ai_id="ai1", id="guarded-user-alice", workspace=outside)

        traversal = os.path.join(root, "..", "elsewhere", "user-alice")
        with pytest.raises(ValueError, match="workspace"):
            await sm.create(ai_id="ai1", id="guarded-user-bob", workspace=traversal)
        assert await sm.list_all() == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_sibling_directory_sharing_the_root_prefix_is_rejected(tmp_path: Any) -> None:
    """A same-prefix sibling such as ``<root>-evil`` is refused.

    A bare ``startswith(root)`` would let it through although it is not inside the root.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        with pytest.raises(ValueError, match="workspace"):
            await sm.create(ai_id="ai1", id="guarded-user-alice", workspace=root + "-evil")
        assert await sm.list_all() == []
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_direct_and_nested_workspaces_under_the_root_are_accepted(tmp_path: Any) -> None:
    """Both pass: a direct child of the root and a directory two levels below it.

    The nested shape pins the guard to "under the root", not "direct child of the root".
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        group = os.path.join(root, "team")
        private = os.path.join(root, "people", "user-b")
        assert (await sm.create(ai_id="ai1", id="guarded-team", workspace=group)).workspace == group
        assert (await sm.create(ai_id="ai1", id="guarded-user-b", workspace=private)).workspace == private
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_unguarded_ids_keep_eating_the_default_workspace(tmp_path: Any) -> None:
    """An id without the prefix is never affected: the fallback stays.

    The installed desktop build and SPA-created sessions rely on it (the desktop has one workspace and every session
    should land there). If the guard dropped the prefix condition, creating sessions would fail on the installed build.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        info = await sm.create(ai_id="ai1", id="some-spa-session")
        assert info.workspace == root, "非受管 id 的 --default-workspace 兜底被误伤"
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_guard_is_inert_when_not_configured(tmp_path: Any) -> None:
    """With both fields empty the guard does not exist, byte-identical to before.

    "Off by default" means the guard is absent, not a config value, so this assertion is strict
    (same design as ``PSI_DEBUG_MODULES``). A process that configures no guarded root takes this path.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am = AIManager(_prefix="gw-test", _tg=tg)
        sm = SessionManager(_aim=am, _prefix="gw-test", _tg=tg, _default_workspace=root)
        await am.create(provider="o", model="m", api_key="k", base_url="b", id="ai1")
        info = await sm.create(ai_id="ai1", id="guarded-user-alice")
        assert info.workspace == root
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_restore_is_exempt_so_existing_sessions_are_not_migrated(tmp_path: Any) -> None:
    """``skip_workspace_guard=True`` lets a session through. It is for state restore only.

    Restore re-launches something that exists; it is not creation. Blocking sessions whose workspace already
    points at the root would stop them from starting, and the next spawn would derive the workspace by the
    correct rule, effectively migrating them: history stays under appdata by session_id, but their earlier
    output stays in the root and the agent no longer sees its old files. Migration is a separate decision made
    elsewhere, so restore must pass and the adopt WARNING keeps them visible.
    """
    root = os.path.join(str(tmp_path), "workspace")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        am, sm = await _make(tg, root=root, default_workspace=root)
        # Reproduce the faulty state: the workspace is the root itself.
        info = await sm.create(ai_id="ai1", id="guarded-user-alice", workspace=root, skip_workspace_guard=True)
        assert info.workspace == root, "恢复出来的 workspace 被悄悄改掉了 —— 恢复不迁移任何 session"
    finally:
        await _drain(sm, am)
        await tg.__aexit__(None, None, None)
