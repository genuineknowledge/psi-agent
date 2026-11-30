"""``fetch_file_bytes``: fetch outbound file bytes across containers.

Lives in the generic channel layer, not under any one channel: the function is platform-independent and
other channels reuse it."""

from __future__ import annotations

import anyio
import pytest
from aiohttp import web

from psi_agent.channel._file_bytes import MAX_FILE_BYTES, fetch_file_bytes
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.file_serving import MAX_FILE_BYTES as SESSION_MAX_FILE_BYTES
from psi_agent.session.server import _make_files_handler
from psi_agent.session.tool_registry import ToolRegistry


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _serve(workspace) -> tuple[web.AppRunner, str]:
    """Start a real session server exposing only ``GET /files``; return the runner and base URL."""
    agent = SessionAgent(
        ai_client=AiClient("http://nonexistent/v1"),
        tool_registry=ToolRegistry(),
        workspace_path=workspace,
    )
    app = web.Application()
    app.router.add_get("/files", _make_files_handler(agent))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}"


@pytest.mark.anyio
async def test_reads_bytes_from_session_files_endpoint(tmp_path):
    """End to end: start a real session server, fetch bytes from it, compare byte for byte.

    Only the "other container" boundary is mocked; HTTP, path checks and byte integrity run for real.
    """
    payload = "标题\n正文\n".encode()
    target = tmp_path / "交付物.md"
    await anyio.Path(target).write_bytes(payload)

    runner, base = await _serve(tmp_path)
    try:
        assert await fetch_file_bytes(base, str(target)) == payload
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_out_of_root_path_returns_none(tmp_path):
    """A path outside the root (endpoint 403) returns None, so the caller falls back instead of sending an empty
    attachment.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.md"
    await anyio.Path(outside).write_bytes(b"nope")

    runner, base = await _serve(workspace)
    try:
        assert await fetch_file_bytes(base, str(outside)) is None
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_returns_none_when_unreachable():
    """An unreachable peer container returns None instead of raising, so sending can reach the fallback."""
    # Nothing listens on 127.0.0.1:1.
    assert await fetch_file_bytes("http://127.0.0.1:1", "/workspace/x.md") is None


@pytest.mark.anyio
async def test_trailing_slash_in_source_is_tolerated(tmp_path):
    """A trailing slash on ``source`` still works: the URL must not become ``//files``."""
    target = tmp_path / "x.md"
    await anyio.Path(target).write_bytes(b"OK")

    runner, base = await _serve(tmp_path)
    try:
        assert await fetch_file_bytes(base + "/", str(target)) == b"OK"
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_empty_body_treated_as_failure(tmp_path):
    """A 0-byte file counts as failure: platforms reject empty attachments, so the caller should fall back."""
    target = tmp_path / "empty.md"
    await anyio.Path(target).write_bytes(b"")

    runner, base = await _serve(tmp_path)
    try:
        assert await fetch_file_bytes(base, str(target)) is None
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_oversize_response_returns_none(tmp_path, monkeypatch):
    """The client enforces the size limit too; the server limit is an independent second defense."""
    target = tmp_path / "big.md"
    await anyio.Path(target).write_bytes(b"x" * 64)

    runner, base = await _serve(tmp_path)
    try:
        monkeypatch.setattr("psi_agent.channel._file_bytes.MAX_FILE_BYTES", 8)
        assert await fetch_file_bytes(base, str(target)) is None
    finally:
        await runner.cleanup()


def test_max_bytes_is_30mb():
    """Hard-coded to 30MB; changing it must be explicit."""
    assert MAX_FILE_BYTES == 30 * 1024 * 1024


def test_max_bytes_agrees_with_session_side() -> None:
    """Both sides' limits must be equal; this is the only test that ties them together.

    The limit is written twice on purpose (channel must not import the session package, and each side
    is its own defense: the server refuses to serve bytes, the client refuses to receive them).
    Each side's ``== 30MB`` assertion cannot catch drift, and a mismatch is silent: the smaller limit
    wins. To change the limit, change both constants and this assertion together.
    """
    assert MAX_FILE_BYTES == SESSION_MAX_FILE_BYTES
