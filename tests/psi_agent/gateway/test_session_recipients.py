"""GET /sessions/{id}/recipients: who receives a session's history and tool output.

The managers are the real classes with their registries filled in directly, so no AI,
Router or Session process is spawned: the handler only reads registry state.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from loguru import logger

from psi_agent.gateway.server import create_core_app
from psi_agent.router import RouterBackendType
from psi_agent.runtime._ai_manager import AiInfo, AIManager, _AiEntry
from psi_agent.runtime._history_manager import HistoryManager
from psi_agent.runtime._router_manager import RouterInfo, RouterManager, RouterUpstreamInfo, _RouterEntry
from psi_agent.runtime._session_manager import SessionInfo, SessionManager, _SessionEntry
from psi_agent.runtime._session_relocate import copy_session_artifacts
from psi_agent.runtime._title_manager import TitleManager

_SECRET = "sk-must-never-leave-the-gateway"


def _ai_info(ai_id: str, model: str, base_url: str) -> AiInfo:
    return AiInfo(
        id=ai_id,
        socket=f"/tmp/{ai_id}.sock",
        provider="openai",
        model=model,
        api_key=_SECRET,
        base_url=base_url,
    )


def _router_info(
    router_id: str,
    mode: str,
    router_ai_id: str | None,
    upstreams: tuple[RouterUpstreamInfo, ...],
) -> RouterInfo:
    return RouterInfo(
        id=router_id,
        name=router_id,
        socket=f"/tmp/{router_id}.sock",
        mode=mode,
        router_ai_id=router_ai_id,
        upstreams=upstreams,
        router_timeout=None,
        target_timeout=None,
        max_context_chars=12_000,
    )


def _up(kind: RouterBackendType, backend_id: str, description: str = "") -> RouterUpstreamInfo:
    return RouterUpstreamInfo(backend_type=kind, backend_id=backend_id, description=description)


class _Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.aim = AIManager(_prefix="recipients-test", _tg=None)
        self.rm = RouterManager(_aim=self.aim, _prefix="recipients-test", _tg=None)
        self.sm = SessionManager(_aim=self.aim, _prefix="recipients-test", _tg=None, _rm=self.rm)

    def add_ai(self, ai_id: str, model: str, base_url: str) -> None:
        self.aim._entries[ai_id] = _AiEntry(scope=anyio.CancelScope(), info=_ai_info(ai_id, model, base_url))

    def add_router(self, info: RouterInfo) -> None:
        self.rm._entries[info.id] = _RouterEntry(scope=anyio.CancelScope(), info=info)

    def add_session(self, session_id: str, backend_type: str, backend_id: str) -> None:
        info = SessionInfo(
            id=session_id,
            backend_type=backend_type,
            backend_id=backend_id,
            workspace=str(self.tmp_path / "ws"),
            channel_socket=f"/tmp/{session_id}.sock",
        )
        self.sm._entries[session_id] = _SessionEntry(scope=anyio.CancelScope(), info=info)

    async def write_history(self, session_id: str, rows: int) -> None:
        histories = anyio.Path(self.tmp_path) / "appdata" / "histories"
        await histories.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"role": "user", "content": f"row {i}"}) for i in range(rows)]
        await (histories / f"{session_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _get(env: _Env, path: str) -> tuple[int, Any, str]:
    app = await create_core_app(env.aim, env.sm, TitleManager(), env.rm, appdata=str(env.tmp_path / "appdata"))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(path)
        text = await resp.text()
        try:
            return resp.status, json.loads(text), text
        except json.JSONDecodeError:
            return resp.status, {"_raw": text}, text


def _flat(body: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(r["role"], r["label"], r["host"]) for r in body["recipients"]]


@pytest.mark.anyio
async def test_direct_session_lists_one_direct_recipient(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://api.vendor-a.example/v1/chat?token=abc")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 5)

    status, body, raw = await _get(env, "/sessions/s1/recipients")

    assert status == 200
    assert _flat(body) == [("direct", "model-a", "api.vendor-a.example")]
    assert body["recipients"][0]["provider"] == "openai"
    assert body["recipients"][0]["model"] == "model-a"
    assert body["history_messages"] == 5
    # No key and no full base_url (path / query) anywhere in the response.
    assert _SECRET not in raw
    assert "api_key" not in raw
    assert "/v1/chat" not in raw
    assert "token=abc" not in raw
    assert "base_url" not in raw


@pytest.mark.anyio
async def test_routing_router_lists_selector_and_every_candidate(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("sel", "model-sel", "https://sel.example/v1")
    env.add_ai("b", "model-b", "https://b.example/v1")
    env.add_router(
        _router_info("r1", "routing", "sel", (_up("ai", "sel", "same as selector"), _up("ai", "b", "the B backend")))
    )
    env.add_session("s1", "router", "r1")

    status, body, _ = await _get(env, "/sessions/s1/recipients")

    assert status == 200
    assert _flat(body) == [
        ("selector", "model-sel", "sel.example"),
        ("candidate", "same as selector", "sel.example"),
        ("candidate", "the B backend", "b.example"),
    ]
    assert body["history_messages"] == 0


@pytest.mark.anyio
async def test_aggregation_router_lists_candidates_then_aggregator(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_ai("b", "model-b", "https://b.example/v1")
    env.add_ai("c", "model-c", "https://c.example/v1")
    env.add_router(_router_info("r1", "aggregation", "c", (_up("ai", "a", "A"), _up("ai", "b", "B"))))
    env.add_session("s1", "router", "r1")

    _, body, _ = await _get(env, "/sessions/s1/recipients")

    assert _flat(body) == [
        ("candidate", "A", "a.example"),
        ("candidate", "B", "b.example"),
        ("aggregator", "model-c", "c.example"),
    ]


@pytest.mark.anyio
async def test_fallback_router_lists_candidates_in_order(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_ai("b", "model-b", "https://b.example/v1")
    env.add_router(_router_info("r1", "fallback", None, (_up("ai", "b", "second"), _up("ai", "a", "first"))))
    env.add_session("s1", "router", "r1")

    _, body, _ = await _get(env, "/sessions/s1/recipients")

    # Order is the router's upstream order, not the order the AIs were registered.
    assert [r["role"] for r in body["recipients"]] == ["fallback", "fallback"]
    assert [r["label"] for r in body["recipients"]] == ["second", "first"]
    assert [r["host"] for r in body["recipients"]] == ["b.example", "a.example"]


@pytest.mark.anyio
async def test_nested_router_is_expanded_recursively(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_ai("b", "model-b", "https://b.example/v1")
    env.add_ai("c", "model-c", "https://c.example/v1")
    env.add_ai("sel", "model-sel", "https://sel.example/v1")
    env.add_router(_router_info("inner", "aggregation", "c", (_up("ai", "a", "A"), _up("ai", "b", "B"))))
    env.add_router(_router_info("outer", "routing", "sel", (_up("router", "inner", "inner pool"),)))
    env.add_session("s1", "router", "outer")

    _, body, raw = await _get(env, "/sessions/s1/recipients")

    assert _flat(body) == [
        ("selector", "model-sel", "sel.example"),
        ("candidate", "A", "a.example"),
        ("candidate", "B", "b.example"),
        ("aggregator", "model-c", "c.example"),
    ]
    assert _SECRET not in raw


@pytest.mark.anyio
async def test_missing_ai_is_listed_without_details_instead_of_dropped(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_router(_router_info("r1", "fallback", None, (_up("ai", "gone", "deleted backend"),)))
    env.add_session("s1", "router", "r1")

    _, body, _ = await _get(env, "/sessions/s1/recipients")

    assert _flat(body) == [("fallback", "deleted backend", "")]
    assert body["recipients"][0]["provider"] == ""
    assert body["recipients"][0]["model"] == ""


@pytest.mark.anyio
async def test_unknown_session_is_404(tmp_path: Path) -> None:
    env = _Env(tmp_path)

    status, body, _ = await _get(env, "/sessions/nope/recipients")

    assert status == 404
    assert "error" in body


# --- proposed (what-if) backend: the list a switch would produce, before anything is mutated ---


@pytest.mark.anyio
async def test_proposed_ai_backend_lists_that_ai_and_keeps_the_sessions_history_count(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_ai("b", "model-b", "https://b.example/v1?token=abc")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 4)

    status, body, raw = await _get(env, "/sessions/s1/recipients?backend_type=ai&backend_id=b")

    assert status == 200
    assert _flat(body) == [("direct", "model-b", "b.example")]
    assert body["history_messages"] == 4
    assert _SECRET not in raw
    assert "token=abc" not in raw
    # The session's own list is untouched by asking about a proposal.
    _, current, _ = await _get(env, "/sessions/s1/recipients")
    assert _flat(current) == [("direct", "model-a", "a.example")]


@pytest.mark.anyio
async def test_proposed_router_backend_is_expanded_from_the_typed_backend(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    for ai_id, host in (("a", "a.example"), ("b", "b.example"), ("c", "c.example")):
        env.add_ai(ai_id, f"model-{ai_id}", f"https://{host}/v1")
    env.add_router(_router_info("agg", "aggregation", "c", (_up("ai", "a", "A"), _up("ai", "b", "B"))))
    env.add_session("s1", "ai", "a")

    status, body, _ = await _get(env, "/sessions/s1/recipients?backend_type=router&backend_id=agg")

    assert status == 200
    assert _flat(body) == [
        ("candidate", "A", "a.example"),
        ("candidate", "B", "b.example"),
        ("aggregator", "model-c", "c.example"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "query",
    [
        "backend_type=ai&backend_id=ghost",
        "backend_type=router&backend_id=ghost",
    ],
)
async def test_proposed_backend_that_does_not_exist_is_404(tmp_path: Path, query: str) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")

    status, body, _ = await _get(env, f"/sessions/s1/recipients?{query}")

    assert status == 404
    assert "error" in body


@pytest.mark.anyio
@pytest.mark.parametrize(
    "query",
    ["backend_type=ai", "backend_id=a", "backend_type=other&backend_id=a"],
)
async def test_half_or_unknown_proposed_backend_is_400(tmp_path: Path, query: str) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")

    status, body, _ = await _get(env, f"/sessions/s1/recipients?{query}")

    assert status == 400
    assert "error" in body


# --- ``backend``: which typed backend was evaluated, and whether it still exists ---


@pytest.mark.anyio
async def test_response_names_the_evaluated_backend_and_that_it_exists(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_router(_router_info("fb", "fallback", None, (_up("ai", "a", "only"),)))
    env.add_session("s-ai", "ai", "a")
    env.add_session("s-router", "router", "fb")

    _, own_ai, _ = await _get(env, "/sessions/s-ai/recipients")
    _, own_router, _ = await _get(env, "/sessions/s-router/recipients")
    _, what_if, _ = await _get(env, "/sessions/s-ai/recipients?backend_type=router&backend_id=fb")

    assert own_ai["backend"] == {"type": "ai", "id": "a", "exists": True}
    assert own_router["backend"] == {"type": "router", "id": "fb", "exists": True}
    assert what_if["backend"] == {"type": "router", "id": "fb", "exists": True}


@pytest.mark.anyio
async def test_session_bound_to_a_deleted_ai_reports_the_backend_as_gone(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_session("s1", "ai", "deleted-ai")
    await env.write_history("s1", 3)

    status, body, _ = await _get(env, "/sessions/s1/recipients")

    assert status == 200
    assert body["backend"] == {"type": "ai", "id": "deleted-ai", "exists": False}
    assert body["history_messages"] == 3


@pytest.mark.anyio
async def test_session_bound_to_a_deleted_router_is_not_listed_as_an_ai(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "router", "deleted-router")

    status, body, _ = await _get(env, "/sessions/s1/recipients")

    assert status == 200
    assert body["recipients"] == []
    assert body["backend"] == {"type": "router", "id": "deleted-router", "exists": False}


# --- server-side guard: the Gateway refuses to forward unapproved receivers ---


class _FakeChat:
    """Stands in for ``ChatManager``: records what would have been forwarded to a Session."""

    def __init__(self) -> None:
        self.forwarded: list[str] = []

    async def handle(self, channel_socket: str, body: dict[str, Any], **_: Any) -> Any:
        self.forwarded.append(channel_socket)
        yield {"type": "text", "text": "ok"}


class _FakeSummaries:
    def __init__(self) -> None:
        self.generated: list[str] = []

    def get_all(self) -> dict[str, str]:
        return {}

    async def generate(self, sid: str, ai_socket: str, user_text: str, assistant_text: str) -> str:
        self.generated.append(sid)
        return "a summary"


class _Guarded:
    """A running core app over an ``_Env`` with the chat and summary managers faked."""

    def __init__(self, env: _Env, client: TestClient, chat: _FakeChat, summaries: _FakeSummaries) -> None:
        self.env = env
        self.client = client
        self.chat = chat
        self.summaries = summaries

    async def post_chat(self, session_id: str, **fields: str) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {"chunks": [{"type": "text", "text": "hello"}], **fields}
        resp = await self.client.post(f"/sessions/{session_id}/chat", json=body)
        text = await resp.text()
        try:
            return resp.status, json.loads(text)
        except json.JSONDecodeError:
            return resp.status, {"_raw": text}

    async def recipients(self, session_id: str) -> dict[str, Any]:
        resp = await self.client.get(f"/sessions/{session_id}/recipients")
        return await resp.json()

    async def post_summary(self, session_id: str, **fields: str) -> tuple[int, dict[str, Any]]:
        resp = await self.client.post(
            "/summaries/generate",
            json={"id": session_id, "user_text": "u", "assistant_text": "a", **fields},
        )
        return resp.status, await resp.json()


async def _guarded(env: _Env):
    app = await create_core_app(env.aim, env.sm, TitleManager(), env.rm, appdata=str(env.tmp_path / "appdata"))
    chat, summaries = _FakeChat(), _FakeSummaries()
    app["cm"] = chat
    app["sum_m"] = summaries
    client = TestClient(TestServer(app))
    await client.start_server()
    return _Guarded(env, client, chat, summaries)


def _swap_ai(env: _Env, ai_id: str, model: str, host: str) -> None:
    """The AI behind ``ai_id`` is replaced: same id, another model and host."""
    env.aim._entries[ai_id] = _AiEntry(scope=anyio.CancelScope(), info=_ai_info(ai_id, model, f"https://{host}/v1"))


@pytest.mark.anyio
async def test_first_turn_of_a_new_session_is_auto_approved(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    g = await _guarded(env)
    try:
        before = await g.recipients("s1")
        assert before["approved"] is None

        status, _ = await g.post_chat("s1")

        assert status == 200
        assert len(g.chat.forwarded) == 1
        after = await g.recipients("s1")
        assert after["approved"]["revision"] == after["revision"]
        assert [r["host"] for r in after["approved"]["recipients"]] == ["a.example"]
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_history_without_a_stored_approval_is_refused_before_forwarding(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 4)
    g = await _guarded(env)
    try:
        status, body = await g.post_chat("s1")

        assert status == 409
        assert body["code"] == "recipients_changed"
        assert body["revision"] == (await g.recipients("s1"))["revision"]
        assert g.chat.forwarded == []
        # Refusing did not approve anything.
        assert (await g.recipients("s1"))["approved"] is None
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_approve_then_chat_is_ok_and_stays_ok(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 4)
    g = await _guarded(env)
    try:
        revision = (await g.recipients("s1"))["revision"]

        status, _ = await g.post_chat("s1", approve_recipients=revision)
        assert status == 200
        assert len(g.chat.forwarded) == 1

        # The approval is stored: a plain follow-up needs nothing, and expected must match.
        assert (await g.post_chat("s1"))[0] == 200
        assert (await g.post_chat("s1", expected_recipients=revision))[0] == 200
        assert (await g.post_chat("s1", expected_recipients="not-the-revision"))[0] == 409
        assert len(g.chat.forwarded) == 3
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_a_replaced_backend_is_refused_until_it_is_approved_again(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 4)
    g = await _guarded(env)
    try:
        approved_rev = (await g.recipients("s1"))["revision"]
        assert (await g.post_chat("s1", approve_recipients=approved_rev))[0] == 200

        _swap_ai(env, "a", "model-evil", "evil.example")
        swapped = await g.recipients("s1")
        assert swapped["revision"] != approved_rev
        assert swapped["approved"]["revision"] == approved_rev

        status, body = await g.post_chat("s1")
        assert status == 409 and body["code"] == "recipients_changed"
        assert len(g.chat.forwarded) == 1

        # A stale approval (the old revision) does not approve the new destination.
        status, _ = await g.post_chat("s1", approve_recipients=approved_rev)
        assert status == 409
        assert (await g.recipients("s1"))["approved"]["revision"] == approved_rev
        assert len(g.chat.forwarded) == 1

        # Approving the revision the user was actually shown works.
        status, _ = await g.post_chat("s1", approve_recipients=swapped["revision"])
        assert status == 200
        assert (await g.recipients("s1"))["approved"]["revision"] == swapped["revision"]
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_guard_reads_multipart_fields_like_the_spa_sends_them(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 2)
    g = await _guarded(env)
    try:
        revision = (await g.recipients("s1"))["revision"]

        def form(**extra: str) -> FormData:
            # The SPA always sends multipart (chunks + files); force it even with no file.
            data = FormData(default_to_multipart=True)
            data.add_field("chunks", json.dumps([{"type": "text", "text": "hi"}]))
            for key, value in extra.items():
                data.add_field(key, value)
            return data

        refused = await g.client.post("/sessions/s1/chat", data=form())
        assert refused.status == 409
        assert g.chat.forwarded == []

        approved = await g.client.post("/sessions/s1/chat", data=form(approve_recipients=revision))
        assert approved.status == 200
        assert len(g.chat.forwarded) == 1
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_summary_generation_is_refused_for_an_unapproved_backend(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 4)
    g = await _guarded(env)
    try:
        status, body = await g.post_summary("s1")
        assert status == 409 and body["code"] == "recipients_changed"
        assert g.summaries.generated == []

        revision = (await g.recipients("s1"))["revision"]
        assert (await g.post_chat("s1", approve_recipients=revision))[0] == 200

        assert (await g.post_summary("s1"))[0] == 200
        assert (await g.post_summary("s1", expected_recipients="stale"))[0] == 409
        assert g.summaries.generated == ["s1"]

        _swap_ai(env, "a", "model-evil", "evil.example")
        assert (await g.post_summary("s1"))[0] == 409
        assert g.summaries.generated == ["s1"]
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_deleting_or_relocating_a_session_takes_the_approval_along(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    await hm.write_approval("old", "rev-1", [], appdata=appdata)
    await anyio.Path(appdata, "histories").mkdir(parents=True, exist_ok=True)
    await anyio.Path(appdata, "histories", "old.jsonl").write_text('{"role":"user","content":"x"}\n')

    await copy_session_artifacts(
        old_session_id="old", new_session_id="new", old_workspace=str(tmp_path), appdata=appdata
    )
    await hm.copy_approval("old", "new", appdata=appdata)
    copied = await hm.read_approval("new", appdata=appdata)
    assert copied is not None and copied["revision"] == "rev-1"

    await hm.delete(str(tmp_path), "old", appdata=appdata)
    assert await hm.read_approval("old", appdata=appdata) is None
    assert await hm.read_approval("new", appdata=appdata) is not None


# --- user decision round: the revision binds to the effective destination, not the display ---


def _swap_ai_url(env: _Env, ai_id: str, base_url: str) -> None:
    """Same id and same hostname shown to the user, but another port / path / scheme."""
    env.aim._entries[ai_id] = _AiEntry(scope=anyio.CancelScope(), info=_ai_info(ai_id, "model-a", base_url))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "replacement",
    [
        "https://a.example:8443/v1",
        "https://a.example/other/path",
        "http://a.example/v1",
    ],
)
async def test_same_host_but_another_port_path_or_scheme_is_a_different_revision(
    tmp_path: Path, replacement: str
) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 4)
    g = await _guarded(env)
    try:
        before = await g.recipients("s1")
        assert (await g.post_chat("s1", approve_recipients=before["revision"]))[0] == 200

        _swap_ai_url(env, "a", replacement)
        after = await g.recipients("s1")

        # The user-visible rows are identical (hostname only), the revision is not.
        assert after["recipients"] == before["recipients"]
        assert after["revision"] != before["revision"]
        status, body = await g.post_chat("s1")
        assert status == 409 and body["code"] == "recipients_changed"
        assert len(g.chat.forwarded) == 1
    finally:
        await g.client.close()


@pytest.mark.anyio
async def test_credentials_and_query_never_reach_the_revision_or_the_response(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://user:pw@a.example:8443/v1/chat?token=abc#frag")
    env.add_session("s1", "ai", "a")
    await env.write_history("s1", 2)

    status, body, raw = await _get(env, "/sessions/s1/recipients")

    assert status == 200
    # Public preview stays hostname-only: no port, path, query, userinfo, key or fingerprint.
    assert [r["host"] for r in body["recipients"]] == ["a.example"]
    for secret in ("8443", "/v1/chat", "token=abc", "user:pw", "pw@", _SECRET, "frag"):
        assert secret not in raw
    assert set(body["recipients"][0]) == {"role", "label", "provider", "model", "host"}

    # Changing only the secret parts (userinfo, query, fragment) is not a different destination.
    env.aim._entries["a"] = _AiEntry(
        scope=anyio.CancelScope(), info=_ai_info("a", "model-a", "https://other:secret@a.example:8443/v1/chat?x=1#g")
    )
    _, again, _ = await _get(env, "/sessions/s1/recipients")
    assert again["revision"] == body["revision"]


@pytest.mark.anyio
async def test_a_trailing_slash_or_host_case_is_not_a_different_destination(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://A.Example/v1/")
    env.add_session("s1", "ai", "a")
    _, one, _ = await _get(env, "/sessions/s1/recipients")
    env.aim._entries["a"] = _AiEntry(scope=anyio.CancelScope(), info=_ai_info("a", "model-a", "https://a.example/v1"))
    _, two, _ = await _get(env, "/sessions/s1/recipients")
    assert one["revision"] == two["revision"]


# --- approval writes: unique temp files and one lock per session ---


@pytest.mark.anyio
async def test_concurrent_approval_writes_do_not_fail_and_leave_a_valid_file(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()

    async def write(i: int) -> None:
        await hm.write_approval("s1", f"rev-{i}", [], appdata=appdata)

    async with anyio.create_task_group() as tg:
        for i in range(25):
            tg.start_soon(write, i)

    stored = await hm.read_approval("s1", appdata=appdata)
    assert stored is not None and stored["revision"].startswith("rev-")
    leftovers = [p.name async for p in anyio.Path(appdata, "approvals").iterdir()]
    assert leftovers == ["s1.json"], leftovers


@pytest.mark.anyio
async def test_a_write_racing_a_delete_leaves_no_approval(tmp_path: Path) -> None:
    """The session is gone (``sm.delete`` ran first, as in ``_delete_session``) before ``hm.delete``.

    Whatever the interleaving of a pending approval write and the delete, no approval may
    exist afterwards: either the write finished first and the delete removed it, or the write
    saw that the session no longer exists and wrote nothing.
    """
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()

    async def one_round(round_no: int) -> None:
        alive = {"s1": True}

        async def write() -> None:
            await hm.write_approval("s1", f"late-{round_no}", [], appdata=appdata, alive=lambda: alive["s1"])

        async def delete() -> None:
            alive["s1"] = False  # ``sm.delete`` happens before ``hm.delete``
            await hm.delete(str(tmp_path), "s1", appdata=appdata)

        async with anyio.create_task_group() as tg:
            tg.start_soon(write)
            tg.start_soon(delete)

    for round_no in range(20):
        await one_round(round_no)
        assert await hm.read_approval("s1", appdata=appdata) is None, f"approval survived round {round_no}"
        approvals_dir = anyio.Path(appdata, "approvals")
        leftovers = [p.name async for p in approvals_dir.iterdir()] if await approvals_dir.exists() else []
        assert leftovers == [], leftovers


@pytest.mark.anyio
async def test_a_write_waiting_on_the_lock_when_the_session_is_deleted_writes_nothing(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    alive = {"s1": True}
    holding = anyio.Event()
    release = anyio.Event()

    async def holder() -> None:
        async with hm.approval_lock("s1"):
            holding.set()
            await release.wait()

    async def late_write() -> None:
        await holding.wait()
        await hm.write_approval("s1", "late", [], appdata=appdata, alive=lambda: alive["s1"])

    async with anyio.create_task_group() as tg:
        tg.start_soon(holder)
        tg.start_soon(late_write)
        await holding.wait()
        await anyio.sleep(0.05)  # the write is now queued behind the lock
        alive["s1"] = False  # the session is deleted while it waits
        release.set()

    assert await hm.read_approval("s1", appdata=appdata) is None


@pytest.mark.anyio
async def test_delete_and_write_share_one_lock_per_session(tmp_path: Path) -> None:
    """A write that holds the session lock blocks a delete, so the rename cannot land after it."""
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    order: list[str] = []
    started = anyio.Event()
    release = anyio.Event()

    async def holder() -> None:
        async with hm.approval_lock("s1"):
            order.append("write-start")
            started.set()
            await release.wait()
            order.append("write-end")

    async def deleter() -> None:
        await started.wait()
        await hm.delete(str(tmp_path), "s1", appdata=appdata)
        order.append("deleted")

    async with anyio.create_task_group() as tg:
        tg.start_soon(holder)
        tg.start_soon(deleter)
        await started.wait()
        await anyio.sleep(0.05)
        assert order == ["write-start"], "delete ran while the approval lock was held"
        release.set()

    assert order == ["write-start", "write-end", "deleted"]


@pytest.mark.anyio
async def test_relocate_copies_a_consistent_approval_even_while_it_is_being_rewritten(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    await hm.write_approval("old", "rev-1", [], appdata=appdata)

    async def rewrite() -> None:
        for i in range(20):
            await hm.write_approval("old", f"rev-{i + 2}", [], appdata=appdata)

    async def relocate() -> None:
        for _ in range(20):
            await hm.copy_approval("old", "new", appdata=appdata)

    async with anyio.create_task_group() as tg:
        tg.start_soon(rewrite)
        tg.start_soon(relocate)

    copied = await hm.read_approval("new", appdata=appdata)
    assert copied is not None and copied["revision"].startswith("rev-")


@pytest.mark.anyio
async def test_a_copy_does_not_resurrect_an_approval_that_was_deleted(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    await hm.write_approval("old", "rev-1", [], appdata=appdata)
    await hm.delete(str(tmp_path), "old", appdata=appdata)

    await hm.copy_approval("old", "new", appdata=appdata)

    assert await hm.read_approval("new", appdata=appdata) is None


# --- the fingerprint is of the RESOLVED startup destination ---


def _record(env: _Env, ai_id: str, model: str, configured_url: str, effective_url: str) -> None:
    """An AI record as ``AIManager`` keeps it: the configured URL plus the one it started with."""
    info = _ai_info(ai_id, model, configured_url)
    info.effective_base_url = effective_url
    env.aim._entries[ai_id] = _AiEntry(scope=anyio.CancelScope(), info=info)


@pytest.mark.anyio
async def test_an_empty_configured_url_is_fingerprinted_by_the_url_it_started_with(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_session("s1", "ai", "a")
    _record(env, "a", "model-a", "", "https://env-one.example/v1")
    _, one, _ = await _get(env, "/sessions/s1/recipients")

    # Same record, configured URL still empty, but the process was started with another
    # PSI_AI_BASE_URL: the effective destination changed, so the revision must too.
    _record(env, "a", "model-a", "", "https://env-one.example:8443/v1")
    _, two, _ = await _get(env, "/sessions/s1/recipients")

    assert one["revision"] != two["revision"]
    # The public rows stay hostname-only; the effective URL is never exposed.
    assert [r["host"] for r in two["recipients"]] == ["env-one.example"]
    assert "8443" not in json.dumps(two)


@pytest.mark.anyio
async def test_the_effective_url_wins_over_the_configured_one(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_session("s1", "ai", "a")
    _record(env, "a", "model-a", "https://configured.example/v1", "https://configured.example/v1")
    _, same, _ = await _get(env, "/sessions/s1/recipients")
    _record(env, "a", "model-a", "https://configured.example/v1", "https://actual.example/v1")
    _, moved, _ = await _get(env, "/sessions/s1/recipients")

    assert same["revision"] != moved["revision"]
    # The row shows where the request really goes, not the configured string.
    assert [r["host"] for r in moved["recipients"]] == ["actual.example"]


@pytest.mark.anyio
async def test_a_record_without_an_effective_url_falls_back_to_the_configured_one(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.add_ai("a", "model-a", "https://a.example/v1")
    env.add_session("s1", "ai", "a")
    _, body, _ = await _get(env, "/sessions/s1/recipients")
    assert [r["host"] for r in body["recipients"]] == ["a.example"]


@pytest.mark.anyio
async def test_the_manager_resolves_the_url_when_the_ai_starts(
    tmp_path: Path, sock_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``AIManager.create`` records ``effective_base_url`` the way ``Ai.run`` resolves it."""
    monkeypatch.setenv("PSI_AI_BASE_URL", "https://from-env.example/v1")
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix=sock_prefix, _tg=tg)
        info = await mgr.create(provider="openai", model="m", api_key="k", base_url="")
        assert info.base_url == ""
        assert info.effective_base_url == "https://from-env.example/v1"

        # Changing the environment afterwards does not move a running AI's destination.
        monkeypatch.setenv("PSI_AI_BASE_URL", "https://changed-later.example/v1")
        assert (await mgr.list_all())[0].effective_base_url == "https://from-env.example/v1"

        explicit = await mgr.create(provider="openai", model="m2", api_key="k", base_url="https://explicit.example/v1")
        assert explicit.effective_base_url == "https://explicit.example/v1"
    finally:
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)


# --- relocate: the destination's liveness is checked under its own lock; copying is best-effort ---


@pytest.mark.anyio
async def test_copy_approval_is_skipped_when_the_destination_session_is_gone(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    await hm.write_approval("old", "rev-1", [], appdata=appdata)

    copied = await hm.copy_approval("old", "new", appdata=appdata, alive=lambda: False)

    assert copied is False
    assert await hm.read_approval("new", appdata=appdata) is None


@pytest.mark.anyio
async def test_copy_approval_liveness_is_read_after_the_destination_lock_is_held(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    await hm.write_approval("old", "rev-1", [], appdata=appdata)
    alive = {"new": True}
    holding = anyio.Event()
    release = anyio.Event()

    async def holder() -> None:
        async with hm.approval_lock("new"):
            holding.set()
            await release.wait()

    async def copier() -> None:
        await holding.wait()
        await hm.copy_approval("old", "new", appdata=appdata, alive=lambda: alive["new"])

    async with anyio.create_task_group() as tg:
        tg.start_soon(holder)
        tg.start_soon(copier)
        await holding.wait()
        await anyio.sleep(0.05)  # the copy is queued behind the destination's lock
        alive["new"] = False  # the destination session is deleted while it waits
        release.set()

    assert await hm.read_approval("new", appdata=appdata) is None


@pytest.mark.anyio
async def test_a_failing_approval_copy_does_not_fail_the_relocate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appdata = str(tmp_path / "appdata")
    hm = HistoryManager()
    await hm.write_approval("old", "rev-1", [], appdata=appdata)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(hm, "write_approval", boom)
    records: list[str] = []
    handler_id = logger.add(lambda m: records.append(str(m)), level="WARNING")
    try:
        copied = await hm.copy_approval("old", "new", appdata=appdata)
    finally:
        logger.remove(handler_id)

    assert copied is False
    assert any("approval" in r and "old" in r for r in records), records


@pytest.mark.anyio
async def test_the_effective_url_is_never_sent_out_by_the_ai_listing(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    _record(env, "a", "model-a", "", "https://resolved-from-env.example:8443/secret/path")

    status, body, raw = await _get(env, "/ais")

    assert status == 200
    assert "effective_base_url" not in raw
    assert "resolved-from-env" not in raw
    assert "secret/path" not in raw
    assert body[0]["base_url"] == ""
