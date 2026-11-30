from __future__ import annotations

import sys
from typing import Annotated

import anyio
import tyro
from tyro import conf

from psi_agent._run import Run
from psi_agent.ai import Ai
from psi_agent.channel.cli import ChannelCli
from psi_agent.channel.repl import ChannelRepl
from psi_agent.channel.telegram import ChannelTelegram
from psi_agent.gateway import Gateway
from psi_agent.gateway.desktop.entry import DesktopGateway
from psi_agent.logs import Logs
from psi_agent.router import Router
from psi_agent.session import Session

ChannelGroup = Annotated[
    Annotated[ChannelRepl, conf.subcommand(name="repl")]
    | Annotated[ChannelCli, conf.subcommand(name="cli")]
    | Annotated[ChannelTelegram, conf.subcommand(name="telegram")],
    conf.subcommand(name="channel", description="User interface channels"),
]

# The product-surface Gateway entry point. ``Gateway`` is the compat shell for the
# older ``--gateway`` command and is kept because existing deployments use it; new
# code should use ``GatewayDesktop`` below.
#
# **This file still imports the product surface eagerly**, which is deliberate: the
# whole point of the ``Command`` union is "every subcommand in one binary", so it
# necessarily knows each surface it exposes. What the entry-point split removes is
# the **kernel skeleton's** dependency on a product surface -- the test is that
# ``import psi_agent.gateway`` no longer pulls in PIL, not this aggregate CLI.
GatewayDesktop = Annotated[DesktopGateway, conf.subcommand(name="gateway-desktop")]

Command = Run | Ai | Session | ChannelGroup | Gateway | GatewayDesktop | Router | Logs


def _tolerate_console_encoding() -> None:
    """Never crash on a character the console code page cannot show.

    A Chinese Windows console encodes stdout as GBK (cp936). tyro's help output
    uses U+2022 bullets, which GBK has no byte for, so ``psi-agent --help``
    raised ``UnicodeEncodeError`` before printing anything. Keep the console's
    encoding (Chinese text still shows correctly) and only change what happens
    to an unencodable character: it is written as ``\u2022`` instead of
    aborting. Streams that can already encode everything (UTF-8) are left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        # ``surrogateescape`` (Python's default for redirected stdio) fails on
        # U+2022 just like ``strict``; any other handler already tolerates it.
        if reconfigure is None or stream.errors not in ("strict", "surrogateescape", None):
            continue
        reconfigure(errors="backslashreplace")


def main() -> None:
    _tolerate_console_encoding()
    cmd = tyro.cli(Command)
    anyio.run(cmd.run)


if __name__ == "__main__":
    main()
