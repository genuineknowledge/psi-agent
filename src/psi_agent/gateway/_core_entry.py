"""The skeleton CLI entry point -- the part of startup no product surface owns.

A single entry that collects every product surface's CLI arguments, imports the
product-surface modules at top level, and picks a surface from a ``--gateway``
switch makes the kernel depend on the surfaces in reverse: importing the
aggregate CLI eagerly pulls in every surface's heavy dependencies, so every
install pulls in every surface's dependencies, even ones it never uses. Splitting the pyproject files does
not help while that reverse dependency exists.

So what this module collects is the arguments **the kernel actually needs**, and
what it runs is the sequence that is the same for every surface: instance lock ->
state restore -> manager construction -> scheduler coroutine -> route
registration (the extension point) -> start listening -> shutdown. Everything
surface-specific arrives through a callback, and **this module knows no surface
by name** -- enforced by the repo boundary gate (``kernel-literal``, see
``scripts/check_repo_boundaries.py``).

Each of the three callbacks exists for a concrete reason, not for symmetry:

- ``pre_restore`` -- one **ordering constraint** has to act between "managers
  built" and "AI backends restored": the free-tier model's socket needs the login
  token at construction time, and building it later restores a socket carrying a
  sentinel value, so the first conversation is guaranteed to 401. A single
  "register after the listener is up" hook cannot express that.
- ``register`` -- attach product routes. It runs **after** state restore because
  a surface's persisted route table has to be validated against
  ``SessionManager`` on the way back in (does that session still exist, is it
  keyed the same, has its workspace moved).
- ``serve`` -- how to block once the listener is up. This genuinely differs per
  surface: a GUI surface waits for the tray/webview window to close (closing it
  exits the process), while a headless one just ``sleep_forever``s. Hard-coding
  it here would mean the skeleton knows about trays.

``extra_persist`` is a getter rather than a callback: a surface uses it to add
its own namespaced fields to ``state.save()``. It is a getter instead of "the
surface persists its own file" because the write has to be a single atomic one --
two separate writes open a window where the manager snapshot is new and the route
table is still old.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
from aiohttp import web
from anyio.abc import TaskGroup
from loguru import logger

from psi_agent._appdata import appdata_state_dir
from psi_agent._gateway_instance_lock import AppDataInstanceLock, GatewayInstanceError
from psi_agent._logging import setup_logging
from psi_agent._sockets import create_site
from psi_agent.gateway._defaults import (
    resolve_appdata_root,
    resolve_default_agent,
    resolve_default_language,
    resolve_default_workspace,
)
from psi_agent.gateway._secret_migration import migrate_snapshot_secrets
from psi_agent.gateway._secret_store import SENTINEL_REF, SecretStore, ai_key_ref, is_sentinel
from psi_agent.gateway._state import GatewayState
from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AiInfo, AIManager
from psi_agent.runtime._router_manager import RouterManager, RouterUpstreamInfo
from psi_agent.runtime._scheduler_manager import SchedulerManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._summary_manager import SummaryManager
from psi_agent.runtime._title_manager import TitleManager


def random_port() -> int:
    """Borrow a free high port. Used when ``--listen`` is left empty.

    Bind 0, let the kernel pick the port, read it back, close the socket -- the
    classic TOCTOU: there is a window between returning and actually listening.
    This repo accepts that window (single machine, local, the window is
    microseconds) in exchange for not maintaining a port pool of its own.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


@dataclass
class GatewayCore:
    """The CLI arguments every product surface needs.

    Each field's docstring is **user-visible ``--help`` text** -- tyro renders
    them directly. A product entry nests this class into its own dataclass, so
    these descriptions exist in exactly one place: duplicating them means
    editing one copy and forgetting the other, and these docstrings carry
    non-obvious findings (the pipe-name collision under ``--socket-path``).
    """

    listen: str = ""
    """Listen address. Empty = random high port on 127.0.0.1."""

    # **Two concurrent Gateways must be given different values** (or a different
    # ``--default-workspace``, see below). The collision is not about the shared
    # prefix, it is **the same full pipe name**: the scheduler Session id for a
    # given workspace is derived deterministically from the sha256 of the
    # workspace path (``runtime/_scheduler_manager.py``), so two processes are
    # bound to compute the same name; the de-duplication in
    # ``_session_manager`` is per-process only and cannot catch a cross-process
    # name clash. On Windows this shows up as ``PermissionError(13, ...)`` /
    # ``[WinError 5] Access is denied``.
    socket_path: str = "psi"
    """Prefix for AI/Session socket paths (Unix sockets on POSIX, Named Pipes on Windows).

    Give two concurrent Gateways different values, or their scheduler Sessions
    collide on one pipe name.
    """

    # A non-empty value is resolved in two shapes (see
    # ``_defaults.resolve_default_agent``): first try the value itself as a
    # directory, then ``agents/<value>``; if neither exists, **exit with an
    # error**. Skipping the existence check on the first branch would let a
    # mistyped short name silently point at ``{cwd}/<value>`` -- startup never
    # touches that path, so the logs would be clean and the port would come up
    # fine, and the mistake would only surface when a Session is created, as "this Session has
    # no tools/skills".
    #
    # Empty is a meaningful third state, not an error: soft default -> cwd that
    # looks like an installed layout (``tools/`` + ``skills/``) -> single-root
    # Session compatibility (``agent=""`` means the same as the workspace).
    default_agent: str = ""
    """Default agent package for new Sessions / GET /defaults.

    A short name selects ``agents/<name>``; a path is used as given. Unknown
    values exit with the available names. Empty = soft default.
    """

    # Empty -> soft default under the OS Desktop, and it **only announces the
    # path, it does not create the directory**: the directory is created on the
    # first Session / first conversation. Merely starting the service should not
    # leave an empty folder on the user's desktop.
    #
    # This is not AppData: todos / history / Gateway state all live under
    # ``--appdata``.
    default_workspace: str = ""
    """Default user workspace for new Sessions / GET /defaults.

    Empty = soft default under the OS Desktop. Not the AppData root (see --appdata).
    """

    language: str = ""
    """UI language: ``zh-CN`` (default), ``zh-TW`` or ``en-US``.

    Empty → ``HAITUN_LANG`` env → installer-written language file under the agent
    package → ``zh-CN``.  Clients that persist a user choice in AppData let that
    choice win over this flag on later boots.
    """

    appdata: str = ""
    """AppData memory-area root (``GET /defaults.appdata``, env ``PSI_APPDATA``).

    Empty → ``PSI_APPDATA`` → ``platformdirs.user_data_dir``.
    todos write under ``{appdata}/todos/``, history under ``{appdata}/histories/``,
    Gateway ``state/`` under ``{appdata}/state/`` (all with legacy dual-read).
    """

    # Every workspace gets a dedicated scheduler Session (hidden from the
    # frontend and from state), which activates every scheduled task under that
    # workspace via ``active_schedules=("*",)``. Scheduled tasks are loaded from
    # the workspace, but **the right to fire is per (session x schedule)**: each
    # task must be activated by exactly one Session, otherwise with multiple
    # users a single reminder gets multiplied by the number of online sessions.
    scheduler_ai_id: str = ""
    """AI instance id for the per-workspace scheduler Session.

    Empty = no scheduler Session (warns). Product entries may fall back to their
    own default AI id before passing it in.
    """

    verbose: bool = False
    """Enable DEBUG-level logging."""


@dataclass
class CoreContext:
    """The set of handles ``run_core_gateway`` hands to each callback.

    This is one object rather than a dozen keyword arguments spread across
    every callback: callback signatures change as the kernel evolves, and
    spreading the arguments means every new handle forces an edit to three
    function signatures in every product entry. A product surface picks only
    the fields it needs.

    ``language`` / ``agent_default`` / ``workspace_default`` / ``appdata_root``
    are the values **after resolution** -- a callback does not get the raw CLI
    input, so each surface does not have to resolve them again (which would
    inevitably drift).
    """

    tg: TaskGroup
    """The long-lived task group. Background tasks that must outlive a single
    request go here (delivery retries, watch_loop)."""

    aim: AIManager
    sm: SessionManager
    tm: TitleManager
    rm: RouterManager
    schedm: SchedulerManager
    sum_m: SummaryManager

    addr: str
    """The final listen address (when ``--listen`` is empty this is the random
    port already chosen, not an empty string)."""

    agent_default: str
    workspace_default: str
    appdata_root: str
    language: str

    snapshot: dict[str, Any] = field(default_factory=dict)
    """The raw ``state/latest.json`` snapshot. A product surface reads its own
    namespace out of it (``routes``, for example)."""

    free_sentinel: str = ""
    """The surface's free-model placeholder, as passed to ``run_core_gateway``.

    Carried here so the restore path classifies a sentinel entry the same way the
    persist and migration paths do -- three comparisons against one value rather
    than three places that could disagree. Empty = no free model on this surface."""

    secrets: SecretStore | None = None
    """Where secret *values* live, so the snapshot above holds only references.
    A product surface uses it to report the protection status and to store
    its own secrets under the same backend -- which is the point of putting it
    here rather than letting each surface pick a backend of its own and end up
    describing protection differently.

    Optional only so a test can build a context without one; the kernel always
    supplies it."""


# ``register`` is called after state restore, so it can read ``ctx.snapshot``
# and use ``ctx.sm`` to validate what it reloads. The return value is ignored --
# a product surface captures whatever handles it wants in a closure.
RegisterHook = Callable[[web.Application, CoreContext], Awaitable[None]]
PreRestoreHook = Callable[[CoreContext], Awaitable[None]]
ServeHook = Callable[[CoreContext], Awaitable[None]]
ExtraPersist = Callable[[], dict[str, Any]]
PersistHook = Callable[[], Awaitable[None]]
"""The type of ``app["_persist"]``: one atomic write of the whole state. A
product surface hooks its own managers onto it."""


async def run_core_gateway(
    core: GatewayCore,
    *,
    register: RegisterHook,
    pre_restore: PreRestoreHook | None = None,
    serve: ServeHook | None = None,
    extra_persist: ExtraPersist | None = None,
    install_language: str = "",
    user_language: str = "",
    install_language_seen: str = "",
    guarded_id_prefix: str = "",
    guarded_workspace_root: str = "",
    free_sentinel: str = "",
) -> None:
    """Run the whole startup sequence, with surface-specific parts injected via
    callbacks.

    ``install_language`` / ``user_language`` / ``install_language_seen`` are
    passed in **already read** by the product surface rather than read by this
    module: the language file written by the installer and "the language the
    user changed in the UI" are both client-side concepts (none of the three
    exist in a server deployment, and reading them requires a client-side
    preference store), so having the skeleton read them would mean the skeleton
    knows the installed layout. When all three are empty, only the
    ``--language`` -> ``HAITUN_LANG`` -> built-in default chain remains, which
    is exactly right for a server. Writing back via
    ``set_install_language_seen`` also belongs to the product surface -- that is
    a disk write, and the skeleton does not manage someone else's state.

    The two ``guarded_*`` values are injected by the caller for the same reason
    -- ``SessionManager`` only knows the mechanism "some prefix + some root",
    not any product-specific word (see ``runtime/AGENTS.md``, "both fields are
    injected by the caller"). Empty by default -> the whole check is disabled.

    ``free_sentinel`` follows that same rule. The kernel has to *recognise* the
    free-model placeholder in three places -- snapshot migration, persisting a
    key, restoring one -- because such an entry carries a contract value rather
    than a credential and must not be pushed into a secret backend. But the
    spelling belongs to the surface that owns the contract
    (``desktop/_free_model.PLACEHOLDER_API_KEY``), so it arrives as a value.
    Empty -> this surface has no free model and every key is a real one.
    """
    setup_logging(verbose=core.verbose)

    addr = core.listen or f"http://127.0.0.1:{random_port()}"
    logger.info(f"Starting Gateway service on {addr} (socket_path={core.socket_path})")

    agent_default = await resolve_default_agent(core.default_agent)
    workspace_default = await resolve_default_workspace(core.default_workspace)
    appdata_root = await resolve_appdata_root(core.appdata)

    # Only one Gateway process per AppData root may hold the lock (deliberately):
    # it prevents two instances from both writing state/latest.json and
    # overwriting sessions with []. Whether the port is random is irrelevant;
    # the identity is the AppData root. To run in parallel: change --appdata and
    # change --socket-path. See gateway/AGENTS.md, "Running two Gateways side by side".
    instance_lock = AppDataInstanceLock(appdata_root)
    try:
        instance_lock.acquire()
    except GatewayInstanceError as e:
        raise ValueError(str(e)) from e
    logger.info(f"AppData instance lock acquired: {instance_lock.path}")

    try:
        await _run_with_appdata(
            core,
            addr=addr,
            agent_default=agent_default,
            workspace_default=workspace_default,
            appdata_root=appdata_root,
            register=register,
            pre_restore=pre_restore,
            serve=serve,
            extra_persist=extra_persist,
            install_language=install_language,
            user_language=user_language,
            install_language_seen=install_language_seen,
            guarded_id_prefix=guarded_id_prefix,
            guarded_workspace_root=guarded_workspace_root,
            free_sentinel=free_sentinel,
        )
    finally:
        instance_lock.release()
        logger.info("AppData instance lock released")
    logger.info("Gateway shutdown complete")


async def _run_with_appdata(
    core: GatewayCore,
    *,
    addr: str,
    agent_default: str,
    workspace_default: str,
    appdata_root: str,
    register: RegisterHook,
    pre_restore: PreRestoreHook | None,
    serve: ServeHook | None,
    extra_persist: ExtraPersist | None,
    install_language: str,
    user_language: str,
    install_language_seen: str,
    guarded_id_prefix: str,
    guarded_workspace_root: str,
    free_sentinel: str,
) -> None:
    language = await resolve_default_language(
        core.language,
        install_language=install_language,
        user_language=user_language,
        install_language_seen=install_language_seen,
    )
    # So in-process Session tools (todo, …) see the same root as GET /defaults.
    os.environ["PSI_APPDATA"] = appdata_root
    # Workspace system-prompt builders and channels read this for default language.
    os.environ["HAITUN_LANG"] = language
    logger.info(f"Default agent: {agent_default or '(same as workspace)'}")
    logger.info(f"Default workspace: {workspace_default}")
    logger.info(f"AppData root: {appdata_root}")
    logger.info(f"UI language: {language}")

    state = await GatewayState.from_appdata(appdata_root)
    # Move any plaintext provider key out of the snapshots **before** they are read, so
    # restore below sees references only. Idempotent: already-migrated snapshots
    # cost one read each. Runs ahead of ``load()`` because a half-migrated snapshot
    # must not be what the managers come up on.
    secrets = await SecretStore.from_appdata(appdata_root)
    await migrate_snapshot_secrets(
        state_dir=appdata_state_dir(appdata_root),
        store=secrets,
        sentinel=free_sentinel,
    )
    snapshot = await state.load()

    async with anyio.create_task_group() as tg:
        aim = AIManager(_prefix=core.socket_path, _tg=tg)
        rm = RouterManager(_aim=aim, _prefix=core.socket_path, _tg=tg)
        sm = SessionManager(
            _aim=aim,
            _rm=rm,
            _prefix=core.socket_path,
            _tg=tg,
            _default_agent=agent_default,
            _default_workspace=workspace_default,
            _appdata=appdata_root,
            # The two parameters of the check "a Session carrying some prefix
            # must explicitly carry a workspace under some root"; both are
            # injected by the caller -- ``SessionManager`` only knows the
            # mechanism, not any product name. With no root configured the check
            # simply does not exist, see ``_check_workspace_guard``.
            _guarded_id_prefix=guarded_id_prefix,
            _guarded_workspace_root=guarded_workspace_root,
        )
        tm = TitleManager()
        sum_m = SummaryManager()
        schedm = SchedulerManager(
            _sm=sm,
            _ai_id=core.scheduler_ai_id,
            # Seed tasks: PSI_SEED_SCHEDULES_WORKSPACE
            # names the destination workspace; the seeds come from the
            # ``schedules/`` directory shipped inside the agent package.
            # Empty = seeding disabled.
            seed_workspace=os.environ.get("PSI_SEED_SCHEDULES_WORKSPACE", ""),
            seed_agent=agent_default,
        )

        ctx = CoreContext(
            tg=tg,
            aim=aim,
            sm=sm,
            tm=tm,
            rm=rm,
            schedm=schedm,
            sum_m=sum_m,
            addr=addr,
            agent_default=agent_default,
            workspace_default=workspace_default,
            appdata_root=appdata_root,
            language=language,
            snapshot=snapshot,
            secrets=secrets,
            free_sentinel=free_sentinel,
        )

        # **Must run before AI restore**: the free-tier model's socket needs the
        # token at construction time; built any later, the restored socket comes
        # up carrying a sentinel value and the first conversation is guaranteed
        # to 401. This ordering constraint is the only reason this callback
        # exists -- without it, ``register`` alone would be enough.
        if pre_restore is not None:
            await pre_restore(ctx)

        await _restore_managers(ctx, agent_default=agent_default)

        # watch_loop is what picks up the very first scheduled task: ensure only
        # spawns when schedules already exist, and schedule_manage writing the
        # first TASK.md does not trigger ensure. Without this long-lived
        # coroutine, a task the user just created would only take effect the
        # next time an ensure happened to run (so it would not fire on time).
        tg.start_soon(schedm.watch_loop)

        app = await create_core_app(
            aim,
            sm,
            tm,
            rm=rm,
            default_agent=agent_default,
            default_workspace=workspace_default,
            language=language,
            appdata=appdata_root,
            scheduler_ai_id=core.scheduler_ai_id,
            schedm=schedm,
            sum_m=sum_m,
            free_sentinel=free_sentinel,
            secrets=secrets,
        )
        # ``app["_persist"]`` must already be readable **before** ``register``:
        # inside register a product surface hooks its own managers onto the same
        # write (its route table, for example), while the real ``_do_persist``
        # can only be defined once ``extra_persist`` can reach the handles that
        # register created -- each is a prerequisite for the other.
        #
        # So a forwarder is installed here as a placeholder, and
        # ``_persist_impl`` is filled in below once ``_do_persist`` is defined.
        # Assigning ``app["_persist"] = _do_persist`` only after register makes
        # a reader of ``_persist`` hit ``KeyError: '_persist'`` right at startup. The route-wiring tests
        # cannot catch this: they only call the wiring step, they do not run the
        # skeleton's ordering.
        persist_impl: list[PersistHook] = []

        async def _persist_forwarder() -> None:
            await persist_impl[0]()

        app["_persist"] = _persist_forwarder

        # Attach product routes. After state restore, because the persisted
        # route table has to be validated against ``ctx.sm`` as it is reloaded.
        await register(app, ctx)

        # Restored sessions need a scheduler Session for their workspace too
        # (on demand: skipped when there are no schedules).
        for info in await sm.list_all():
            await schedm.ensure(info.workspace, ai_id=info.backend_id, agent=info.agent)

        async def _do_persist() -> None:
            await state.save(
                ais=[
                    {
                        "id": info.id,
                        "provider": info.provider,
                        "model": info.model,
                        # The key goes to the SecretStore and the snapshot keeps
                        # only the reference. ``_persist_ai_key`` returns
                        # the ref to write -- empty when nothing is configured,
                        # so "no key" and "key held elsewhere" stay
                        # distinguishable, and that distinction is exactly the
                        # configuration status the API reports.
                        "api_key_ref": await _persist_ai_key(secrets, info, free_sentinel),
                        "base_url": info.base_url,
                        "max_context_tokens": info.max_context_tokens,
                    }
                    for info in await aim.list_all()
                ],
                sessions=[
                    {
                        "id": info.id,
                        "backend_type": info.backend_type,
                        "backend_id": info.backend_id,
                        "workspace": info.workspace,
                        "agent": info.agent,
                    }
                    for info in await sm.list_all()
                ],
                titles=[{"id": sid, "title": title} for sid, title in tm.get_all().items()],
                summaries=[{"id": sid, "summary": text} for sid, text in sum_m.get_all().items()],
                routers=[
                    {
                        "id": info.id,
                        "name": info.name,
                        "mode": info.mode,
                        "router_ai_id": info.router_ai_id,
                        "upstreams": [
                            {
                                "backend_type": item.backend_type,
                                "backend_id": item.backend_id,
                                "description": item.description,
                            }
                            for item in info.upstreams
                        ],
                        "router_timeout": info.router_timeout,
                        "target_timeout": info.target_timeout,
                        "max_context_chars": info.max_context_chars,
                    }
                    for info in await rm.list_all()
                ],
                # Channel-side route table: the namespace comes from the product
                # module, the skeleton only forwards it and writes it out. When
                # the product surface provides no getter, an empty table is
                # stored -- which matches "this process has no such route".
                routes=extra_persist() if extra_persist is not None else {},
            )

        aim._persist = _do_persist
        rm._persist = _do_persist
        sm._persist = _do_persist
        tm._persist = _do_persist
        sum_m._persist = _do_persist
        # A product surface's own managers (its route table, for example) hooked
        # onto the forwarder above inside ``register``; this line supplies the
        # implementation. Both sides then go through the same atomic write, so
        # the window where "memory is updated but the disk still holds the old
        # value" exists on neither side. The skeleton does not try to guess
        # which managers a product surface has.
        persist_impl.append(_do_persist)

        await _do_persist()

        runner = web.AppRunner(app)
        try:
            try:
                await runner.setup()
                site = create_site(runner, addr)
                await site.start()
            except Exception as e:
                logger.error(f"Failed to start Gateway on {addr}: {e!r}")
                raise

            logger.info(f"Gateway listening on {addr} (pid={os.getpid()})")

            if serve is not None:
                await serve(ctx)
            else:
                await anyio.sleep_forever()
        finally:
            logger.info("Shutting down Gateway")
            with anyio.CancelScope(shield=True):
                await runner.cleanup()
            tg.cancel_scope.cancel()


async def _persist_ai_key(secrets: SecretStore | None, info: AiInfo, sentinel: str = "") -> str:
    """Store *info*'s provider key and return the reference to put in the snapshot.

    Three cases, and the empty string means different things in only one of them:

    * **no key configured** -> ``""``. Nothing to store; the snapshot records the
      absence, which is what lets the API answer "not configured".
    * **the free-model sentinel** -> ``SENTINEL_REF``. A contract value shared with the
      SPA, not a credential, so it never enters a secret backend (see
      ``_secret_migration``).
    * **a real key** -> ``ai/{id}/api_key``, after the value has actually landed. If the
      store write fails the ref is **not** returned: writing a ref whose value is not
      there would produce a snapshot that restores an AI with an empty key, i.e. silently
      lose a working configuration. Returning ``""`` keeps the failure visible instead.
    """
    key = info.api_key.strip()
    if not key:
        return ""
    if is_sentinel(key, sentinel):
        return SENTINEL_REF
    if secrets is None or not info.id:
        return ""
    ref = ai_key_ref(info.id)
    if not await secrets.set_secret(ref, info.api_key):
        logger.warning(f"Could not store the provider key for AI {info.id!r}; the snapshot will record no key")
        return ""
    return ref


async def _restore_ai_key(secrets: SecretStore | None, cfg: dict[str, Any], sentinel: str = "") -> str:
    """Recover an AI's provider key from its snapshot entry.

    ``api_key_ref`` is the current shape. A bare ``api_key`` is still read as a fallback:
    migration runs before this, but it deliberately leaves an entry alone when its value
    could not be stored, and such an entry must still restore a working model rather than
    come up keyless.
    """
    ref = str(cfg.get("api_key_ref", ""))
    if ref == SENTINEL_REF:
        # The surface owns the spelling; with no sentinel configured there is nothing to
        # restore this entry to, and an empty key is the honest answer (the free model is
        # not available on this surface).
        return sentinel
    if ref and secrets is not None:
        value = await secrets.get_secret(ref)
        if value:
            return value
        logger.warning(f"AI {cfg.get('id', '?')!r} references {ref!r} but no value was found")
    return str(cfg.get("api_key", ""))


async def _restore_managers(ctx: CoreContext, *, agent_default: str) -> None:
    """Bring the AIs / Routers / Sessions / titles / summaries in
    ``state/latest.json`` back up.

    Every item gets **its own try**: one AI that fails to restore should not
    stop the whole Gateway from starting -- that would escalate "one model
    config is stale" into "the service will not start", and the user can fix
    the former themselves in the UI.
    """
    aim, rm, sm, tm, sum_m = ctx.aim, ctx.rm, ctx.sm, ctx.tm, ctx.sum_m
    snapshot = ctx.snapshot

    for cfg in snapshot.get("ais", []):
        try:
            await aim.create(
                provider=cfg.get("provider", ""),
                model=cfg.get("model", ""),
                api_key=await _restore_ai_key(ctx.secrets, cfg, ctx.free_sentinel),
                base_url=cfg.get("base_url", ""),
                id=cfg.get("id", ""),
                max_context_tokens=int(cfg.get("max_context_tokens", -1)),
            )
            logger.info(f"Restored AI {cfg.get('id', '?')!r}")
        except Exception as e:
            logger.warning(f"Failed to restore AI {cfg.get('id', '?')!r}: {e!r}")

    for cfg in snapshot.get("routers", []):
        try:
            await rm.create(
                name=cfg.get("name", ""),
                mode=cfg.get("mode", ""),
                router_ai_id=cfg.get("router_ai_id"),
                upstreams=[
                    RouterUpstreamInfo(
                        backend_type=item.get("backend_type", ""),
                        backend_id=item.get("backend_id", ""),
                        description=item.get("description", ""),
                    )
                    for item in cfg.get("upstreams", [])
                ],
                router_timeout=cfg.get("router_timeout"),
                target_timeout=cfg.get("target_timeout"),
                max_context_chars=cfg.get("max_context_chars", 12_000),
                id=cfg.get("id", ""),
            )
            logger.info(f"Restored Router {cfg.get('id', '?')!r}")
        except Exception as e:
            logger.warning(f"Failed to restore Router {cfg.get('id', '?')!r}: {e!r}")

    for cfg in snapshot.get("sessions", []):
        try:
            recorded_agent = cfg.get("agent", "")
            if isinstance(recorded_agent, str) and recorded_agent.strip():
                agent = recorded_agent.strip()
                if not await anyio.Path(agent).exists():
                    logger.warning(
                        f"Session {cfg.get('id', '?')!r} recorded pack {agent!r} is missing; "
                        "not substituting the default pack"
                    )
            else:
                agent = agent_default
            await sm.create(
                backend_type=cfg.get("backend_type", "ai"),
                backend_id=cfg.get("backend_id", cfg.get("ai_id", "")),
                workspace=cfg.get("workspace", ""),
                agent=agent,
                id=cfg.get("id", ""),
                # Restore means "bring back something that already exists", not
                # create -- so the check always lets it through. Sessions whose
                # workspace is the shared root would not start if the check
                # blocked them, and deriving a new directory on their next
                # message would **silently migrate** them: history is keyed by
                # session_id in appdata and would not be lost, but their past
                # output would stay in that shared root, and the agent would
                # no longer see its own old files. Whether to migrate is a
                # separate decision.
                skip_workspace_guard=True,
            )
            logger.info(f"Restored Session {cfg.get('id', '?')!r}")
        except Exception as e:
            logger.warning(f"Failed to restore Session {cfg.get('id', '?')!r}: {e!r}")

    for t in snapshot.get("titles", []):
        try:
            await tm.set(t["id"], t["title"])
        except Exception as e:
            logger.warning(f"Skipped a title row that could not be restored: {e!r}")

    for row in snapshot.get("summaries", []):
        try:
            await sum_m.set(row["id"], row["summary"])
        except Exception as e:
            logger.warning(f"Skipped a summary row that could not be restored: {e!r}")
