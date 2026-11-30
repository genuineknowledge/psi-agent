"""The desktop product surface's own Gateway CLI entry point.

Two things are specific to this surface:

1. **A non-empty ``serve`` callback.** Once the desktop surface is listening it has
   to wait on the tray / webview window -- closing the window exits the process. A
   headless server would just ``sleep_forever``. Pushing that difference into the
   skeleton would mean the skeleton knows about trays.
2. **A non-empty ``pre_restore`` callback.** ``AuthManager`` must be constructed
   **before** restoring AI backends: the free-tier model's socket needs the login
   token at construction time, and building it later restores a socket carrying a
   sentinel value, so the first conversation is guaranteed to 401.

The ``pystray`` / ``pywebview`` dependencies are already lazily loaded via
``__import__`` (see ``_tray.py`` / ``_webview.py``), so this entry point starts even
when they are not installed, despite importing their wrapper modules -- the error only
surfaces when ``--tray`` / ``--webview`` is actually requested.
"""

from __future__ import annotations

import webbrowser
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Annotated

import anyio
import tyro
from aiohttp import web
from loguru import logger
from tyro import conf

from psi_agent.gateway._core_entry import CoreContext, GatewayCore, run_core_gateway
from psi_agent.gateway._defaults import (
    read_install_language,
    resolve_appdata_root,
    resolve_default_agent,
)
from psi_agent.gateway.desktop._attention import AttentionHub
from psi_agent.gateway.desktop._auth_manager import AuthManager, resolve_endpoint
from psi_agent.gateway.desktop._cloud_tools import bind_cloud_tools
from psi_agent.gateway.desktop._console_focus import reopen_gateway_console
from psi_agent.gateway.desktop._free_model import PLACEHOLDER_API_KEY, make_key_resolver
from psi_agent.gateway.desktop._installer_activate import InstallerActivateListener
from psi_agent.gateway.desktop._routes import register_desktop_routes
from psi_agent.gateway.desktop._spa_assets import is_frozen
from psi_agent.gateway.desktop._spa_shell import DEFAULT_APP_NAME
from psi_agent.gateway.desktop._tray import GatewayTray
from psi_agent.gateway.desktop._ui_prefs import UIPrefs
from psi_agent.gateway.desktop._webview import GatewayWebView


@dataclass
class DesktopGateway:
    """Start the desktop gateway: REST core + spa-v2 + tray/webview + login."""

    # ``conf.arg(name="")`` strips the nesting prefix — this renders as ``--listen``
    # rather than ``--core.listen``, word for word identical to the old command line
    # before the split.
    core: Annotated[GatewayCore, conf.arg(name="")] = field(default_factory=GatewayCore)
    """Shared skeleton arguments (``--listen`` ``--socket-path`` …).

    Nested rather than copying the core fields into this class: those docstrings are
    user-visible ``--help`` text and carry non-obvious notes, so keeping two copies means
    changing one and forgetting the other.
    """

    icon: str | None = None
    """Path to icon image file (png/jpg/ico). Used as favicon, tray icon (--tray), and webview icon (--webview)."""

    app_name: str = DEFAULT_APP_NAME
    """Browser tab / webview / tray label. Injected into the spa-v2 index.html at serve time."""

    browser: bool = False
    """Open a browser tab on startup."""

    webview: bool = False
    """Use a native webview window instead of the system browser."""

    tray: bool = False
    """Show a system tray icon (requires --icon)."""

    # Empty falls back to ``PSI_AUTH_ENDPOINT``, then to the cloud origin
    # (``PSI_OFFICIAL_CLOUD_ORIGIN``, or what an official build injects into
    # ``_official_defaults.json``, empty in this source tree). With none set, auth is
    # off: no ``/auth/*`` routes and no local credentials. Setting
    # ``PSI_AUTH_ENDPOINT=""`` explicitly also turns it off.
    #
    # When enabled, the client only forwards requests and manages local credentials: it
    # holds no provider secrets (shipping a cloud vendor AK/SK or a mail service key
    # inside an installer is equivalent to publishing it), and all authorization
    # decisions happen in the cloud (the user is the administrator of their own
    # machine, so client-side checks can be bypassed). See
    # ``_auth_manager.resolve_endpoint``.
    auth_endpoint: str = ""
    """Cloud auth service address. Empty = PSI_AUTH_ENDPOINT, else the cloud origin.

    The cloud origin is PSI_OFFICIAL_CLOUD_ORIGIN or an official build's default; a source
    install has no default, so auth stays off unless one of these is set.
    """

    async def run(self) -> None:
        if self.browser and self.webview:
            raise ValueError("--browser and --webview are mutually exclusive")
        if self.webview and self.icon is None:
            raise ValueError("--webview requires --icon to be set")
        if self.tray and self.icon is None:
            raise ValueError("--tray requires --icon to be set")

        # All three mutual-exclusion / dependency checks are hoisted **before** creating
        # the socket and restoring state, so no half-started process is left behind.
        # If the missing-``--icon`` checks ran after the listener was up, a failure
        # would leave the port taken and state already written once.

        # This surface's managers are owned by this surface — the skeleton does not
        # guess which managers a product surface has.
        state: dict[str, object] = {}

        async def pre_restore(ctx: CoreContext) -> None:
            """Auth is **bolted on from the side**, but one ordering constraint pins it
            here.

            It does not inject Session constructor arguments, does not write a
            ContextVar, and takes no part in the persisted snapshot (credentials never
            enter ``state/latest.json`` — the api_key there is plaintext, and login
            credentials do not repeat that mistake). If the address is explicitly
            empty, none of it is loaded.
            """
            if not resolve_endpoint(self.auth_endpoint):
                logger.info("Auth disabled (PSI_AUTH_ENDPOINT set to empty)")
                return
            authm = await AuthManager.create(self.auth_endpoint, appdata_root=ctx.appdata_root, tg=ctx.tg)
            state["authm"] = authm
            # Swap the free model's sentinel value for the login token. A getter
            # function is passed rather than the token itself — when a socket is
            # rebuilt it must pick up the value current at that moment, not the stale
            # one from when the wiring was set up.
            ctx.aim._resolve_key = make_key_resolver(authm.bearer_token, authm.endpoint)
            if ctx.agent_default:
                cloud_tools = bind_cloud_tools(
                    agent=ctx.agent_default, endpoint=authm.endpoint, token_of=authm.bearer_token
                )
                stack: AsyncExitStack = state["stack"]  # ty: ignore
                stack.push_async_callback(cloud_tools.aclose)
            # Establish the connection while the user has not yet clicked "send
            # verification code", saving the two TCP+TLS round trips.
            await authm.nudge_warm()

        async def register(app: web.Application, ctx: CoreContext) -> None:
            attention = AttentionHub()
            state["attention"] = attention
            await register_desktop_routes(
                app,
                favicon_path=self.icon,
                app_name=self.app_name,
                attention=attention,
                authm=state.get("authm"),  # ty: ignore
            )

        async def serve(ctx: CoreContext) -> None:
            # ``register`` has always run first (the skeleton's ordering), so this hub
            # is guaranteed to be present. It is the **same** instance — the routing
            # side (``/ui/attention``) and the window side must point at one hub, or
            # the tray will not flash when the frontend signals a new message.
            await self._serve_desktop_shell(ctx, attention=state["attention"])  # ty: ignore

        async with AsyncExitStack() as stack:
            state["stack"] = stack
            prefs = await UIPrefs.from_appdata(
                # Resolving ``--appdata`` belongs to the skeleton, but the language has
                # to be read **before** the skeleton resolves the language — so it is
                # resolved once more here. The two results are necessarily identical:
                # the same ``resolve_appdata_root``, and it is a pure function (it only
                # reads environment variables and platformdirs).
                await resolve_appdata_root(self.core.appdata)
            )
            install_language = await read_install_language(await resolve_default_agent(self.core.default_agent))
            try:
                await run_core_gateway(
                    self.core,
                    register=register,
                    pre_restore=pre_restore,
                    serve=serve,
                    # The language file written by the installer plus the language the
                    # user changed in the UI are both **client-side** concepts, read
                    # here and passed in (see the ``run_core_gateway`` docstring).
                    install_language=install_language,
                    user_language=await prefs.language(),
                    install_language_seen=await prefs.install_language_seen(),
                    # This surface owns the free-model contract, so it supplies the
                    # sentinel the kernel compares against (snapshot migration, key
                    # persist/restore, and the ``/ais`` response classification).
                    free_sentinel=PLACEHOLDER_API_KEY,
                )
            finally:
                if install_language:
                    await prefs.set_install_language_seen(install_language)
                # AuthManager holds an aiohttp session and must be closed explicitly,
                # otherwise exit reports "Unclosed client session".
                authm = state.get("authm")
                if authm is not None:
                    with anyio.CancelScope(shield=True):
                        await authm.aclose()  # ty: ignore

    async def _serve_desktop_shell(self, ctx: CoreContext, *, attention: AttentionHub) -> None:
        """After the listener is already up: open the window / tray, then wait for it to
        close.

        Returning means shutdown — both the tray and the webview carry "closing the
        window exits the program" semantics, so this ``await``s their wait functions
        rather than ``sleep_forever``. Only when neither is requested does it wait
        forever (a development process started from a terminal, exited with Ctrl-C).
        """
        addr = ctx.addr
        logger.info(f"Desktop shell starting (frozen={is_frozen()})")

        wv = None
        if self.webview:
            wv = GatewayWebView(addr, has_tray=self.tray, icon=self.icon, app_name=self.app_name)
            try:
                wv.start()
            except Exception as e:
                logger.warning(f"Failed to start webview window: {e!r}")

        if self.browser:
            await anyio.to_thread.run_sync(webbrowser.open, addr)  # ty: ignore

        tray = None
        installer_activate: InstallerActivateListener | None = None
        # ``self.icon is not None`` is not redundant: ``run()`` already validated that
        # "``--tray`` requires ``--icon``" and exited there, but that is a cross-function
        # guarantee the type checker cannot see. Written as a condition rather than a
        # ``ty: ignore``, which also makes the invariant readable at the point of use.
        if self.tray and self.icon is not None:
            on_open = wv.show if wv is not None and wv.is_running() else None
            # Same rule as ``GET /ui/prefs/language``: the saved in-app choice beats the
            # boot-time language (``ctx.language``: CLI flag, env, installer file), so the
            # tray never starts in a language the page is not showing.
            prefs = await UIPrefs.from_appdata(ctx.appdata_root)
            tray_language = await prefs.effective_language(ctx.language)
            tray = GatewayTray(
                addr,
                self.icon,
                app_name=self.app_name,
                on_open=on_open,
                language=tray_language,
            )
            try:
                tray.start()
            except Exception as e:
                logger.warning(f"Failed to start system tray: {e!r}")

            # Second click on the installed build: the mutex blocks the re-launch and
            # then SetEvents through to here. Deliberate: bring the existing console
            # window back rather than stacking another tab via webbrowser.open.
            # Multiple Gateways started from a terminal do not go through the exe
            # mutex; the listener is only installed with --tray (matching the
            # installer's launch arguments).
            def _reopen_console() -> None:
                reopen_gateway_console(
                    url=addr,
                    app_name=self.app_name,
                    webview=wv if wv is not None and wv.is_running() else None,
                    tray=tray if tray is not None and tray.is_running() else None,
                )

            installer_activate = InstallerActivateListener(_reopen_console)
            installer_activate.start()

        # Wire the attention hub to the real windows. Both binds come after
        # ``is_running()`` — binding a tray/webview that failed to start would only make
        # the "flash once" notification fail silently.
        if wv is not None and wv.is_running():
            attention.bind(webview=wv)
        if tray is not None and tray.is_running():
            attention.bind(tray=tray)
        try:
            if tray is not None and tray.is_running():
                await anyio.to_thread.run_sync(tray.wait_stop, abandon_on_cancel=True)  # ty: ignore
            elif wv is not None and wv.is_running():
                await anyio.to_thread.run_sync(wv.wait_closed, abandon_on_cancel=True)  # ty: ignore
            else:
                await anyio.sleep_forever()
        finally:
            if installer_activate is not None:
                installer_activate.stop()
            if tray is not None:
                tray.stop()
            if wv is not None:
                wv.stop()


def main() -> None:
    """Entry point for ``psi-agent-gateway-desktop``."""
    anyio.run(tyro.cli(DesktopGateway).run)
