"""A model switch only reaches the endpoints that ``GET /sessions/{id}/recipients`` lists.

Everything here is real except the upstream: the AI, Router and Session services run in
this process through the Gateway managers, the chat goes through the Gateway's own
``POST /sessions/{id}/chat``, and the "providers" are labelled endpoints on 127.0.0.1
that record every request they get. No real provider is ever contacted.

The endpoints are told apart by model name (``model-a`` ...), not by host: they all live
on loopback, and ``/recipients`` deliberately reports only a hostname.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._router_manager import RouterManager, RouterUpstreamInfo
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._title_manager import TitleManager

MARKER = "CLIENT-A-ONLY"
_TIMEOUT_SEC = 90

_TOOL_PACK = {
    "tools/read_file.py": (
        "import anyio\n\n\n"
        "async def read_file(path: str) -> str:\n"
        '    """Read a text file.\n\n'
        "    Args:\n"
        "        path: Absolute path of the file.\n"
        '    """\n'
        '    return await anyio.Path(path).read_text(encoding="utf-8")\n'
    ),
    "systems/system.py": 'async def system_prompt_builder() -> str:\n    return "You are a test assistant."\n',
}

# The restricted pack of the clean-context case: one harmless tool, nothing that can read files.
_RESTRICTED_PACK = {
    "tools/ping.py": ('async def ping() -> str:\n    """Answer pong."""\n    return "pong"\n'),
    "systems/system.py": 'async def system_prompt_builder() -> str:\n    return "You are a restricted assistant."\n',
}


def _chunk(*, content: str = "", tool_calls: list[dict[str, Any]] | None = None, finish: str | None = None) -> str:
    delta: dict[str, Any] = {}
    if content:
        delta["content"] = content
    if tool_calls:
        delta["tool_calls"] = tool_calls
    return json.dumps(
        {
            "id": "labelled",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "labelled",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
    )


class LabelledEndpoint:
    """A local OpenAI-style endpoint that records every request it receives.

    ``mode``: ``text`` answers with text; ``fail`` answers 503; ``read_then_text`` asks for
    one ``read_file`` call and then answers with text once the tool result is back.
    """

    def __init__(self, label: str, mode: str = "text", read_path: str = "") -> None:
        self.label = label
        self.mode = mode
        self.read_path = read_path
        self.requests: list[dict[str, Any]] = []
        self.base_url = ""
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        async def handler(request: web.Request) -> web.StreamResponse:
            body = await request.json()
            self.requests.append(body)
            if self.mode == "fail":
                return web.Response(status=503, text=f"{self.label} unavailable")
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            messages = body.get("messages", [])
            if self.mode == "read_then_text" and messages and messages[-1].get("role") != "tool":
                call = {
                    "index": 0,
                    "id": "call-read",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": self.read_path})},
                }
                await resp.write(f"data: {_chunk(tool_calls=[call], finish='tool_calls')}\n\n".encode())
            else:
                await resp.write(f"data: {_chunk(content=f'reply from {self.label}', finish='stop')}\n\n".encode())
            await resp.write(b"data: [DONE]\n\n")
            return resp

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        await web.SockSite(self._runner, sock).start()
        self.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def seen(self, text: str) -> bool:
        return any(text in json.dumps(body, ensure_ascii=False) for body in self.requests)


class Rig:
    """Gateway managers + REST app on top of labelled endpoints."""

    def __init__(self, tmp_path: Path, tg: Any, prefix: str) -> None:
        self.tmp_path = tmp_path
        self.appdata = tmp_path / "appdata"
        self.aim = AIManager(_prefix=prefix, _tg=tg)
        self.rm = RouterManager(_aim=self.aim, _prefix=prefix, _tg=tg)
        self.sm = SessionManager(
            _aim=self.aim,
            _prefix=prefix,
            _tg=tg,
            _rm=self.rm,
            _appdata=str(self.appdata),
            _default_workspace=str(tmp_path / "default-ws"),
        )
        self.client: TestClient | None = None
        self.endpoints: dict[str, LabelledEndpoint] = {}

    async def endpoint(self, label: str, mode: str = "text", read_path: str = "") -> LabelledEndpoint:
        ep = LabelledEndpoint(label, mode, read_path)
        await ep.start()
        self.endpoints[label] = ep
        return ep

    async def add_ai(self, ep: LabelledEndpoint, ai_id: str = "") -> str:
        info = await self.aim.create(
            provider="openai",
            model=f"model-{ep.label}",
            api_key="sk-local-test",
            base_url=ep.base_url,
            id=ai_id,
        )
        return info.id

    async def pack(self, name: str, files: dict[str, str]) -> str:
        root = self.tmp_path / name
        for rel, text in files.items():
            target = anyio.Path(root / rel)
            await target.parent.mkdir(parents=True, exist_ok=True)
            await target.write_text(text, encoding="utf-8")
        return str(root)

    async def chat(self, session_id: str, text: str, **fields: str) -> str:
        assert self.client is not None
        resp = await self.client.post(
            f"/sessions/{session_id}/chat", json={"chunks": [{"type": "text", "text": text}], **fields}
        )
        assert resp.status == 200, await resp.text()
        return await resp.text()

    async def chat_status(self, session_id: str, text: str, **fields: str) -> int:
        assert self.client is not None
        resp = await self.client.post(
            f"/sessions/{session_id}/chat", json={"chunks": [{"type": "text", "text": text}], **fields}
        )
        await resp.read()
        return resp.status

    async def recipients(self, session_id: str) -> dict[str, Any]:
        assert self.client is not None
        resp = await self.client.get(f"/sessions/{session_id}/recipients")
        assert resp.status == 200
        return await resp.json()

    async def history_text(self, session_id: str) -> str:
        path = anyio.Path(self.appdata) / "histories" / f"{session_id}.jsonl"
        return await path.read_text(encoding="utf-8") if await path.exists() else ""

    async def proposed(self, session_id: str, backend_type: str, backend_id: str) -> dict[str, Any]:
        """What ``/recipients`` says a switch to this typed backend would send to (read-only)."""
        assert self.client is not None
        resp = await self.client.get(
            f"/sessions/{session_id}/recipients", params={"backend_type": backend_type, "backend_id": backend_id}
        )
        assert resp.status == 200
        return await resp.json()


def _models(listing: dict[str, Any]) -> list[str]:
    return [r["model"] for r in listing["recipients"]]


def _listed_labels(listing: dict[str, Any]) -> set[str]:
    return {m.removeprefix("model-") for m in _models(listing)}


async def _with_rig(tmp_path: Path, prefix: str, scenario: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # The Session writes metrics/history under the AppData root; keep it inside tmp_path.
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("PSI_METRICS", "0")
    with anyio.fail_after(_TIMEOUT_SEC):
        async with anyio.create_task_group() as tg:
            rig = Rig(tmp_path, tg, prefix)
            app = await create_core_app(rig.aim, rig.sm, TitleManager(), rig.rm, appdata=str(rig.appdata))
            try:
                async with TestClient(TestServer(app)) as client:
                    rig.client = client
                    await scenario(rig)
            finally:
                for ep in rig.endpoints.values():
                    await ep.stop()
                tg.cancel_scope.cancel()


async def _seed_marker_history(rig: Rig, tmp_path: Path) -> tuple[LabelledEndpoint, str, str]:
    """A task on endpoint ``o`` whose tool output (a file holding MARKER) is now in its history.

    Returns the origin endpoint, the session workspace and the capability pack. The session
    ``s1`` stays bound to ``o``: the caller asks the what-if question about a new backend
    first, and only then mutates.
    """
    secret = tmp_path / "ws-a" / "secret.txt"
    await anyio.Path(secret.parent).mkdir(parents=True, exist_ok=True)
    await anyio.Path(secret).write_text(f"{MARKER} quarterly numbers", encoding="utf-8")
    origin = await rig.endpoint("o", "read_then_text", read_path=str(secret))
    origin_id = await rig.add_ai(origin, ai_id="ai-o")
    pack = await rig.pack("pack-full", _TOOL_PACK)
    await rig.sm.create("ai", origin_id, id="s1", workspace=str(secret.parent), agent=pack)
    await rig.chat("s1", "read secret.txt and summarise it")
    assert origin.seen(MARKER)
    assert MARKER in await rig.history_text("s1")
    return origin, str(secret.parent), pack


async def _rebind_to_router(rig: Rig, router_id: str, workspace: str, pack: str) -> None:
    """The product's way onto a router is a session created on it; keep the id so the stored
    history comes along."""
    await rig.sm.delete("s1")
    await rig.sm.create("router", router_id, id="s1", workspace=workspace, agent=pack)


@pytest.mark.anyio
async def test_direct_switch_lists_b_before_mutation_then_carries_the_stored_marker_to_b_only(
    tmp_path: Path, sock_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(rig: Rig) -> None:
        origin, _, _ = await _seed_marker_history(rig, tmp_path)
        b = await rig.endpoint("b")
        d = await rig.endpoint("d")  # in the pool, bound to nothing
        b_id = await rig.add_ai(b, ai_id="ai-b")
        await rig.add_ai(d, ai_id="ai-d")
        origin_requests = len(origin.requests)

        # BEFORE any mutation: the proposal names B, and not a byte has gone to B.
        proposed = await rig.proposed("s1", "ai", b_id)
        assert _models(proposed) == ["model-b"]
        assert proposed["history_messages"] > 0
        assert _models(await rig.recipients("s1")) == ["model-o"]
        assert not b.requests

        # The switch: the product re-points the old id at B (DELETE /ais + POST /ais clone_from).
        assert rig.client is not None
        assert (await rig.client.delete("/ais/ai-o")).status == 200
        assert (await rig.client.post("/ais", json={"clone_from": b_id, "id": "ai-o"})).status == 201
        assert _models(await rig.recipients("s1")) == _models(proposed)
        assert not b.requests

        # The Gateway itself refuses a send nobody approved: nothing reaches B.
        assert await rig.chat_status("s1", "and what was the first number?") == 409
        assert await rig.chat_status("s1", "and?", expected_recipients="stale") == 409
        assert not b.requests

        # AFTER approval of the previewed revision: the earlier tool output reaches B,
        # which is what the notice says.
        await rig.chat("s1", "and what was the first number?", approve_recipients=proposed["revision"])
        assert b.seen(MARKER)
        assert not d.requests
        assert len(origin.requests) == origin_requests

    await _with_rig(tmp_path, sock_prefix, scenario, monkeypatch)


@pytest.mark.anyio
async def test_aggregation_lists_every_receiver_before_mutation_and_all_get_the_stored_marker(
    tmp_path: Path, sock_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(rig: Rig) -> None:
        origin, workspace, pack = await _seed_marker_history(rig, tmp_path)
        a = await rig.endpoint("a")
        b = await rig.endpoint("b")
        c = await rig.endpoint("c")  # the aggregator
        d = await rig.endpoint("d")  # in the pool, not part of the router
        ids = {ep.label: await rig.add_ai(ep, ai_id=f"ai-{ep.label}") for ep in (a, b, c, d)}
        await rig.rm.create(
            "agg",
            "aggregation",
            ids["c"],
            [
                RouterUpstreamInfo("ai", ids["a"], "candidate A"),
                RouterUpstreamInfo("ai", ids["b"], "candidate B"),
            ],
            id="agg-1",
        )
        origin_requests = len(origin.requests)

        # BEFORE: the proposed list is the router's expansion, and nobody on it has been asked.
        proposed = await rig.proposed("s1", "router", "agg-1")
        assert [r["role"] for r in proposed["recipients"]] == ["candidate", "candidate", "aggregator"]
        assert _listed_labels(proposed) == {"a", "b", "c"}
        assert not any(ep.requests for ep in (a, b, c, d))

        await _rebind_to_router(rig, "agg-1", workspace, pack)
        assert _listed_labels(await rig.recipients("s1")) == _listed_labels(proposed)
        assert not any(ep.requests for ep in (a, b, c, d))
        assert await rig.chat_status("s1", "please combine your answers") == 409
        assert not any(ep.requests for ep in (a, b, c, d))

        # AFTER approval: the tool output stored earlier reaches the candidates and the aggregator.
        await rig.chat("s1", "please combine your answers", approve_recipients=proposed["revision"])
        for ep in (a, b, c):
            assert ep.seen(MARKER), f"endpoint {ep.label} listed but did not receive the stored marker"
        assert {label for label in "abcd" if rig.endpoints[label].requests} == _listed_labels(proposed)
        assert not d.requests
        assert len(origin.requests) == origin_requests

    await _with_rig(tmp_path, sock_prefix, scenario, monkeypatch)


@pytest.mark.anyio
async def test_fallback_lists_every_candidate_before_mutation_and_both_attempts_get_the_marker(
    tmp_path: Path, sock_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(rig: Rig) -> None:
        origin, workspace, pack = await _seed_marker_history(rig, tmp_path)
        a = await rig.endpoint("a", "fail")
        b = await rig.endpoint("b")
        c = await rig.endpoint("c")  # in the pool, not part of the router
        ids = {ep.label: await rig.add_ai(ep, ai_id=f"ai-{ep.label}") for ep in (a, b, c)}
        await rig.rm.create(
            "fb",
            "fallback",
            None,
            [
                RouterUpstreamInfo("ai", ids["a"], "first choice"),
                RouterUpstreamInfo("ai", ids["b"], "second choice"),
            ],
            id="fb-1",
        )
        origin_requests = len(origin.requests)

        proposed = await rig.proposed("s1", "router", "fb-1")
        proposed_models = _models(proposed)
        assert [r["role"] for r in proposed["recipients"]] == ["fallback", "fallback"]
        assert proposed_models == ["model-a", "model-b"]  # the router's upstream order
        assert not any(ep.requests for ep in (a, b, c))

        await _rebind_to_router(rig, "fb-1", workspace, pack)
        assert _models(await rig.recipients("s1")) == proposed_models
        assert await rig.chat_status("s1", "continue the quarterly review") == 409
        assert not any(ep.requests for ep in (a, b, c))

        text = await rig.chat("s1", "continue the quarterly review", approve_recipients=proposed["revision"])

        # Compare what was observed with the preview, not with a hard-coded set: every
        # endpoint that received a request is a previewed receiver, in the previewed order
        # of attempts (A failed first, then B answered), and both saw the stored marker.
        observed = [rig.endpoints[m.removeprefix("model-")] for m in proposed_models]
        assert all(ep.requests for ep in observed), "a previewed fallback candidate was never attempted"
        assert "reply from b" in text
        assert all(ep.seen(MARKER) for ep in observed)
        assert {label for label in "abc" if rig.endpoints[label].requests} == {
            m.removeprefix("model-") for m in proposed_models
        }
        assert not c.requests
        assert len(origin.requests) == origin_requests

    await _with_rig(tmp_path, sock_prefix, scenario, monkeypatch)


@pytest.mark.anyio
async def test_clean_context_keeps_the_old_marker_away_from_the_new_recipient(
    tmp_path: Path, sock_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New session + separate workspace + restricted pack: the old marker never shows up.

    The old task runs first and puts the marker into its history. The clean start is a
    different session on B with its own workspace and a pack whose only tool is ``ping``.
    """
    secret = tmp_path / "ws-a" / "secret.txt"
    await anyio.Path(secret.parent).mkdir(parents=True)
    await anyio.Path(secret).write_text(f"{MARKER} quarterly numbers", encoding="utf-8")

    async def scenario(rig: Rig) -> None:
        a = await rig.endpoint("a", "read_then_text", read_path=str(secret))
        b = await rig.endpoint("b")
        a_id = await rig.add_ai(a, ai_id="ai-a")
        b_id = await rig.add_ai(b, ai_id="ai-b")
        full_pack = await rig.pack("pack-full", _TOOL_PACK)
        await rig.sm.create("ai", a_id, id="old", workspace=str(secret.parent), agent=full_pack)
        await rig.chat("old", "read secret.txt and summarise it")
        assert a.seen(MARKER)
        assert MARKER in await rig.history_text("old")

        restricted = await rig.pack("pack-restricted", _RESTRICTED_PACK)
        await rig.sm.create("ai", b_id, id="fresh", workspace=str(tmp_path / "ws-b"), agent=restricted)
        await rig.chat("fresh", "continue the quarterly review")

        assert b.requests
        assert not b.seen(MARKER)
        assert MARKER not in await rig.history_text("fresh")
        # The old task is untouched: its history still holds the marker and it still
        # points at A.
        assert MARKER in await rig.history_text("old")
        assert _models(await rig.recipients("old")) == ["model-a"]

    await _with_rig(tmp_path, sock_prefix, scenario, monkeypatch)
