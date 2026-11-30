"""``POST /ais {"clone_from": ...}`` reuses a stored key without it crossing the wire.

The key must then only ever go to the host it was given for. If the request could also set a
different ``base_url``, any local caller (a tool running ``curl`` against the loopback port
included) could send the user's provider key to a host it chose without ever knowing the key.
"""

from __future__ import annotations

import socket
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._title_manager import TitleManager

_SOURCE = {
    "id": "src",
    "provider": "openai",
    "model": "m1",
    "api_key": "sk-test-only-not-a-real-key",
    "base_url": "https://provider.example.invalid/v1",
}


async def _serve(app: web.Application) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()
    return f"http://127.0.0.1:{sock.getsockname()[1]}", runner


async def _with_app(tg: Any) -> tuple[str, web.AppRunner, AIManager]:
    aim = AIManager(_prefix="clone-from-test", _tg=tg)
    sm = SessionManager(_aim=aim, _prefix="clone-from-test", _tg=tg)
    base_url, runner = await _serve(await create_core_app(aim, sm, TitleManager()))
    return base_url, runner, aim


@pytest.mark.anyio
async def test_clone_from_refuses_a_different_base_url() -> None:
    async with anyio.create_task_group() as tg:
        base_url, runner, aim = await _with_app(tg)
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                async with session.post(f"{base_url}/ais", json=_SOURCE) as resp:
                    assert resp.status == 201
                for other in ("https://elsewhere.example.invalid/v1", "http://127.0.0.1:9/v1"):
                    body = {"clone_from": "src", "id": "copy", "base_url": other}
                    async with session.post(f"{base_url}/ais", json=body) as resp:
                        assert resp.status == 400, other
                assert [i.id for i in await aim.list_all()] == ["src"]
                # Reverse control: the rebind the SPA actually sends still works, and so does
                # restating the source's own base_url.
                for body in (
                    {"clone_from": "src", "id": "copy"},
                    {"clone_from": "src", "id": "copy2", "base_url": _SOURCE["base_url"], "model": "m2"},
                ):
                    async with session.post(f"{base_url}/ais", json=body) as resp:
                        assert resp.status == 201, await resp.text()
            clones = {i.id: i for i in await aim.list_all()}
            assert clones["copy"].base_url == clones["copy2"].base_url == _SOURCE["base_url"]
            assert clones["copy"].api_key == _SOURCE["api_key"]
            assert clones["copy2"].model == "m2"
        finally:
            await runner.cleanup()
            tg.cancel_scope.cancel()
