from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from psi_agent._logging import setup_logging

if TYPE_CHECKING:
    from .client import run_cli

__all__ = ["ChannelCli", "run_cli"]


def __getattr__(name: str) -> Any:
    """Expose ``run_cli`` lazily -- keeping the same shape as the other channel packages.

    This channel carries no heavy dependencies of its own; the laziness is for
    shape consistency: every channel package's ``__init__`` loads ``client``
    only when the attribute is accessed, so the next person who adds a heavy
    dependency to ``client.py`` does not push the cost of
    ``import psi_agent.cli`` back up.
    """
    if name == "run_cli":
        from .client import run_cli  # noqa: PLC0415 — lazy: see the reasoning in the module's __getattr__

        return run_cli
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class ChannelCli:
    """One-shot CLI channel."""

    session_socket: str
    """Session socket path (Unix/TCP/Named Pipe)."""

    message: str
    """Message to send to the session. Use ``-`` to read the message from stdin."""

    verbose: bool = False
    """Enable DEBUG-level logging."""

    async def run(self) -> None:
        from .client import run_cli  # noqa: PLC0415 — lazy: see the reasoning in the module's __getattr__

        setup_logging(verbose=self.verbose)
        await run_cli(session_socket=self.session_socket, message=self.message)
