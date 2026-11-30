"""examples/http-tool loads through the kernel and its tool behaves as its README says."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from aiohttp import web

from psi_agent.session.tool_registry import ToolRegistry

TOOLS = Path(__file__).resolve().parents[1] / "examples" / "http-tool" / "tools"


@pytest.mark.anyio
async def test_schema_comes_from_the_signature() -> None:
    registry = await ToolRegistry.load(TOOLS)
    params = registry.tools["fetch_title"].parameters
    assert params["required"] == ["url"]
    assert params["properties"]["url"]["type"] == "string"
    assert params["properties"]["timeout_seconds"]["type"] == "number"


@pytest.mark.anyio
async def test_returns_the_title_and_reports_errors_as_text() -> None:
    async def handler(request: web.Request) -> web.Response:
        if request.path == "/missing":
            return web.Response(status=404)
        return web.Response(text="<html><head><title>\n  Hello   page </title></head></html>", content_type="text/html")

    registry = await ToolRegistry.load(TOOLS)
    fetch_title = registry.get("fetch_title")
    assert fetch_title is not None

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    try:
        await web.SockSite(runner, sock).start()
        assert await fetch_title(url=f"{base}/") == "Hello page"
        assert await fetch_title(url=f"{base}/missing") == f"Error: HTTP 404 from {base}/missing"
    finally:
        await runner.cleanup()
    assert (await fetch_title(url="file:///etc/passwd")).startswith("Error:")
