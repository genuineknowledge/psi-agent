"""``GET /files``: serves bytes for outbound files to a channel in another process.

Path checks in ``resolve_within_root`` are tested without HTTP (escape, out-of-root, oversize).
The endpoint runs on a real aiohttp server over TCP
(``channel_socket: http://0.0.0.0:8081``); Unix sockets are unavailable on Windows.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent.channel._markers import SendMarkerScanner
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.file_serving import (
    MAX_FILE_BYTES,
    FileServingError,
    OutboundSendGate,
    resolve_within_root,
)
from psi_agent.session.server import _make_files_handler
from psi_agent.session.tool_registry import ToolRegistry
from tests.psi_agent.gateway._gateway_harness import WRITE_TOOL, ScriptedUpstream, text_reply, tool_reply


def _agent(workspace: Path | None) -> SessionAgent:
    return SessionAgent(
        ai_client=AiClient("http://nonexistent/v1"),
        tool_registry=ToolRegistry(),
        workspace_path=workspace,
    )


# -- path checks (no HTTP) ---------------------------------------------------------


@pytest.mark.anyio
async def test_resolve_accepts_file_inside_root(tmp_path: Path) -> None:
    target = tmp_path / "deliverable.md"
    target.write_text("hello", encoding="utf-8")
    resolved = await resolve_within_root(str(target), tmp_path)
    assert resolved.read_text(encoding="utf-8") == "hello"


@pytest.mark.anyio
async def test_resolve_rejects_dotdot_escape(tmp_path: Path) -> None:
    """``..`` escapes must be rejected after resolve; without resolve they would pass."""
    root = tmp_path / "workspace"
    (root / "pub").mkdir(parents=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    escape = str(root / "pub" / ".." / ".." / "secret.txt")
    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(escape, root)
    assert excinfo.value.status == 403


@pytest.mark.anyio
async def test_resolve_rejects_symlink_escape(tmp_path: Path) -> None:
    """A symlink pointing outside the root is rejected too: the path is inside the root, the target is not."""
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "innocent.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"symlink not available: {e}")

    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(link), root)
    assert excinfo.value.status == 403


@pytest.mark.anyio
async def test_resolve_rejects_when_no_workspace_root(tmp_path: Path) -> None:
    """With no workspace root, always reject: no boundary does not mean the whole filesystem."""
    target = tmp_path / "f.md"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(target), None)
    assert excinfo.value.status == 403


@pytest.mark.anyio
async def test_resolve_rejects_empty_path(tmp_path: Path) -> None:
    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root("   ", tmp_path)
    assert excinfo.value.status == 400


@pytest.mark.anyio
async def test_resolve_missing_file_is_404(tmp_path: Path) -> None:
    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(tmp_path / "nope.md"), tmp_path)
    assert excinfo.value.status == 404


@pytest.mark.anyio
async def test_resolve_directory_is_400(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(sub), tmp_path)
    assert excinfo.value.status == 400


@pytest.mark.anyio
async def test_resolve_oversize_is_413(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Oversize is rejected before reading into memory, so a st_size above the limit is enough."""
    monkeypatch.setattr("psi_agent.session.file_serving.MAX_FILE_BYTES", 8)
    target = tmp_path / "big.bin"
    target.write_bytes(b"0123456789")
    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(target), tmp_path)
    assert excinfo.value.status == 413


def test_max_file_bytes_matches_channel_limit() -> None:
    """Per-file channel limit of 30MB; matches ``_MAX_OUTBOUND_FILE_BYTES`` on the channel side."""
    assert MAX_FILE_BYTES == 30 * 1024 * 1024


# -- endpoint (real aiohttp server, TCP) ---------------------------------------------


async def _serve(agent: SessionAgent) -> tuple[web.AppRunner, str]:
    app = web.Application()
    app.router.add_get("/files", _make_files_handler(agent))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, f"http://127.0.0.1:{port}"


@pytest.mark.anyio
async def test_endpoint_serves_bytes_verbatim(tmp_path: Path) -> None:
    """Bytes must match exactly and carry a filename, which becomes the attachment name the user sees."""
    payload = "标题\n正文 with ünïcode\n".encode()
    target = tmp_path / "交付物.md"
    target.write_bytes(payload)

    runner, base = await _serve(_agent(tmp_path))
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=10)) as http,
            http.get(f"{base}/files", params={"path": str(target)}) as resp,
        ):
            assert resp.status == 200
            assert await resp.read() == payload
            assert "交付物.md" in resp.headers.get("Content-Disposition", "")
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_endpoint_rejects_escape_with_403(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    # Use content that cannot appear in the path to prove no file content leaked:
    # error messages echo the request path, so asserting on the file name proves nothing.
    outside.write_text("CLASSIFIED-PAYLOAD", encoding="utf-8")

    runner, base = await _serve(_agent(root))
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=10)) as http,
            http.get(f"{base}/files", params={"path": str(outside)}) as resp,
        ):
            assert resp.status == 403
            assert "CLASSIFIED-PAYLOAD" not in await resp.text()
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_endpoint_missing_file_is_404(tmp_path: Path) -> None:
    runner, base = await _serve(_agent(tmp_path))
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=10)) as http,
            http.get(f"{base}/files", params={"path": str(tmp_path / "nope.md")}) as resp,
        ):
            assert resp.status == 404
    finally:
        await runner.cleanup()


# -- files under .private/ are not served --
#
# The Gateway never serves a file under a ``.private/`` directory in the workspace. The check runs on the
# resolved path, so a symlink that points into ``.private/`` is refused as well.


@pytest.mark.anyio
async def test_private_space_file_is_403(tmp_path: Path) -> None:
    """Inside the root but under .private/: the path is valid, yet no bytes are served."""
    private = tmp_path / ".private" / "user-owner"
    private.mkdir(parents=True)
    target = private / "salary.xlsx"
    target.write_text("PRIVATE-PAYLOAD", encoding="utf-8")

    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(target), tmp_path)
    assert excinfo.value.status == 403


@pytest.mark.anyio
async def test_private_space_blocked_without_any_configuration(tmp_path: Path) -> None:
    """Files under ``.private/`` are refused with no configuration at all.

    The ``.private/`` rule is fixed in the file-serving layer, so no setting is needed to keep those files private.
    """
    private = tmp_path / ".private" / "user-whoever"
    private.mkdir(parents=True)
    target = private / "notes.md"
    target.write_text("x", encoding="utf-8")

    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(target), tmp_path)
    assert excinfo.value.status == 403


@pytest.mark.anyio
async def test_symlink_into_private_space_is_403(tmp_path: Path) -> None:
    """A symlink outside ``.private/`` that points into it: invisible on the path string, caught after resolve."""
    private = tmp_path / ".private" / "user-owner"
    private.mkdir(parents=True)
    secret = private / "secret.md"
    secret.write_text("PRIVATE-PAYLOAD", encoding="utf-8")

    link = tmp_path / "innocent.md"
    try:
        link.symlink_to(secret)
    except OSError:
        pytest.skip("Windows 上无 SeCreateSymbolicLinkPrivilege")

    with pytest.raises(FileServingError) as excinfo:
        await resolve_within_root(str(link), tmp_path)
    assert excinfo.value.status == 403


@pytest.mark.anyio
async def test_public_file_named_like_private_is_served(tmp_path: Path) -> None:
    """Checks directory hierarchy, not names containing .private, so ordinary files are not hit."""
    target = tmp_path / "how-to-use-.private-dirs.md"
    target.write_text("public doc", encoding="utf-8")

    resolved = await resolve_within_root(str(target), tmp_path)
    assert resolved.name == target.name


@pytest.mark.anyio
async def test_endpoint_private_file_403_without_leaking(tmp_path: Path) -> None:
    """The endpoint rejects it as well and does not echo file content."""
    private = tmp_path / ".private" / "user-owner"
    private.mkdir(parents=True)
    target = private / "payroll.md"
    target.write_text("CLASSIFIED-PAYLOAD", encoding="utf-8")

    runner, base = await _serve(_agent(tmp_path))
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=10)) as http,
            http.get(f"{base}/files", params={"path": str(target)}) as resp,
        ):
            assert resp.status == 403
            assert "CLASSIFIED-PAYLOAD" not in await resp.text()
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_send_gate_drops_a_path_outside_the_workspace(tmp_path: Path) -> None:
    inside = tmp_path / "note.md"
    inside.write_text("ok", encoding="utf-8")
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("no", encoding="utf-8")
    gate = OutboundSendGate(tmp_path)
    try:
        first = await gate.feed(f"see [SEND:{outside}")
        second = await gate.feed("] and [SEND:" + str(inside) + "]")
        tail = await gate.flush()
    finally:
        outside.unlink(missing_ok=True)
    text = first + second + tail
    assert str(outside) not in text
    assert "not sent" in text
    assert f"[SEND:{inside}]" in text


def _sse_data(raw: bytes) -> str | None:
    text = raw.decode().strip()
    return text[5:].lstrip() if text.startswith("data:") else None


async def _chat_once(base: str, message: str) -> tuple[str, list[str]]:
    """One real ``POST /chat/completions`` turn: the content the channel receives and the ``[SEND:]`` paths in it."""
    scanner = SendMarkerScanner()
    paths: list[str] = []
    content = ""
    async with (
        ClientSession(timeout=ClientTimeout(total=30)) as http,
        http.post(
            f"{base}/chat/completions",
            json={"model": "test", "messages": [{"role": "user", "content": message}], "stream": True},
        ) as resp,
    ):
        assert resp.status == 200
        async for raw in resp.content:
            data = _sse_data(raw)
            if not data or data == "[DONE]":
                continue
            delta = json.loads(data)["choices"][0]["delta"]
            piece = delta.get("content") or ""
            content += piece
            paths.extend(chunk.path for chunk in scanner.feed(piece))
    return content, paths


async def _serve_full(agent: SessionAgent) -> tuple[web.AppRunner, str]:
    """A session server with both the chat route and ``/files``, as ``serve_session`` mounts them."""
    app = web.Application()
    app.router.add_post("/chat/completions", agent.handle_request)
    app.router.add_get("/files", _make_files_handler(agent))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}"


async def _fetch(base: str, path: str) -> tuple[int, bytes]:
    async with (
        ClientSession(timeout=ClientTimeout(total=10)) as http,
        http.get(f"{base}/files", params={"path": path}) as resp,
    ):
        return resp.status, await resp.read()


@pytest.mark.anyio
async def test_genuine_tool_output_is_sent_and_served_after_agent_rebuild(tmp_path: Path) -> None:
    """A file a real agent turn wrote is announced by the reply and fetched via ``GET /files``, also after a rebuild.

    The agent runs a real tool through the loop (the model is scripted). Nothing here calls
    ``authorize_send_text`` or ``resolve_within_root`` directly: the ``[SEND:]`` the channel
    scanner sees is the one the server streamed (after the send gate), and the bytes come from
    the HTTP route. Then the agent is rebuilt from disk, the same way a restart does it, and a
    new turn sends the same file again.
    """
    workspace = tmp_path / "workspace"
    await anyio.Path(workspace).mkdir()
    pack = tmp_path / "pack" / "tools"
    await anyio.Path(pack).mkdir(parents=True)
    await anyio.Path(pack / "write_report.py").write_text(WRITE_TOOL, encoding="utf-8")
    target = workspace / "report.md"
    content = "the deliverable bytes"

    upstream = ScriptedUpstream()
    base_url = await upstream.start()

    async def build_agent() -> SessionAgent:
        return SessionAgent(
            ai_client=AiClient(base_url),
            tool_registry=await ToolRegistry.load(pack),
            workspace_path=workspace,
            appdata_root=str(tmp_path / "appdata"),
            conversation=Conversation(),
        )

    upstream.queue(
        tool_reply("write_report", {"path": str(target), "text": content}),
        text_reply(f"done [SEND:{target}]"),
    )
    runner, base = await _serve_full(await build_agent())
    try:
        said, paths = await _chat_once(base, "write the report")
        assert paths == [str(target)], said
        assert await anyio.Path(target).read_text(encoding="utf-8") == content, "the tool really wrote it"
        assert await _fetch(base, paths[0]) == (200, content.encode())
    finally:
        await runner.cleanup()

    upstream.queue(text_reply(f"again [SEND:{target}]"))
    runner, base = await _serve_full(await build_agent())
    try:
        _said, paths_again = await _chat_once(base, "send it again")
        assert paths_again == [str(target)]
        assert await _fetch(base, paths_again[0]) == (200, content.encode())
    finally:
        await runner.cleanup()
        await upstream.stop()
