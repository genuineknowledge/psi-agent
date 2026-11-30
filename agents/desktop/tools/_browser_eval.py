"""Private helper: run a JS snippet on the current page of the shared browser and return the result.

The window is owned by `_browser_shared` and driven by the Playwright MCP that `_browser_impl` starts, so this
reuses that MCP's `browser_evaluate` instead of attaching a second driver (a CDP client) to the same window.

Does not navigate, wait, click, or decide what the page is. Navigation belongs to the agent; page identity
and fact extraction belong to `saving_read`.

Failures always raise, never return an empty string: callers degrade "could not read" to unknown, and must
not mistake it for "not on the page".
"""

from __future__ import annotations

from typing import Any

import _browser_impl
import _browser_shared
import _mcp
import anyio
from loguru import logger


class BrowserEvalError(RuntimeError):
    """Running the JS failed: the MCP server could not start or dropped, or the page JS threw."""


class BrowserGoneError(BrowserEvalError):
    """The user closed the browser window. Callers must stop and tell the user, not reopen it."""


def _is_closed(exc: BaseException) -> bool:
    """Whether *exc* means the user closed the window.

    `_browser_impl.ensure_server()` rewraps `_browser_shared.BrowserUnavailableError` as
    `BrowserServerError(str(exc))`, so only the message survives; compare it to the module constant.
    """
    return str(exc) == _browser_shared.CLOSED_MESSAGE


def _config() -> dict[str, Any]:
    """Resolve the MCP transport config. Blocking (first install plus cold start can take minutes): call in a thread.

    Same shape as the declaration in `browser.py`; `terminate_on_close=False` keeps the page from being reset
    when the per-call connection closes.
    """
    endpoint = _browser_impl.ensure_server()
    return _mcp._resolve({"transport": "http", "url": endpoint, "prefix": "", "terminate_on_close": False})


async def evaluate(function: str) -> str:
    """Run the JS expression *function* on the current page and return the result text.

    Raises :class:`BrowserEvalError` on failure and :class:`BrowserGoneError` when the user closed the window.
    Callers must degrade both to unknown, not treat them as "not on the page".
    """
    if not (function or "").strip():
        raise BrowserEvalError("evaluate() 需要一段非空 JS")

    try:
        # Same anyio typing quirk as _mcp.py: ty resolves the to_thread worker to BrokenWorkerInterpreter and
        # misses run_sync. Fine at runtime.
        config = await anyio.to_thread.run_sync(_config)  # ty: ignore
    except BaseException as exc:  # includes MCP/anyio teardown groups, see _mcp._is_fatal
        if _mcp._is_fatal(exc):
            raise
        logger.warning(f"Browser MCP server unavailable: {exc!r}")
        if _is_closed(exc):
            raise BrowserGoneError(_browser_shared.CLOSED_MESSAGE) from exc
        raise BrowserEvalError(_mcp._describe(exc)) from exc

    try:
        async with _mcp._connect(config) as session:
            await session.initialize()
            result = await session.call_tool("browser_evaluate", {"function": function})
    except BaseException as exc:
        if _mcp._is_fatal(exc):
            raise
        logger.warning(f"browser_evaluate failed: {exc!r}")
        raise BrowserEvalError(_mcp._describe(exc)) from exc

    text = _mcp._fmt(result)
    if getattr(result, "isError", False):
        # Playwright flags JS errors and missing targets as isError, with the message in text.
        raise BrowserEvalError(text)
    return text
