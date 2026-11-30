"""Telegram bot channel."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

from psi_agent._extras import require
from psi_agent._logging import setup_logging

if TYPE_CHECKING:
    from .client import run_telegram

__all__ = ["ChannelTelegram", "run_telegram"]


def _load_run_telegram() -> Any:
    require("telegram", "telegram")
    from .client import run_telegram  # noqa: PLC0415 — lazy: python-telegram-bot is the optional `telegram` extra

    return run_telegram


def __getattr__(name: str) -> Any:
    if name == "run_telegram":
        return _load_run_telegram()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class ChannelTelegram:
    """Telegram bot channel."""

    session_socket: str
    """Session socket path (Unix/TCP/Named Pipe)."""

    bot_token: str = ""
    """Telegram bot token (CLI arg > PSI_TELEGRAM_BOT_TOKEN env)."""

    interval: float = 1.0
    """SSE buffer merge window. 0 = no throttling."""

    idle_drain: float = 5.0
    """Seconds of upstream silence after which the buffered tail is emitted (0 = off).

    The ``interval`` window is lazy — checked only when the next delta arrives — so a
    model that goes quiet near the end of a reply leaves the last chars invisible in
    the buffer and the reply looks cut off mid-sentence.
    """

    allowed_user_ids: list[int] | None = None
    """Whitelist of Telegram user IDs. None = allow all."""

    proxy: str = ""
    """HTTP/SOCKS5 proxy URL for Telegram API (e.g. socks5://127.0.0.1:1080)."""

    verbose: bool = False
    """Enable DEBUG-level logging."""

    async def run(self) -> None:
        setup_logging(verbose=self.verbose)
        token = self.bot_token or os.environ.get("PSI_TELEGRAM_BOT_TOKEN", "")
        if not token:
            raise ValueError("No Telegram bot token provided. Set --bot-token or PSI_TELEGRAM_BOT_TOKEN.")

        run_telegram = _load_run_telegram()
        logger.info(f"Starting Telegram bot, connecting to {self.session_socket}")

        await run_telegram(
            session_socket=self.session_socket,
            bot_token=token,
            interval=self.interval,
            idle_drain=self.idle_drain,
            allowed_user_ids=self.allowed_user_ids,
            proxy=self.proxy or os.environ.get("PSI_TELEGRAM_PROXY", ""),
        )
