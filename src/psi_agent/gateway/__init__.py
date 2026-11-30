"""Gateway -- the skeleton package, plus a compat shell for the older CLI.

**This file must not import product-surface modules at module top level.**
Importing any ``psi_agent.gateway.*`` submodule runs this file first, so a
top-level product import here would make ``import psi_agent.gateway`` alone
eagerly pull in PIL (via ``desktop._tray``) and any other surface's dependencies. Every agent
tree would then resolve to an identical dependency set, and installs would carry
surfaces they never use.

The product-surface entry point lives on its own:

- ``psi_agent.gateway.desktop.entry:DesktopGateway`` -> ``psi-agent gateway-desktop``

**The only remaining job of this file is to be a compat shell**, because existing
deployments launch ``psi-agent gateway --gateway desktop``; silently breaking that
command costs more than keeping a forwarder. Product-surface imports inside the
shell stay **in function bodies**: not one at top level, or the imports would have
merely moved and the problem above would still hold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

import tyro
from loguru import logger
from tyro import conf

from psi_agent.gateway._core_entry import GatewayCore, random_port

__all__ = ["Gateway", "GatewayCore", "random_port", "resolve_gateways"]


def resolve_gateways(selected: list[str]) -> tuple[str, ...]:
    """Normalize the compat shell's ``--gateway`` value: dedupe in order, reject
    an empty list and reject multiple values.

    tyro accepts both of these without complaint, so they have to be caught here:

    - ``--gateway`` with no value following it -> ``[]``. That would start a server
      with no surface mounted at all. Reject it explicitly rather than starting an
      empty shell: the user cannot tell the difference and would just get a 404 on
      first access and assume the service is down.
    - ``--gateway desktop desktop`` -> a repeated value. Dedupe rather than error,
      since the intent is unambiguous.

    **Multiple values (dual-mount) now raise**, the one behavior change from the
    entry-point split. Single-mount is the only shape in use, so dropping
    dual-mount costs no feature. It raises instead of silently mounting only
    the first surface: silent single-mount shows up as "the other surface 404s",
    which sends debugging in entirely the wrong direction -- exactly what making
    this argument required was meant to avoid.
    """
    if not selected:
        raise ValueError("--gateway needs exactly one of {desktop}; got an empty list")
    unique = tuple(dict.fromkeys(selected))
    if len(unique) > 1:
        raise ValueError(
            f"--gateway now takes exactly one value; got {list(unique)}. "
            "Dual-mount was removed when the product entry points split. "
            "To serve both surfaces, start two processes with different "
            "--appdata and --socket-path, or use `psi-agent gateway-desktop`."
        )
    return unique


@dataclass
class Gateway:
    """[Deprecated] Start the gateway. Use `gateway-desktop` instead.

    Kept only so existing launch commands keep working. New code should
    invoke `gateway-desktop` directly.
    """

    gateway: list[str] = tyro.MISSING
    """Which gateway surface to mount: only {desktop} (required)."""

    # ``conf.arg(name="")`` strips the nested prefix. Without it tyro renders these
    # as ``--core.socket-path``, while the existing launch command passes
    # ``--socket-path``. **That prefix is the entire value of this compat shell**:
    # change the names and the shell no longer shims anything.
    core: Annotated[GatewayCore, conf.arg(name="")] = field(default_factory=GatewayCore)
    """Shared skeleton arguments (``--listen`` ``--socket-path`` …); the names are
    unchanged word for word from before the split."""

    # Every surface's product fields are collected in this shell, otherwise the old
    # command line's arguments would suddenly stop being recognised. Each is
    # forwarded to its own owner.
    icon: str | None = None
    """[desktop] Icon image file (favicon / tray / webview)."""

    app_name: str = ""
    """[desktop] Browser tab / webview / tray label. Empty = product default."""

    browser: bool = False
    """[desktop] Open a browser tab on startup."""

    webview: bool = False
    """[desktop] Use a native webview window instead of the system browser."""

    tray: bool = False
    """[desktop] Show a system tray icon (requires --icon)."""

    auth_endpoint: str = ""
    """[desktop] Cloud auth service address.

    Empty = PSI_AUTH_ENDPOINT, else PSI_OFFICIAL_CLOUD_ORIGIN or the official build's
    default (none in a source install).
    """

    async def run(self) -> None:
        # Validate before creating sockets or restoring state, so a bad invocation
        # never leaves a half-started process behind.
        (name,) = resolve_gateways(self.gateway)
        logger.warning(
            f"`psi-agent gateway --gateway {name}` is deprecated; "
            f"use `psi-agent gateway-{name}` (same flags, minus --gateway)."
        )
        await self._run_desktop()

    async def _run_desktop(self) -> None:
        # **Deliberately imported inside the function body**: a top-level import
        # would make this module eagerly pull in PIL again (via ``desktop._tray``),
        # undoing the whole split -- importing any ``psi_agent.gateway.*`` submodule
        # runs this file first. PLC0415 has to be suppressed here; what it asks for
        # is precisely the opposite of why this file exists.
        from psi_agent.gateway.desktop._spa_shell import DEFAULT_APP_NAME  # noqa: PLC0415
        from psi_agent.gateway.desktop.entry import DesktopGateway  # noqa: PLC0415

        await DesktopGateway(
            core=self.core,
            icon=self.icon,
            app_name=self.app_name or DEFAULT_APP_NAME,
            browser=self.browser,
            webview=self.webview,
            tray=self.tray,
            auth_endpoint=self.auth_endpoint,
        ).run()
