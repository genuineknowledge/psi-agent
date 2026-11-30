"""The side-effect receipt when a turn ends abnormally: reported, never rolled back.

A turn can fail after write tools already ran, and those writes stay. The user needs to know which.

- Write tools ran, then the turn raised: the failure text (``AgentError.message``) lists the objects
  changed and how to undo them by hand, and the ledger does not enter the persisted history.
- A failed turn with only read tools adds nothing; the receipt is not a fixed tail on every failure.
- A successful turn adds nothing.

The tool names are kernel-classified ones (``sessions_create``, ``memory_add``, ``read_document``).
A name registered only in a pack's ``SIDE_EFFECTS.txt`` would be ``UNKNOWN`` in a tree without that
pack, and the receipt would fall back to the unregistered-tool text.
"""

from __future__ import annotations

import json
import socket as _s
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web

from psi_agent import _turn_receipt
from psi_agent.session import side_effects
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.protocol import AgentError
from psi_agent.session.tool_registry import FileEntry, ToolFunction, ToolRegistry

_DOC_URL = "https://acme.example.com/docx/doc-0001"
_SHEET_URL = "https://acme.example.com/sheets/sheet-0001"


def _tool_calls_response(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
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
                            "index": index,
                            "id": f"call_{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                        }
                        for index, (name, args) in enumerate(calls)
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


def _stop_response(content: str) -> dict[str, Any]:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
    }


@asynccontextmanager
async def _mock_ai(responses: list[dict[str, Any]]) -> AsyncIterator[str]:
    """Replay responses by request number; returns the base URL."""
    request_count = 0

    async def handler(_request: web.Request) -> web.StreamResponse:
        nonlocal request_count
        index = min(request_count, len(responses) - 1)
        request_count += 1
        response = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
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
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()
    try:
        await anyio.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def _registry(*, with_writes: bool) -> tuple[ToolRegistry, dict[str, int]]:
    calls = {"doc": 0, "sheet": 0, "read": 0}

    async def sessions_create(title: str) -> str:
        calls["doc"] += 1
        return json.dumps({"ok": True, "document_id": "doc-0001", "url": _DOC_URL})

    async def memory_add(token: str, range: str) -> str:
        calls["sheet"] += 1
        return json.dumps({"ok": True, "sheet_id": token, "updated_range": range, "url": _SHEET_URL})

    async def read_document(token: str) -> str:
        calls["read"] += 1
        return json.dumps({"ok": True, "content": "读到的正文"})

    funcs: dict[str, Any] = {"read_document": read_document}
    if with_writes:
        funcs |= {"sessions_create": sessions_create, "memory_add": memory_add}
    tools = {name: ToolFunction.from_callable(fn) for name, fn in funcs.items()}
    return ToolRegistry(files={"__test__": FileEntry(file_hash="", tools=tools, funcs=funcs)}), calls


def _agent(base_url: str, registry: ToolRegistry, tmp_path: Path) -> SessionAgent:
    history_path = tmp_path / "histories" / "s.jsonl"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    return SessionAgent(
        ai_client=AiClient(base_url),
        tool_registry=registry,
        conversation=Conversation(path=history_path),
    )


async def _run_expect_error(agent: SessionAgent) -> AgentError:
    with pytest.raises(AgentError) as exc_info:
        async for _ in agent.run({"role": "user", "content": "建个周报并更新表"}):
            pass
    return exc_info.value


async def test_two_write_tools_then_error_produce_the_receipt(tmp_path: Path) -> None:
    """Two write tools succeed, then the turn raises: the receipt names both objects and how to undo them."""
    registry, calls = _registry(with_writes=True)
    responses = [
        _tool_calls_response(
            ("sessions_create", {"title": "周报"}),
            ("memory_add", {"token": "sheet-0001", "range": "A1:B2"}),
        ),
        _error_response(),
    ]
    async with _mock_ai(responses) as base_url:
        agent = _agent(base_url, registry, tmp_path)
        error = await _run_expect_error(agent)

    message = error.message
    assert _turn_receipt.RECEIPT_HEADING in message, f"失败话术里没有回执: {message!r}"
    # The original failure text is still there, with the receipt after it.
    assert message.index("Unknown AI error") < message.index(_turn_receipt.RECEIPT_HEADING)
    assert "创建会话 https://acme.example.com" in message, message
    assert "写入记忆 https://acme.example.com" in message, message
    assert "/docx/" not in message and "周报" not in message, "only the host of a link is shown"
    assert "需要撤销请:" in message
    assert "未自动回滚" in message
    assert calls == {"doc": 1, "sheet": 1, "read": 0}

    # The receipt is evidence, not conversation: it is not written to the persisted history.
    for stored in agent._conversation.messages:
        assert _turn_receipt.RECEIPT_HEADING not in str(stored.get("content", "")), stored
    # The ledger ends with the turn and must not leak into the next one.
    assert side_effects.current_receipt() == ""


async def test_read_only_failure_turn_has_no_receipt(tmp_path: Path) -> None:
    """A failed turn with only read tools gets no receipt (reverse control)."""
    registry, calls = _registry(with_writes=True)
    responses = [
        _tool_calls_response(("read_document", {"token": "doc-0001"})),
        _error_response(),
    ]
    async with _mock_ai(responses) as base_url:
        agent = _agent(base_url, registry, tmp_path)
        error = await _run_expect_error(agent)

    assert _turn_receipt.RECEIPT_HEADING not in error.message, error.message
    assert "未自动回滚" not in error.message
    assert "Unknown AI error" in error.message
    assert calls["read"] == 1


async def test_successful_turn_has_no_receipt(tmp_path: Path) -> None:
    """A successful turn gets no receipt, or every turn with a write would carry this text."""
    registry, _calls = _registry(with_writes=True)
    responses = [
        _tool_calls_response(("sessions_create", {"title": "周报"})),
        _stop_response("周报已经建好了。"),
    ]
    async with _mock_ai(responses) as base_url:
        agent = _agent(base_url, registry, tmp_path)
        chunks = [chunk async for chunk in agent.run({"role": "user", "content": "建个周报"})]

    content = "".join(chunk.content or "" for chunk in chunks)
    assert "周报已经建好了。" in content
    assert _turn_receipt.RECEIPT_HEADING not in content
    assert side_effects.current_receipt() == ""


async def test_generic_exception_still_carries_the_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception other than AgentError also carries the ledger, through ``ChannelAdapter``'s
    ``[Session Error]`` path. It is raised after the tool batch, a real half-finished turn.
    """

    async def _explode(self: SessionAgent, batch: Any, _executed: Any, _in_flight: Any) -> None:
        await batch
        raise RuntimeError("boom after tools")

    monkeypatch.setattr(SessionAgent, "_await_tool_batch", _explode)
    registry, _calls = _registry(with_writes=True)
    responses = [_tool_calls_response(("sessions_create", {"title": "周报"}))]
    async with _mock_ai(responses) as base_url:
        agent = _agent(base_url, registry, tmp_path)
        with pytest.raises(RuntimeError) as exc_info:
            async for _ in agent.run({"role": "user", "content": "建个周报"}):
                pass
        thrown = exc_info.value

    receipt = side_effects.receipt_of(thrown)
    assert _turn_receipt.RECEIPT_HEADING in receipt, f"普通异常没带上回执: {receipt!r}"
    assert "https://acme.example.com" in receipt and "/docx/" not in receipt
    # Cancellation or a disconnect has no outlet to deliver to; the Channel decides. Here: nothing attached.
    assert side_effects.receipt_of(anyio.get_cancelled_exc_class()()) == ""
