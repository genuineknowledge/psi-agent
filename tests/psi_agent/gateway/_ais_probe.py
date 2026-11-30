"""Shared fixtures for tests that read ``GET /ais``: a spy AI and the real handler.

Not collected by pytest (leading underscore). ``running_ai_manager`` mirrors the pattern
in ``test_free_model``: the AI process is replaced by a spy that only records the key it
was handed, so no socket is ever bound.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, ClassVar

import anyio
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from psi_agent.gateway.server import _list_ais
from psi_agent.runtime._ai_manager import AIManager


class SpyAi:
    """Records each ``api_key`` it is constructed with; does not serve."""

    seen: ClassVar[list[str]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.socket = kwargs["session_socket"]
        SpyAi.seen.append(kwargs["api_key"])

    async def run(self) -> None:
        await anyio.sleep_forever()


async def _noop_wait(path: str, *args: Any, **kwargs: Any) -> None:
    _ = (path, args, kwargs)


@asynccontextmanager
async def running_ai_manager(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AIManager]:
    SpyAi.seen = []
    monkeypatch.setattr("psi_agent.runtime._ai_manager.Ai", SpyAi)
    monkeypatch.setattr("psi_agent.runtime._ai_manager._wait_socket", _noop_wait)
    async with anyio.create_task_group() as tg:
        try:
            yield AIManager(_prefix=f"fgw-{uuid.uuid4().hex[:8]}", _tg=tg)
        finally:
            # AGENTS.md pitfall 19: cancel before the group exits, or its resident
            # children turn any assertion failure in the body into a hang.
            tg.cancel_scope.cancel()


async def get_ais(aim: AIManager, *, sentinel: str = "haitun-default") -> tuple[list[dict[str, Any]], str]:
    """Run the real ``GET /ais`` handler; return the parsed records and the raw body text."""
    app = web.Application()
    app["aim"] = aim
    app["free_sentinel"] = sentinel
    response = await _list_ais(make_mocked_request("GET", "/ais", app=app))
    assert response.status == 200
    text = response.text or ""
    return json.loads(text), text
