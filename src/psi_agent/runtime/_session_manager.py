from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import anyio
from loguru import logger

from psi_agent._workspace_paths import ensure_workspace_dir, is_strictly_under
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._manager import (
    _ensure_socket_dir,
    _new_uuid,
    _noop,
    _remove_socket,
    _socket_path,
    _wait_socket,
)
from psi_agent.runtime._router_manager import RouterManager
from psi_agent.session import Session, live_agent
from psi_agent.session.schedule_registry import ACTIVATE_ALL

_METHOD_RUN_DIRS = (".psi/method/runs", ".psi/fusion-flow/runs")


async def method_attentions(workspace: str) -> list[dict[str, str]]:
    """Every waiting Method question under *workspace*, oldest first.

    The desktop pack persists these as JSON. This reader does not import that
    pack. Each item is ``{"run_id", "request_id", "question", "created_at"}``, plus
    ``origin_session_id`` and ``origin_agent`` (the resolved capability pack path) when the
    run file records which Session, running which pack, started the run.
    Order is the run file's ``created_at``, falling back to the file mtime only
    for files written before that field existed (or with an unparseable value),
    then ``run_id`` so ties are deterministic. The pack stamps ``created_at``
    once at creation and keeps it across rewrites, so a run that waits again at a
    later Human Step does not move in the list. Run ids are random, so sorting by
    id alone is not creation order. Completed runs and unreadable files are skipped.
    """
    if not workspace.strip():
        return []
    root = anyio.Path(workspace)
    found: list[tuple[float, str, dict[str, str]]] = []
    for relative in _METHOD_RUN_DIRS:
        directory = root / relative
        if not await directory.is_dir():
            continue
        async for path in directory.glob("*.json"):
            item = await _attention_item(path)
            if item is not None:
                found.append(item)
    found.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in found]


async def _attention_item(path: anyio.Path) -> tuple[float, str, dict[str, str]] | None:
    try:
        payload = json.loads(await path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("status") != "waiting_for_human":
        return None
    request = payload.get("prepared_request")
    run_id = payload.get("run_id")
    if not isinstance(request, dict) or not isinstance(run_id, str) or not run_id:
        return None
    question = request.get("question")
    request_id = request.get("request_id")
    if not isinstance(question, str) or not question.strip():
        return None
    if not isinstance(request_id, str) or not request_id:
        return None
    created_at = payload.get("created_at")
    moment: datetime | None = None
    if isinstance(created_at, str) and created_at:
        try:
            moment = datetime.fromisoformat(created_at)
        except ValueError:
            moment = None
    if moment is None:
        try:
            moment = datetime.fromtimestamp((await path.stat()).st_mtime, tz=UTC)
        except OSError:
            return None
        created_at = moment.isoformat()
    elif moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    item = {
        "run_id": run_id,
        "request_id": request_id,
        "question": question,
        "created_at": str(created_at),
    }
    # The Session whose tool call started the run, when the run file records it. Runs
    # written before that field existed simply omit the key.
    for key in ("origin_session_id", "origin_agent"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            item[key] = value
    return (moment.timestamp(), run_id, item)


@dataclass
class SessionInfo:
    id: str
    backend_type: str
    backend_id: str
    workspace: str
    """User workspace (open folder). Relative file IO / project files live here."""

    channel_socket: str
    # Surfaced to REST / state. Empty → Session treats agent ≡ workspace.
    agent: str = ""
    """Agent package path (tools/system). Empty → single-root compat."""

    active_schedules: tuple[str, ...] = ()
    """Schedule names this Session activates (i.e. actually fires); ``("*",)`` = all.

    Activation is a property of **(session x schedule)**: every Session on a
    workspace reads every entry, but each fires only the ones in its own list.
    ``SchedulerManager`` keeps exactly one fully activated (``("*",)``) scheduler
    Session per workspace, and that Session is **entirely hidden** from the SPA
    and from ``state/latest.json`` (filtered out of ``list_all`` by default,
    skipped when persisting) — deliberately so: it is not a user session, and listing it
    would only invite someone to delete it.
    """

    deactive_schedules: tuple[str, ...] = ()
    """Schedule names excluded from ``active_schedules`` (blacklist, wins over it).

    A wildcard whitelist plus a blacklist is the only way to say "all of these
    except a few": a whitelist is an enumeration and cannot cover a ``TASK.md``
    created after startup, whereas the wildcard does, with the blacklist carving
    out the entries assigned elsewhere.
    """

    agent_id: str = ""
    """Resolved absolute path of the capability pack this Session loaded (its workspace when
    ``agent`` is empty): the value a tool reads as the current agent path. A client compares
    it with a run's ``origin_agent`` to find a Session that has the same tools.

    Bound once, when the Session starts, because that is when the Session resolves its own
    pack path and loads its tools from it (刻意为之). Re-resolving on every listing would follow a
    symlink that was retargeted afterwards and report a pack this Session never loaded. Not
    written into ``state/latest.json``; a restored Session binds it again on its next start."""

    method_resume: bool | None = None
    """Whether the live Session has the ``run_method_resume`` tool loaded: ``True`` / ``False``
    when it is serving and could be asked, ``None`` when there is no live Session to ask (not
    serving yet or any more), which a client must treat as "unverified", not as "no".
    Recomputed on ``list_all``; not written into ``state/latest.json``."""

    agent_missing: bool = False
    """True when ``agent`` names a directory and that directory is gone.

    Recomputed on create and on ``list_all``. Not written into ``state/latest.json``.
    A missing pack is not replaced with the default pack; the SPA reads this flag
    and shows the session as needing attention.
    """

    attentions: list[dict[str, str]] = field(default_factory=list)
    """Every Method question waiting on this workspace, oldest first.

    ``list_all`` reads them from the job files the desktop pack already writes.
    Each item has ``run_id``, ``request_id``, ``question`` and ``created_at``.
    The SPA lists one row per item under "needs your attention". Not written
    into ``state/latest.json``.
    """

    attention: dict[str, str] | None = None
    """First item of ``attentions``, or None. Kept for SPA builds that predate the list.

    Old clients that ignore an unknown field still read ``id``, ``workspace``
    and ``agent``. Not written into ``state/latest.json``.
    """

    @property
    def scheduler(self) -> bool:
        """Whether this Session is the workspace's fully activated scheduler.

        Used for ``list_all`` filtering and REST display; the authoritative
        ownership information lives in ``active_schedules``.
        """
        return ACTIVATE_ALL in self.active_schedules

    @property
    def ai_id(self) -> str:
        """Compatibility alias for clients that still create direct-AI sessions."""
        return self.backend_id


@dataclass
class _SessionEntry:
    scope: anyio.CancelScope
    info: SessionInfo


@dataclass
class SessionManager:
    _aim: AIManager
    _prefix: str
    _tg: Any  # anyio.TaskGroup (a third-party type ty does not recognise)
    _rm: RouterManager | None = None
    _entries: dict[str, _SessionEntry] = field(default_factory=dict)
    _lock: anyio.Lock = field(default_factory=anyio.Lock)
    _persist: Callable[[], Awaitable[None]] = _noop
    # Injected by Gateway.run from --default-agent / --default-workspace / --appdata.
    _default_agent: str = ""
    _default_workspace: str = ""
    _appdata: str = ""
    # The two parameters of the check "a Session whose id starts with X must be
    # given an explicit workspace, and that workspace must fall under Y". Leave
    # both empty → the check does not exist at all (see
    # ``_check_workspace_guard``). **Deliberately injected parameters rather
    # than a hard-coded prefix string**: the kernel should not know product
    # names, and a kernel that reads hard-coded
    # product-layer values depends on the layer above it. The only place that fills
    # these is ``Gateway.run``.
    _guarded_id_prefix: str = ""
    _guarded_workspace_root: str = ""

    async def create(
        self,
        backend_type: str = "ai",
        backend_id: str = "",
        *,
        ai_id: str = "",
        id: str = "",
        workspace: str = "",
        agent: str = "",
        active_schedules: tuple[str, ...] = (),
        deactive_schedules: tuple[str, ...] = (),
        skip_workspace_guard: bool = False,
    ) -> SessionInfo:
        """Spawn a Session.

        *agent* / *workspace* fall back to Gateway defaults when
        omitted. ``Session(agent=…)`` then loads the capability pack
        from that directory; this only passes the path in.

        *active_schedules* / *deactive_schedules* name, per entry, which schedules
        this Session fires (``("*",)`` = all; empty by default = none, with the
        blacklist subtracting first). The fully activated Session is created by
        ``SchedulerManager``, deduplicated per workspace and hidden from SPA /
        state. Ordinary callers pass neither argument.

        *skip_workspace_guard* is only for **state restore** (``Gateway.run``):
        restore brings back something that already exists, it does not create
        it. Sessions whose workspace is the shared root would be rejected
        and then silently migrated if the check ran on restore -- see
        ``_check_workspace_guard`` for details.
        """
        session_id = id or _new_uuid()
        # The check has to run **before** the ``or`` fallback on the next line
        # -- once that fallback kicks in, the information "did the caller
        # actually pass a workspace" is lost for good, which is how sessions
        # whose workspace is the shared root would slip through.
        if not skip_workspace_guard:
            self._check_workspace_guard(session_id, workspace)
        workspace = workspace.strip() or self._default_workspace or os.getcwd()
        # Intentional: GET /defaults only announces the path; mkdir here at
        # Session create / start-chat so Haitun open does not leave an empty
        # Desktop folder.
        workspace = await ensure_workspace_dir(workspace)
        agent = agent.strip() or self._default_agent
        backend_id = backend_id or ai_id
        upstream_socket = self.resolve_backend_socket(backend_type, backend_id)
        async with self._lock:
            logger.debug(f"SessionManager: acquired lock for create {session_id!r}")
            if session_id in self._entries:
                raise ValueError(f"Session {session_id!r} already exists")
            channel_socket = _socket_path(self._prefix, "channels", session_id)
            await _ensure_socket_dir(channel_socket)
            # Hand paths to Session. Empty agent → Session uses workspace.
            sess = Session(
                workspace=workspace,
                agent=agent,
                appdata=self._appdata,
                channel_socket=channel_socket,
                ai_socket=upstream_socket,
                session_id=session_id,
                active_schedules=",".join(active_schedules),
                deactive_schedules=",".join(deactive_schedules),
            )
            scope = anyio.CancelScope()

            async def _run_session() -> None:
                try:
                    with scope:
                        await sess.run()
                except Exception as e:
                    logger.error(f"Session {session_id!r} crashed: {e!r}")
                    async with self._lock:
                        self._entries.pop(session_id, None)
                    await self._persist()

            logger.debug(f"SessionManager: starting session {session_id!r} task")
            self._tg.start_soon(_run_session)
            info = SessionInfo(
                id=session_id,
                backend_type=backend_type,
                backend_id=backend_id,
                workspace=workspace,
                channel_socket=channel_socket,
                agent=agent,
                active_schedules=active_schedules,
                deactive_schedules=deactive_schedules,
            )
            self._entries[session_id] = _SessionEntry(scope=scope, info=info)
        try:
            await _wait_socket(info.channel_socket)
        except Exception:
            logger.warning(f"Session {session_id!r} did not become ready, rolling back")
            with anyio.CancelScope(shield=True):
                async with self._lock:
                    self._entries.pop(session_id, None)
                    scope.cancel()
                    await _remove_socket(info.channel_socket)
                await self._persist()
            raise
        await self._persist()
        await self._note_agent_missing(info)
        # Bound here, once, from what the Session itself resolved. The Session set it before
        # it began serving, so it is ready by now; resolving ``agent`` again here would follow
        # a symlink retargeted since and label the Session with a pack it never loaded.
        info.agent_id = sess.resolved_agent_path
        logger.info(
            f"Session {session_id!r} created on {info.channel_socket} "
            f"-> {backend_type} {backend_id!r} agent={agent!r} workspace={workspace!r}"
        )
        return info

    async def _note_agent_missing(self, info: SessionInfo) -> None:
        recorded = info.agent.strip()
        info.agent_missing = bool(recorded) and not await anyio.Path(recorded).exists()

    def _check_workspace_guard(self, session_id: str, workspace: str) -> None:
        """Sessions with a guarded prefix: the workspace must be given
        explicitly and must fall strictly under the guarded root, otherwise
        creation is refused.

        This guards against sessions whose workspace falls back to the shared
        root, so one person's agent output lands in a directory other people can
        read. A channel manager that always passes a non-empty workspace never
        reaches the fallback below, but some other caller might create a session
        with a guarded-shape id and no workspace. **No guessing at who would do
        that**: the check lives here, every session-creating path must go through
        this point, so whatever that path is, it cannot get through.

        Why "refuse" rather than "fall back to a derived value": a derived value
        cannot be computed here -- the kernel does not know the per-surface rules for
        deriving a workspace (that is the channel manager's job), and inventing
        one on the spot would only create another directory shape. An error, by
        contrast, points straight at the call site that is missing the argument.

        If either field is empty → the check does not exist, return
        immediately. "Off by default" is the **absence** of the check, not a
        configuration value.
        """
        prefix = self._guarded_id_prefix
        root = self._guarded_workspace_root
        if not prefix or not root or not session_id.startswith(prefix):
            return
        given = workspace.strip()
        if not given:
            raise ValueError(
                f"Session '{session_id}' needs an explicit workspace under '{root}': "
                "refusing to fall back to the default workspace, which would put this "
                "session's output in the shared root directory"
            )
        if not is_strictly_under(given, root):
            raise ValueError(
                f"Session '{session_id}' workspace '{given}' is not strictly under '{root}': "
                "refusing to create it there"
            )

    def resolve_backend_socket(self, backend_type: str, backend_id: str) -> str:
        if backend_type == "ai":
            return self._aim.get_socket(backend_id)
        if backend_type == "router":
            if self._rm is None:
                raise LookupError("Router manager is not configured")
            return self._rm.get_socket(backend_id)
        raise ValueError("backend_type must be either 'ai' or 'router'")

    async def delete(self, session_id: str) -> None:
        async with self._lock:
            logger.debug(f"SessionManager: acquired lock for delete {session_id!r}")
            if session_id not in self._entries:
                raise LookupError(f"Session {session_id!r} not found")
            entry = self._entries.pop(session_id)
            entry.scope.cancel()
            await _remove_socket(entry.info.channel_socket)
        await self._persist()
        logger.info(f"Session {session_id!r} deleted")

    async def list_all(self, *, include_scheduler: bool = False) -> list[SessionInfo]:
        """List the user sessions.

        Scheduler Sessions are **not** included by default (deliberately so: they are not
        user sessions, and listing them in the SPA only invites deletion). Pass
        ``include_scheduler=True`` for operational or internal dedup use.
        """
        infos = [e.info for e in list(self._entries.values())]
        for info in infos:
            await self._note_agent_missing(info)
            live = live_agent.get(info.id)
            info.method_resume = None if live is None else live.has_tool("run_method_resume")
            info.attentions = await method_attentions(info.workspace)
            info.attention = info.attentions[0] if info.attentions else None
        if include_scheduler:
            return infos
        return [info for info in infos if not info.scheduler]

    def get_socket(self, session_id: str) -> str:
        if session_id not in self._entries:
            raise LookupError(f"Session {session_id!r} not found")
        return self._entries[session_id].info.channel_socket

    def has(self, session_id: str) -> bool:
        return session_id in self._entries

    async def refresh_agent_missing(self, session_id: str) -> bool:
        """Recompute whether the recorded pack directory is gone.

        Chat uses this before a turn. A stale ``False`` from create time would
        let a later deletion talk to the model with no pack.
        """
        info = self.get_info(session_id)
        await self._note_agent_missing(info)
        return info.agent_missing

    def get_info(self, session_id: str) -> SessionInfo:
        if session_id not in self._entries:
            raise LookupError(f"Session {session_id!r} not found")
        return self._entries[session_id].info

    def get_workspace(self, session_id: str) -> str:
        return self.get_info(session_id).workspace

    def get_agent(self, session_id: str) -> str:
        return self.get_info(session_id).agent

    def get_backend_id(self, session_id: str) -> str:
        """Backend id the session is attached to — needed when a scheduler Session reuses the same AI instance."""
        return self.get_info(session_id).backend_id

    def stop_turn(self, session_id: str) -> bool:
        """Ask the session's in-flight turn to stop; ``True`` when it did.

        ``False`` is the honest answer for "nothing to stop": no session with
        that id, a session whose ``SessionAgent`` is not serving (never spawned,
        or between restarts), or simply no turn on the wire right now.  The
        caller turns that into a 200 with ``stopped: false`` rather than an
        error — Stop is idempotent by definition, and a double click is not a
        failure.

        The turn itself runs in this process (``SessionManager`` spawns Sessions
        as tasks, and ``session.live_agent`` registers each one while it serves),
        so this is a direct call into the agent that owns the turn.  Nothing here
        cancels the **Session** — only the current turn; deleting or restarting
        the session is a different operation with its own endpoint.
        """
        agent = live_agent.get(session_id)
        if agent is None:
            logger.info(f"Stop requested for session {session_id!r} but nothing is serving it")
            return False
        return agent.request_stop()
