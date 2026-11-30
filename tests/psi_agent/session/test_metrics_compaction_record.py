"""`event="compaction"` gets its own metrics row.

Compaction is a long LLM call. Folding it into the triggering turn makes that turn look cheap while the monthly
bill does not add up. It is tail work run by `turn_lock` after the lock is released, so its time belongs
neither to the turn that just ended nor to the next one.

Timing: `_request_compaction()` only records; the reply has already streamed and committed. The real LLM call is
in `drain_pending_compaction()`, so the compaction row is timestamped after the turn row. That is correct.
"""

from __future__ import annotations

import json
import socket as _s
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web

import psi_agent.metrics as metrics
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.system_prompt import SystemPrompt

_STOP_SSE = (
    b'data: {"id":"test","model":"mock-model-1","choices":[{"index":0,'
    b'"delta":{"content":"Hi"},"finish_reason":"stop"}]}\n\n'
)
_COMPACTION_SSE = (
    b'data: {"id":"compaction","model":"mock-model-1","choices":[{"index":0,"delta":{},'
    b'"finish_reason":"compaction_needed"}],'
    b'"psi_compaction":{"needed":true,"prompt_tokens":50000,"threshold":10000}}\n\n'
)
# The reply to the compaction's own LLM call. Its usage is the compaction's cost: it must land on the
# compaction row and not on the turn row.
_SUMMARY_SSE = (
    b'data: {"id":"sum","model":"summarizer-9","choices":[{"index":0,'
    b'"delta":{"content":"summary text"},"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":31337,"completion_tokens":222,"total_tokens":31559}}\n\n'
)


@pytest.fixture(autouse=True)
def _capture_metrics(monkeypatch: pytest.MonkeyPatch):
    rows: list[dict[str, object]] = []

    async def _sink(payload: dict[str, object]) -> None:
        rows.append(payload)

    default = metrics._jsonl_sink
    metrics.set_sink(_sink)
    monkeypatch.delenv("PSI_METRICS", raising=False)
    try:
        yield rows
    finally:
        metrics.set_sink(default)


async def _serve(scripts: list[list[bytes]]) -> tuple[str, web.AppRunner, list[dict]]:
    seen: list[dict] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        seen.append(await request.json())
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        idx = min(len(seen) - 1, len(scripts) - 1)
        for line in scripts[idx]:
            await resp.write(line)
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    await web.SockSite(runner, sock).start()
    return f"http://127.0.0.1:{port}", runner, seen


def _rows(rows: list[dict[str, object]], event: str) -> list[dict[str, object]]:
    return [r for r in rows if r.get("event") == event]


@pytest.mark.anyio
async def test_compaction_turn_writes_two_rows_and_keeps_costs_apart(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """A compaction-triggering turn yields two rows (turn + compaction) with costs kept apart.

    Pins three things: both rows exist, compaction tokens are absent from the turn row, and the turn row is
    marked as having triggered compaction. A single merged row fails the first assertion; putting compaction
    tokens on the turn row fails the `31337` one.
    """
    summary_calls: list[list[dict[str, Any]]] = []

    async def compact_history_mock(history, complete_fn):
        summary_calls.append(list(history))
        # A real LLM call is needed so the compaction's own usage has a source.
        return await complete_fn([{"role": "user", "content": "summarize"}])

    sp = SystemPrompt(builder=lambda: "You are helpful.", compaction_fn=compact_history_mock)
    socket, runner, _seen = await _serve([[_STOP_SSE, _COMPACTION_SSE], [_SUMMARY_SSE]])
    try:
        conv = Conversation(
            path=tmp_path / "session.jsonl",
            messages=[{"role": "user", "content": "old"}, {"role": "assistant", "content": "older"}],
        )
        agent = SessionAgent(ai_client=AiClient(socket), conversation=conv, system_prompt=sp)
        _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
        # The real path goes through the `finally` of `turn_lock`; here run() is driven directly and drained explicitly.
        await agent.drain_pending_compaction()
        await anyio.sleep(0.02)
    finally:
        await runner.cleanup()

    assert summary_calls, "压缩没被真正执行, 这条判据测不到东西"
    turns = _rows(_capture_metrics, "turn")
    compactions = _rows(_capture_metrics, "compaction")
    assert len(turns) == 1, f"turn 应恰好一行, 实得 {len(turns)}"
    assert len(compactions) == 1, f"compaction 应独立一行, 实得 {len(compactions)}: {_capture_metrics}"

    turn, comp = turns[0], compactions[0]
    assert turn["compaction_triggered"] is True, "turn 行要标记这个回合触发了压缩"
    # Compaction tokens belong to the compaction row.
    assert comp["prompt_tokens"] == 31337
    assert comp["completion_tokens"] == 222
    assert comp["usage_reported"] is True
    # and must not leak into the turn row: that is the "single turn looks cheap" failure.
    assert turn["prompt_tokens"] != 31337
    # Compaction time is recorded separately and not added to the turn's duration.
    assert isinstance(comp["duration_s"], float)
    assert comp["outcome"] == "normal"
    assert comp["session_id"] == turn["session_id"]


@pytest.mark.anyio
async def test_compaction_row_timestamp_is_after_the_turn_row(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """The compaction row is timestamped after the turn row, and that is correct.

    Compaction is tail work and `_request_compaction()` only records. "Fixing" both timestamps to the same
    instant would put the 40s tail cost back into the turn.
    """

    async def compact_history_mock(history, complete_fn):
        return await complete_fn([{"role": "user", "content": "summarize"}])

    sp = SystemPrompt(builder=lambda: "You are helpful.", compaction_fn=compact_history_mock)
    socket, runner, _seen = await _serve([[_STOP_SSE, _COMPACTION_SSE], [_SUMMARY_SSE]])
    try:
        conv = Conversation(
            path=tmp_path / "session.jsonl",
            messages=[{"role": "user", "content": "old"}],
        )
        agent = SessionAgent(ai_client=AiClient(socket), conversation=conv, system_prompt=sp)
        _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
        await agent.drain_pending_compaction()
        await anyio.sleep(0.02)
    finally:
        await runner.cleanup()

    turn = _rows(_capture_metrics, "turn")[0]
    comp = _rows(_capture_metrics, "compaction")[0]
    assert str(comp["ts"]) >= str(turn["ts"])
    # Rows must also be ordered turn first, then compaction (the report layer reads by row order).
    assert _capture_metrics.index(comp) > _capture_metrics.index(turn)


@pytest.mark.anyio
async def test_skipped_compaction_writes_no_compaction_row(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """Compaction did not run (no `compact_history`): no compaction row may appear.

    The opposite check: without it, "write a row on every drain" passes the tests above, and the report layer
    would read a pile of zero-cost compaction rows as "compaction is cheap" instead of "not running".
    """
    sp = SystemPrompt(builder=lambda: "You are helpful.", compaction_fn=None)
    socket, runner, _seen = await _serve([[_STOP_SSE, _COMPACTION_SSE]])
    try:
        conv = Conversation(path=tmp_path / "session.jsonl")
        agent = SessionAgent(ai_client=AiClient(socket), conversation=conv, system_prompt=sp)
        _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
        await agent.drain_pending_compaction()
        await anyio.sleep(0.02)
    finally:
        await runner.cleanup()

    assert _rows(_capture_metrics, "compaction") == [], "压缩没跑却落了一行"
    assert len(_rows(_capture_metrics, "turn")) == 1


@pytest.mark.anyio
async def test_failed_compaction_is_recorded_as_error(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """Compaction itself fails: a row is still written with `outcome` `error`.

    A failed compaction used to leave only a `logger.error` line and no count. It still spends upstream tokens,
    so not recording it erases that cost from the books.
    """

    async def compact_history_mock(history, complete_fn):
        raise RuntimeError("summarizer exploded")

    sp = SystemPrompt(builder=lambda: "You are helpful.", compaction_fn=compact_history_mock)
    socket, runner, _seen = await _serve([[_STOP_SSE, _COMPACTION_SSE]])
    try:
        conv = Conversation(
            path=tmp_path / "session.jsonl",
            messages=[{"role": "user", "content": "old"}],
        )
        agent = SessionAgent(ai_client=AiClient(socket), conversation=conv, system_prompt=sp)
        _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
        await agent.drain_pending_compaction()
        await anyio.sleep(0.02)
    finally:
        await runner.cleanup()

    comps = _rows(_capture_metrics, "compaction")
    assert len(comps) == 1, f"失败的压缩也要留一行, 实得 {len(comps)}"
    assert comps[0]["outcome"] == "error"
    # On failure upstream returned no usage; still never record 0.
    assert comps[0]["usage_reported"] is False
    assert comps[0]["prompt_tokens"] is None


@pytest.mark.anyio
async def test_compaction_metrics_are_json_serialisable(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """Both row kinds must pass `json.dumps`: a serialization failure in the file sink only degrades to a WARNING and
    would not fail the test, so check it explicitly.
    """

    async def compact_history_mock(history, complete_fn):
        return await complete_fn([{"role": "user", "content": "summarize"}])

    sp = SystemPrompt(builder=lambda: "You are helpful.", compaction_fn=compact_history_mock)
    socket, runner, _seen = await _serve([[_STOP_SSE, _COMPACTION_SSE], [_SUMMARY_SSE]])
    try:
        conv = Conversation(
            path=tmp_path / "session.jsonl",
            messages=[{"role": "user", "content": "old"}],
        )
        agent = SessionAgent(ai_client=AiClient(socket), conversation=conv, system_prompt=sp)
        _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
        await agent.drain_pending_compaction()
        await anyio.sleep(0.02)
    finally:
        await runner.cleanup()

    assert _capture_metrics
    for row in _capture_metrics:
        json.dumps(row, ensure_ascii=False)
