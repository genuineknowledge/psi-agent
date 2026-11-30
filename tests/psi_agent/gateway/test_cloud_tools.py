"""Cloud tool credential and transport tests, using loopback only."""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest
from aiohttp import web

from psi_agent.gateway.desktop._cloud_tools import CloudToolClient, CloudToolError, bind_cloud_tools, post_cloud_tool


# Deliberately no ``@pytest.mark.anyio`` and no ``anyio_backend`` fixture.
#
# The repo uses ``asyncio_mode = "auto"``, so pytest-asyncio owns all async tests and async fixtures.
# With an anyio marker the fixture belongs to pytest-asyncio and the test to anyio; each plugin starts
# its own event loop (on Linux they differ). The aiohttp server lives on the fixture's loop, which
# nothing drives after the fixture yields, so every request hits the 120s total timeout and raises
# ``TimeoutError``, wrapped as "cannot reach cloud tool service".
#
# On Windows the two plugins may share a loop, so this passes locally and fails on Linux.
# Leave everything to auto mode and never mix the two async plugins in one file.
@pytest.fixture
async def cloud_server() -> AsyncIterator[tuple[str, list[dict[str, Any]]]]:
    calls: list[dict[str, Any]] = []

    async def handle(request: web.Request) -> web.Response:
        payload = await request.json()
        calls.append({"path": request.path, "headers": dict(request.headers), "payload": payload})
        if payload.get("status"):
            return web.json_response({"message": "secret-upstream-key"}, status=payload["status"])
        if payload.get("redirect"):
            return web.Response(status=307, headers={"Location": "/stolen"})
        return web.json_response({"organic": [{"title": "sample"}]})

    app = web.Application()
    app.router.add_post("/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()
    try:
        yield f"http://127.0.0.1:{port}", calls
    finally:
        await runner.cleanup()


async def test_reads_current_token_each_request(cloud_server: tuple[str, list[dict[str, Any]]]) -> None:
    endpoint, calls = cloud_server
    token = "account-a"
    client = CloudToolClient(endpoint=endpoint, token_of=lambda: token)
    try:
        assert await client.post("/search/v1/google/search", {"q": "test"}) == {"organic": [{"title": "sample"}]}
        token = "account-b"
        await client.post("/search/v1/scrape", {"url": "https://example.com"})
        token = ""
        with pytest.raises(CloudToolError, match="请先登录"):
            await client.post("/search/v1/google/search", {})
        assert len(calls) == 2
        assert calls[0]["headers"]["Authorization"] == "Bearer account-a"
        assert calls[1]["headers"]["Authorization"] == "Bearer account-b"
    finally:
        await client.aclose()


async def test_rejects_redirect_and_sanitizes_error(cloud_server: tuple[str, list[dict[str, Any]]]) -> None:
    endpoint, calls = cloud_server
    client = CloudToolClient(endpoint=endpoint, token_of=lambda: "token")
    try:
        for payload in ({"redirect": True}, {"status": 401}, {"status": 502}):
            with pytest.raises(CloudToolError) as captured:
                await client.post("/llm/v1/chat/completions", payload)
            assert "secret-upstream-key" not in str(captured.value)
        assert len(calls) == 3
        with pytest.raises(CloudToolError, match="路径"):
            await client.post("https://evil.example/", {})
        assert len(calls) == 3
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "endpoint",
    ["http://evil.example", "https://user:password@example.com", "https://example.com/path", "https://example.com?x=1"],
)
def test_rejects_unsafe_account_origin(endpoint: str) -> None:
    with pytest.raises(ValueError):
        CloudToolClient(endpoint=endpoint, token_of=lambda: "token")


async def test_agent_binding_is_removed_on_close(cloud_server: tuple[str, list[dict[str, Any]]], tmp_path: Any) -> None:
    endpoint, calls = cloud_server
    client = bind_cloud_tools(agent=str(tmp_path), endpoint=endpoint, token_of=lambda: "token")
    await post_cloud_tool(str(tmp_path), "/search/v1/google/search", {})
    await client.aclose()
    with pytest.raises(CloudToolError):
        await post_cloud_tool(str(tmp_path), "/search/v1/google/search", {})
    assert len(calls) == 1
