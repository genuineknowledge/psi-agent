from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from psi_agent._logging import setup_logging

if TYPE_CHECKING:
    from .client import run_repl

__all__ = ["ChannelRepl", "run_repl"]


def __getattr__(name: str) -> Any:
    """Expose ``run_repl`` lazily — the same shape as the other channel packages
    (for the rationale see ``channel.cli``)."""
    if name == "run_repl":
        from .client import run_repl  # noqa: PLC0415 — lazy: see the rationale on the module's __getattr__

        return run_repl
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class ChannelRepl:
    """Interactive REPL channel."""

    session_socket: str
    """Session socket path (Unix/TCP/Named Pipe)."""

    verbose: bool = False
    """Enable DEBUG-level logging."""

    async def run(self) -> None:
        from .client import run_repl  # noqa: PLC0415 — lazy: see the rationale on the module's __getattr__

        setup_logging(verbose=self.verbose)
        await run_repl(session_socket=self.session_socket)
