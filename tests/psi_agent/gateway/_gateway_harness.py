"""A real Gateway boot for acceptance tests: REST + chat SSE over HTTP, a scripted upstream model.

Used by the file round trip and the provider-key round trip. What is real: the
whole ``run_core_gateway`` start-up (migrate, load, restore, persist), the REST routes, the
chat SSE route, ``ChatManager``, ``ChannelCore``, the in-process ``Session`` and ``Ai``
components, and the agent loop with real tools. What is scripted: the upstream model, an
OpenAI-compatible SSE server that pops one reply per request and records every request.

Not collected by pytest (leading underscore). The OS keychain is never involved: the repo
root ``conftest.py`` installs the fail backend, and ``install_fake_keyring`` swaps in an
in-memory fake for the secret store.
"""

from __future__ import annotations

import base64
import json
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, FormData, web

from psi_agent.gateway._core_entry import CoreContext, GatewayCore, random_port, run_core_gateway
from psi_agent.gateway._secret_store import SecretStore
from psi_agent.gateway.desktop._routes import register_desktop_routes
from psi_agent.protocol import SSE_DONE, parse_sse_data
from psi_agent.session import live_agent
from tests.psi_agent.gateway.test_secret_store import FakeKeyring

WRITE_TOOL = """from __future__ import annotations

import os


async def write_report(path: str, text: str) -> str:
    \"\"\"Write a report file.

    Args:
        path: Absolute output path.
        text: File content.
    \"\"\"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return f"[OK] wrote to {path}"
"""


def isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep a gateway boot inside *tmp_path*: AppData, home (pitfall 21) and the process env it writes."""
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("HAITUN_LANG", "zh-CN")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def install_fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    """Every ``SecretStore`` in this process uses one in-memory keyring (the real one is never loaded)."""
    fake = FakeKeyring()
    monkeypatch.setattr(SecretStore, "_load_keyring", lambda self: fake)
    return fake


def _chunk(delta: dict[str, Any], finish_reason: str | None) -> str:
    return json.dumps(
        {
            "id": "scripted",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
    )


def text_reply(content: str) -> list[str]:
    return [_chunk({"content": content}, "stop")]


def tool_reply(name: str, arguments: dict[str, Any]) -> list[str]:
    call = {
        "index": 0,
        "id": f"call-{uuid.uuid4().hex[:8]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    return [_chunk({"tool_calls": [call]}, "tool_calls")]


@dataclass
class ScriptedUpstream:
    """An OpenAI-compatible ``/chat/completions`` server that answers from a queue."""

    replies: list[list[str]] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    authorizations: list[str] = field(default_factory=list)
    default: list[str] = field(default_factory=lambda: text_reply("ok"))
    _runner: web.AppRunner | None = None
    base_url: str = ""

    def queue(self, *replies: list[str]) -> None:
        self.replies.extend(replies)

    async def start(self) -> str:
        async def handler(request: web.Request) -> web.StreamResponse:
            self.bodies.append(await request.json())
            self.authorizations.append(request.headers.get("Authorization", ""))
            chunks = self.replies.pop(0) if self.replies else self.default
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            for line in chunks:
                await response.write(f"data: {line}\n\n".encode())
            await response.write(b"data: [DONE]\n\n")
            return response

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        await web.SockSite(self._runner, sock).start()
        self.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        return self.base_url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def user_messages(self) -> list[str]:
        """Every user message the model has been sent, in order (what the agent actually received)."""
        out: list[str] = []
        for body in self.bodies:
            for message in body.get("messages", []):
                if message.get("role") == "user" and isinstance(message.get("content"), str):
                    out.append(message["content"])
        return out


@dataclass
class GatewayClient:
    """What a user of the running gateway can do: REST calls and chat turns."""

    ctx: CoreContext
    http: ClientSession

    @property
    def addr(self) -> str:
        return self.ctx.addr

    async def get(self, path: str) -> tuple[int, bytes]:
        async with self.http.get(f"{self.addr}{path}") as response:
            return response.status, await response.read()

    async def get_json(self, path: str) -> Any:
        status, body = await self.get(path)
        assert status == 200, (path, status, body[:200])
        return json.loads(body)

    async def post_json(self, path: str, body: dict[str, Any], *, expect: int = 201) -> Any:
        async with self.http.post(f"{self.addr}{path}", json=body) as response:
            payload = await response.read()
            assert response.status == expect, (path, response.status, payload[:300])
            return json.loads(payload)

    async def create_ai(self, *, base_url: str, api_key: str, ai_id: str = "ai1") -> dict[str, Any]:
        body = {"provider": "openai", "model": "test", "api_key": api_key, "base_url": base_url, "id": ai_id}
        return await self.post_json("/ais", body)

    async def create_session(
        self, *, session_id: str, workspace: Path, agent: str = "", ai_id: str = "ai1"
    ) -> dict[str, Any]:
        body = {
            "backend_type": "ai",
            "backend_id": ai_id,
            "id": session_id,
            "workspace": str(workspace),
            "agent": agent,
        }
        return await self.post_json("/sessions", body)

    @staticmethod
    async def _events(response: Any) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        async for raw in response.content:
            data = parse_sse_data(raw.decode().strip())
            if not data:
                continue  # blank line or SSE comment (keepalive)
            if data == SSE_DONE:
                break
            events.append(json.loads(data))
        return events

    async def chat(self, session_id: str, text: str) -> list[dict[str, Any]]:
        """One chat turn through ``POST /sessions/{id}/chat`` (JSON); returns the SSE events."""
        body = {"chunks": [{"type": "text", "text": text}]}
        async with self.http.post(f"{self.addr}/sessions/{session_id}/chat", json=body) as response:
            assert response.status == 200, response.status
            return await self._events(response)

    async def upload(self, session_id: str, *, text: str, filename: str, data: bytes) -> list[dict[str, Any]]:
        """The way the browser sends an attachment: multipart with a ``chunks`` field and a ``file`` part."""
        form = FormData()
        form.add_field("chunks", json.dumps([{"type": "text", "text": text}]))
        form.add_field("file", data, filename=filename, content_type="application/octet-stream")
        async with self.http.post(f"{self.addr}/sessions/{session_id}/chat", data=form) as response:
            assert response.status == 200, response.status
            return await self._events(response)

    async def preview(self, path: str, session_id: str) -> tuple[int, bytes]:
        """``GET /workspace/file``: the bytes the UI would show, or the refusal status."""
        status, body = await self.get(f"/workspace/file?path={quote(path, safe='')}&session_id={quote(session_id)}")
        if status != 200:
            return status, b""
        return status, base64.b64decode(json.loads(body)["data"])


async def boot_gateway(
    appdata: Path,
    *,
    prefix: str,
    default_agent: str,
    default_workspace: str,
    scenario: Callable[[GatewayClient], Awaitable[Any]],
    desktop_routes: bool = True,
) -> Any:
    """Start the gateway on *appdata*, run *scenario* against it over HTTP, then shut it down.

    Assertions belong in the caller, after this returns: anyio wraps an exception raised
    inside the gateway's task group in an exception group. The scenario's return value is
    handed back for that purpose.
    """
    live_agent.reset_all()
    result: list[Any] = []

    async def register(app: web.Application, ctx: CoreContext) -> None:
        del ctx
        if desktop_routes:
            await register_desktop_routes(app)

    async def serve(ctx: CoreContext) -> None:
        async with ClientSession(timeout=ClientTimeout(total=60)) as http:
            result.append(await scenario(GatewayClient(ctx=ctx, http=http)))

    await run_core_gateway(
        GatewayCore(
            listen=f"http://127.0.0.1:{random_port()}",
            socket_path=prefix,
            default_agent=default_agent,
            default_workspace=default_workspace,
            appdata=str(appdata),
        ),
        register=register,
        serve=serve,
    )
    assert result, "the scenario never ran: the gateway did not get as far as serving"
    return result[0]


async def make_pack(root: Path, tool_source: str = WRITE_TOOL, tool_file: str = "write_report") -> str:
    """A capability pack with one tool, written under *root* (``tools/<tool_file>.py``)."""
    tools = anyio.Path(root) / "tools"
    await tools.mkdir(parents=True, exist_ok=True)
    await (tools / f"{tool_file}.py").write_text(tool_source, encoding="utf-8")
    return str(await anyio.Path(root).resolve())
