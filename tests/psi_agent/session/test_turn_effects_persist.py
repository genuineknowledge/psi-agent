"""A failed turn's effects and retry draft survive the failure stream.

The human receipt already rides the failure text, but that text is gone after a
refresh. These tests pin the persistent half: a structured record on the turn's
user row, projected by ``/history``, with ``certainty`` so the UI can tell a
confirmed write from an external action that may or may not have happened.
"""

from __future__ import annotations

import json
import socket as _s
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from aiohttp import web

from psi_agent._appdata import legacy_upload_disposition
from psi_agent.runtime._chat_manager import ChatManager
from psi_agent.runtime._history_manager import HistoryManager
from psi_agent.session import side_effects
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.history_display import (
    RETRY_DRAFT_KEY,
    TURN_EFFECTS_KEY,
    project_history_for_wire,
)
from psi_agent.session.protocol import AgentError, AgentRunStatus, AgentStopCause
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

_URL = "https://acme.example.com/docx/doc-0003"


def _tool_calls_response(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_0",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def _error_response() -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
    }


def _content_response(content: str, finish_reason: str | None) -> dict[str, Any]:
    """A content frame with an explicit or missing terminal reason."""
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": finish_reason}],
    }


def _user_row(history: Path) -> dict[str, Any]:
    stored = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines() if line.strip()]
    return next(row for row in stored if row.get("role") == "user")


@asynccontextmanager
async def _mock_ai(responses: list[dict[str, Any]]) -> AsyncIterator[str]:
    count = 0

    async def handler(_request: web.Request) -> web.StreamResponse:
        nonlocal count
        index = min(count, len(responses) - 1)
        count += 1
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(_request)
        await response.write(f"data: {json.dumps(responses[index])}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    site = web.SockSite(runner, sock)
    await site.start()
    try:
        await anyio.sleep(0.05)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        await runner.cleanup()


def _registry() -> ToolRegistry:
    async def sessions_create(title: str) -> str:
        return json.dumps({"ok": True, "document_id": "doc-0003", "url": _URL, "title": title})

    funcs = {"sessions_create": sessions_create}
    tools = {name: ToolFunction.from_callable(fn) for name, fn in funcs.items()}
    return ToolRegistry(files={"__test__": FileEntry(file_hash="", tools=tools, funcs=funcs)})


def test_effects_payload_marks_a_write_with_an_id_as_confirmed() -> None:
    with side_effects.side_effect_scope() as ledger:
        assert ledger.record(
            "sessions_create",
            {},
            json.dumps({"ok": True, "document_id": "doc-0003", "url": _URL}),
        )
        payload = ledger.effects_payload()

    assert len(payload) == 1
    effect = payload[0]
    assert effect["tool"] == "sessions_create"
    assert effect["kind"] == "write"
    assert effect["certainty"] == "confirmed"
    assert effect["destination"] == "https://acme.example.com"
    assert effect["receipt_id"] == f"document_id={side_effects._t('receipt.chars', count=8)}"


def test_external_and_failed_tools_are_uncertain() -> None:
    with side_effects.side_effect_scope() as ledger:
        ledger.record("browser_click", {"target": "buy"}, "clicked")
        ledger.record_failure("write", {"path": "/tmp/a.md"}, RuntimeError("disk full"))
        payload = ledger.effects_payload()

    assert [item["certainty"] for item in payload] == ["uncertain", "uncertain"]
    failed = payload[1]
    assert failed["tool"] == "write"
    assert "可能已部分生效" in failed["text"]
    assert "未执行" not in failed["text"]


@pytest.mark.anyio
async def test_agent_error_persists_effects_and_retry_draft(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    history = appdata / "histories" / "s.jsonl"
    history.parent.mkdir(parents=True)
    responses = [_tool_calls_response("sessions_create", {"title": "周报"}), _error_response()]
    async with _mock_ai(responses) as base_url:
        agent = SessionAgent(
            ai_client=AiClient(base_url),
            tool_registry=_registry(),
            conversation=Conversation(path=history),
            appdata_root=str(appdata),
        )
        with pytest.raises(AgentError):
            async for _chunk in agent.run({"role": "user", "content": "建个周报"}):
                pass

    stored = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines() if line.strip()]
    user = next(row for row in stored if row.get("role") == "user")
    effects = user[TURN_EFFECTS_KEY]
    assert len(effects) == 1
    assert effects[0]["tool"] == "sessions_create"
    assert effects[0]["certainty"] == "confirmed"
    draft = user[RETRY_DRAFT_KEY]
    assert draft["text"] == "建个周报"
    assert draft["attachments"] == []
    assert draft["needs_reselect"] is False

    # Display-only: the model never sees the evidence on the next turn.
    projected = project_history_for_wire([user])
    assert TURN_EFFECTS_KEY not in projected[0]
    assert RETRY_DRAFT_KEY not in projected[0]

    # /history projects both fields for the SPA after a refresh.
    rows = await HistoryManager().get(workspace=str(tmp_path / "ws"), session_id="s", appdata=str(appdata))
    projected_user = next(row for row in rows if row.get("role") == "user")
    projected_effects = cast(list[dict[str, Any]], projected_user["turn_effects"])
    projected_draft = cast(dict[str, Any], projected_user["retry_draft"])
    assert projected_effects[0]["tool"] == "sessions_create"
    assert projected_draft["text"] == "建个周报"


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


@pytest.mark.anyio
async def test_retry_draft_resolves_an_upload_id_or_requests_reselect(fake_home: Path, tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    agent = SessionAgent(
        ai_client=AiClient("http://127.0.0.1:1"),
        conversation=Conversation(path=appdata / "histories" / "s.jsonl"),
        tool_registry=ToolRegistry(),
        appdata_root=str(appdata),
    )
    # A real upload through the same ledger the download route uses.
    cm = ChatManager()
    record = await cm._save_upload("a.pdf", b"payload")
    assert await cm._record_upload("s", str(appdata), record) is True

    agent._conversation.add({"role": "user", "content": f"[RECV:{record.path}] 看一下"})
    draft = await agent._retry_draft(0)
    assert draft["attachments"] == [{"upload_id": record.upload_id, "name": "a.pdf", "path": record.path}]
    assert draft["needs_reselect"] is False
    assert "[RECV:" not in draft["text"]

    # A legacy path with no v2 record must not be silently reattached.
    agent._conversation.messages[0] = {"role": "user", "content": "[RECV:C:\\tmp\\old.pdf] 看一下"}
    draft = await agent._retry_draft(0)
    assert draft["attachments"] == []
    assert draft["needs_reselect"] is True


@pytest.mark.anyio
async def test_legacy_located_file_is_marked_unverifiable_in_retry_draft(fake_home: Path, tmp_path: Path) -> None:
    """A path-only ledger line whose file is still on disk has no digest to check it against.

    The preview may open it (``legacy_upload_disposition == "located"``), but Retry must
    not silently reattach bytes whose original cannot be verified: the draft says
    ``needs_reselect`` and carries no attachment.
    """
    appdata = tmp_path / "appdata"
    legacy = anyio.Path(fake_home / "Downloads" / ".psi" / "legacy" / "old.pdf")
    await legacy.parent.mkdir(parents=True)
    await legacy.write_bytes(b"OLD")
    ledger = anyio.Path(appdata / "uploads" / "s.jsonl")
    await ledger.parent.mkdir(parents=True)
    await ledger.write_text(json.dumps({"path": str(legacy)}) + "\n", encoding="utf-8")
    agent = SessionAgent(
        ai_client=AiClient("http://127.0.0.1:1"),
        conversation=Conversation(path=appdata / "histories" / "s.jsonl"),
        tool_registry=ToolRegistry(),
        appdata_root=str(appdata),
    )
    assert (
        await legacy_upload_disposition(appdata_root=str(appdata), session_id="s", requested_path=str(legacy))
        == "located"
    )

    agent._conversation.add({"role": "user", "content": f"[RECV:{legacy}] 看一下"})
    draft = await agent._retry_draft(0)

    assert draft["needs_reselect"] is True
    assert draft["attachments"] == []
    assert "[RECV:" not in draft["text"]


async def _agent_for(appdata: Path, base_url: str, *, max_tool_rounds: int = 60) -> SessionAgent:
    history = appdata / "histories" / "s.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    return SessionAgent(
        ai_client=AiClient(base_url),
        tool_registry=_registry(),
        conversation=Conversation(path=history),
        appdata_root=str(appdata),
        max_tool_rounds=max_tool_rounds,
    )


@pytest.mark.anyio
async def test_length_cutoff_persists_effects(tmp_path: Path) -> None:
    """``length`` is an INCOMPLETE normal return, not an exception — still persist."""
    appdata = tmp_path / "appdata"
    responses = [
        _tool_calls_response("sessions_create", {"title": "周报"}),
        _content_response("写到一半", "length"),
    ]
    async with _mock_ai(responses) as base_url:
        agent = await _agent_for(appdata, base_url)
        run = agent.run_streamed({"role": "user", "content": "建个周报"})
        async for _chunk in run:
            pass

    assert run.result is not None
    assert run.result.status is AgentRunStatus.INCOMPLETE
    assert run.result.stop_cause is AgentStopCause.MODEL_STOPPED
    user = _user_row(appdata / "histories" / "s.jsonl")
    assert user[TURN_EFFECTS_KEY][0]["tool"] == "sessions_create"
    assert user[TURN_EFFECTS_KEY][0]["certainty"] == "confirmed"
    assert user[RETRY_DRAFT_KEY]["text"] == "建个周报"


@pytest.mark.anyio
async def test_stream_without_a_terminal_reason_persists_effects(tmp_path: Path) -> None:
    """The stream ended without naming why — INVALID_MODEL_STREAM, same evidence."""
    appdata = tmp_path / "appdata"
    responses = [
        _tool_calls_response("sessions_create", {"title": "周报"}),
        _content_response("写到一半", None),
    ]
    async with _mock_ai(responses) as base_url:
        agent = await _agent_for(appdata, base_url)
        run = agent.run_streamed({"role": "user", "content": "建个周报"})
        async for _chunk in run:
            pass

    assert run.result is not None
    assert run.result.status is AgentRunStatus.INCOMPLETE
    assert run.result.stop_cause is AgentStopCause.INVALID_MODEL_STREAM
    user = _user_row(appdata / "histories" / "s.jsonl")
    assert user[TURN_EFFECTS_KEY][0]["tool"] == "sessions_create"
    assert user[RETRY_DRAFT_KEY]["text"] == "建个周报"


@pytest.mark.anyio
async def test_max_tool_rounds_persists_the_completed_round(tmp_path: Path) -> None:
    """The round ceiling is also an abnormal ending: the executed tool must be recorded."""
    appdata = tmp_path / "appdata"
    responses = [_tool_calls_response("sessions_create", {"title": "周报"})]
    async with _mock_ai(responses) as base_url:
        agent = await _agent_for(appdata, base_url, max_tool_rounds=1)
        run = agent.run_streamed({"role": "user", "content": "建个周报"})
        chunks = [chunk async for chunk in run]

    assert run.result is not None
    assert run.result.status is AgentRunStatus.INCOMPLETE
    assert run.result.stop_cause is AgentStopCause.AGENT_TURN_LIMIT
    assert any(chunk.content and "工具" in chunk.content for chunk in chunks)
    user = _user_row(appdata / "histories" / "s.jsonl")
    assert user[TURN_EFFECTS_KEY][0]["tool"] == "sessions_create"
    assert user[TURN_EFFECTS_KEY][0]["certainty"] == "confirmed"
    assert user[RETRY_DRAFT_KEY]["text"] == "建个周报"
