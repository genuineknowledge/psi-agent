"""`event="turn"` row: all assertions are at the Session layer. Run a real turn and read what metrics receives.

The tests are shaped by how a data point could mislead, not by which fields are easy to assert:

- **Two values, N and M**: `tools_exposed=N of N` reads like narrowing is on, while in truth no layer may have a
  manifest and every schema ships each turn. One number cannot show that, so a test with **N != M** must fail an
  implementation that records only N.
- **Exactly one row**: the tool_calls branch `break`s out of the stream loop, so code after the loop never runs
  on the most context-heavy turns (see the comment in `agent.py`). A tool_calls turn still yields exactly one
  row, and a plain turn does not write two.
- **First token is not the response-header time**: `AI response status: 200` measures the first-hop headers,
  long before the first token. A mock upstream that sends headers and delays tokens pins this.
- **Outcome values**: the four `AgentStopCause` values do not equal normal/timeout/cancelled/error. Cancel and
  timeout leave `run()` as exceptions (the `except BaseException` branch in `agent.py`). The mapping is defined
  by metrics, and tests cover both the normal and cancelled sides.

Metrics are collected in memory with `set_sink`. Persistence is covered by `tests/psi_agent/test_metrics.py`.
"""

from __future__ import annotations

import json
import socket as _s
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from loguru import logger

import psi_agent.metrics as metrics
from psi_agent.session.agent import SessionAgent, _record_budget_overrun
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.protocol import AgentError
from psi_agent.session.request_assembly import AssembledRequest
from psi_agent.session.tool_exposure import EXPOSURE_TIER_ENV, MANIFEST_NAME
from psi_agent.session.tool_registry import ToolRegistry


@pytest.fixture(autouse=True)
def _capture_metrics(monkeypatch: pytest.MonkeyPatch):
    """Collect metrics in memory and return the payload list.

    `set_sink` is module-level state and must be reset afterwards.
    """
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


def _sse(**delta: Any) -> bytes:
    chunk = {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "mock-model-1",
        "choices": [{"index": 0, "delta": delta, "finish_reason": delta.pop("_finish", None)}],
    }
    return f"data: {json.dumps(chunk)}\n\n".encode()


def _sse_raw(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


_STOP_CHUNK = {
    "id": "mock",
    "model": "mock-model-1",
    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}],
}
_USAGE_CHUNK = {
    "id": "mock-usage",
    "model": "mock-model-1",
    "choices": [],
    "usage": {
        "prompt_tokens": 800,
        "completion_tokens": 120,
        "total_tokens": 920,
        "prompt_tokens_details": {"cached_tokens": 512},
        "completion_tokens_details": {"reasoning_tokens": 64},
    },
}


class _MockAI:
    """Mock upstream on a real HTTP socket that replies with scripted SSE."""

    def __init__(self, scripts: list[list[bytes]], *, header_delay: float = 0.0) -> None:
        self._scripts = scripts
        self._header_delay = header_delay
        self.requests: list[dict] = []
        self._runner: web.AppRunner | None = None

    async def start(self) -> str:
        async def handler(request: web.Request) -> web.StreamResponse:
            self.requests.append(await request.json())
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            # Headers go first and tokens later; the delay between them is what the "first token is not the header time"
            # test relies on.
            await resp.prepare(request)
            if self._header_delay:
                await anyio.sleep(self._header_delay)
            idx = min(len(self.requests) - 1, len(self._scripts) - 1)
            for line in self._scripts[idx]:
                await resp.write(line)
            await resp.write(b"data: [DONE]\n\n")
            return resp

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        await web.SockSite(self._runner, sock).start()
        return f"http://127.0.0.1:{port}"

    async def cleanup(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def _turns(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [r for r in rows if r.get("event") == "turn"]


def _write_tools(tools_dir: Path, *names: str) -> None:
    tools_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        (tools_dir / f"{name}.py").write_text(
            f'async def {name}() -> str:\n    """Tool {name}."""\n    return "{name}"\n',
            encoding="utf-8",
        )


async def _run_turn(
    tmp_path: Path,
    server: _MockAI,
    *,
    tool_registry: ToolRegistry | None = None,
) -> None:
    socket = await server.start()
    try:
        agent = SessionAgent(
            ai_client=AiClient(socket),
            conversation=Conversation(path=tmp_path / "session.jsonl"),
            tool_registry=tool_registry,
        )
        _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
    finally:
        await server.cleanup()


@pytest.mark.anyio
async def test_one_turn_writes_exactly_one_turn_row_with_every_field(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """A plain turn yields exactly one turn row with every agreed field."""
    server = _MockAI([[_sse_raw(_STOP_CHUNK), _sse_raw(_USAGE_CHUNK)]])
    await _run_turn(tmp_path, server)

    rows = _turns(_capture_metrics)
    assert len(rows) == 1, f"一个回合必须恰好一行 turn, 实得 {len(rows)}: {_capture_metrics}"
    row = rows[0]

    # identity and sequence
    assert row["session_id"]
    assert row["turn_index"] == 1
    # request body byte count (a few dozen bytes below the real wire size)
    assert isinstance(row["req_bytes"], int) and row["req_bytes"] > 0
    # timings: first token and whole turn
    assert isinstance(row["ttft_s"], float)
    assert isinstance(row["duration_s"], float)
    assert row["duration_s"] >= row["ttft_s"]
    # tool call count, compaction flag
    assert row["tool_calls"] == 0
    assert row["compaction_triggered"] is False
    # outcome
    assert row["outcome"] == "normal"
    assert row["stop_cause"] == "model_completed"
    # cost inputs and whether upstream returned usage
    assert row["usage_reported"] is True
    assert row["model"] == "mock-model-1"
    assert row["prompt_tokens"] == 800
    assert row["completion_tokens"] == 120
    assert row["cached_tokens"] == 512
    assert row["reasoning_tokens"] == 64
    # fixed cost total, calibration ratio, and tool list fingerprint
    prompt_chars = row["prompt_chars"]
    tool_schema_chars = row["tool_schema_chars"]
    fixed_cost_chars = row["fixed_cost_chars"]
    chars_per_token = row["chars_per_token"]
    assert isinstance(prompt_chars, int) and prompt_chars >= 0
    assert isinstance(tool_schema_chars, int)
    assert tool_schema_chars == 0, "本回合没有工具"
    assert isinstance(fixed_cost_chars, int)
    assert fixed_cost_chars == prompt_chars + tool_schema_chars
    assert isinstance(chars_per_token, (int, float)) and chars_per_token > 0
    assert row["chars_per_token_calibrated"] is True
    fingerprint = row["tools_fingerprint"]
    assert isinstance(fingerprint, str) and len(fingerprint) == 12


@pytest.mark.anyio
async def test_turn_row_carries_both_exposed_and_total_tool_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _capture_metrics: list[dict[str, object]]
) -> None:
    """**N != M**: when narrowing applies, both numbers must be present and **unequal**.

    Of three tools only one is declared in the manifest (plus the discovery tool `tool_search`), so N=2, M=3.
    An implementation recording only N has no M to assert; one filling both with N fails the `!=`.
    """
    monkeypatch.delenv(EXPOSURE_TIER_ENV, raising=False)
    tools_dir = tmp_path / "tools"
    _write_tools(tools_dir, "declared_tool", "hidden_tool", "tool_search")
    (tools_dir / MANIFEST_NAME).write_text("declared_tool\n", encoding="utf-8")
    registry = await ToolRegistry.load(tools_dir)

    server = _MockAI([[_sse_raw(_STOP_CHUNK)]])
    await _run_turn(tmp_path, server, tool_registry=registry)

    row = _turns(_capture_metrics)[0]
    assert row["tools_exposed"] == 2, "N 应是 manifest 声明的 1 个 + 发现工具 1 个"
    assert row["tools_total"] == 3, "M 应是注册表里的全部工具"
    assert row["tools_exposed"] != row["tools_total"], "两个值相等就会读起来像已启用了收窄"
    # matches the tools array actually in the request: N is what this turn really sent, not a recomputed number
    assert len(server.requests[0]["tools"]) == row["tools_exposed"]


@pytest.mark.anyio
async def test_ttft_is_not_the_response_header_moment(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """Upstream sends headers first and the first token later: ttft must measure the latter.

    `AI response status: 200` marks the SSE header time, which arrives almost immediately; using it as the first
    token reports near-zero latency. Here tokens are delayed 0.3s, so an implementation recording the header
    time measures close to 0 and fails.
    """
    delay = 0.3
    server = _MockAI([[_sse_raw(_STOP_CHUNK)]], header_delay=delay)
    await _run_turn(tmp_path, server)

    row = _turns(_capture_metrics)[0]
    ttft = row["ttft_s"]
    assert isinstance(ttft, float)
    assert ttft >= delay, f"ttft={ttft} 小于上游延迟 {delay}s, 量的是响应头不是首个 token"


@pytest.mark.anyio
async def test_tool_calls_turn_still_writes_exactly_one_row(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """A turn through the tool_calls branch still yields **exactly one** turn row, with the tool call count recorded.

    The branch `break`s out of the stream loop, so a collection point placed after the loop never runs on the
    most context-heavy turns and would give 0 rows. Two model rounds (tool request, then wrap-up) produce one row:
    one row per turn, not per model call.
    """
    tools_dir = tmp_path / "tools"
    _write_tools(tools_dir, "declared_tool")
    registry = await ToolRegistry.load(tools_dir)

    tool_call_chunk = {
        "id": "mock-tc",
        "model": "mock-model-1",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "declared_tool", "arguments": "{}"},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    server = _MockAI([[_sse_raw(tool_call_chunk)], [_sse_raw(_STOP_CHUNK), _sse_raw(_USAGE_CHUNK)]])
    await _run_turn(tmp_path, server, tool_registry=registry)

    rows = _turns(_capture_metrics)
    assert len(rows) == 1, f"tool_calls 回合必须恰好一行, 实得 {len(rows)}: {_capture_metrics}"
    assert rows[0]["tool_calls"] == 1
    assert rows[0]["model_rounds"] == 2, "两次模型调用应记在同一行里"
    assert rows[0]["outcome"] == "normal"


@pytest.mark.anyio
async def test_turn_without_upstream_usage_records_null_not_zero(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """Upstream returns no usage: the turn row's token fields are `null` and flagged not measured.

    Recording 0 makes cost totals treat the turn as free, and the flakier the upstream, the cheaper the day.
    """
    server = _MockAI([[_sse_raw(_STOP_CHUNK)]])
    await _run_turn(tmp_path, server)

    row = _turns(_capture_metrics)[0]
    assert row["usage_reported"] is False, "没报 usage 却标成报了"
    for field in ("prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"):
        assert row[field] is None, f"{field} 记成了 {row[field]!r},未测到被当成了零"
    # still null after serialization to jsonl; that is what the report layer reads, not the in-memory None
    assert '"prompt_tokens": null' in json.dumps(row, ensure_ascii=False, indent=None).replace(
        '"prompt_tokens":null', '"prompt_tokens": null'
    )


@pytest.mark.anyio
async def test_cancelled_turn_is_recorded_as_cancelled(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """A cancelled turn still writes one row, with `outcome` `cancelled` rather than `normal`.

    Cancellation does not go through stop cause; it leaves `run()` as an exception (the `except BaseException`
    branch), so the four outcome values cannot equal `AgentStopCause`; the mapping is defined by metrics.
    **One exception is a user stop**: it is also cancelled (`outcome` stays `cancelled`) but the turn stays in
    history, so it carries an extra `stop_cause=user_stopped` (see `test_stop_turn.py`).
    """
    # upstream stalls after the headers, leaving a window for the cancel
    server = _MockAI([[_sse_raw(_STOP_CHUNK)]], header_delay=5.0)
    socket = await server.start()
    try:
        agent = SessionAgent(
            ai_client=AiClient(socket),
            conversation=Conversation(path=tmp_path / "session.jsonl"),
        )
        with anyio.move_on_after(0.4):
            async for _ in agent.run({"role": "user", "content": "hi"}):
                pass
    finally:
        await server.cleanup()

    rows = _turns(_capture_metrics)
    assert len(rows) == 1, f"取消的回合也必须留下一行, 实得 {len(rows)}"
    assert rows[0]["outcome"] == "cancelled"
    # upstream gave no usage at cancel time; still never record 0
    assert rows[0]["usage_reported"] is False
    assert rows[0]["prompt_tokens"] is None


@pytest.mark.anyio
async def test_failed_turn_is_recorded_as_error(tmp_path: Path, _capture_metrics: list[dict[str, object]]) -> None:
    """A turn ending in an exception: `outcome` is `error` and `AgentError` is **still raised**.

    Instrumentation must not change control flow, so this checks both that the row was written and that the
    exception was not swallowed.

    On a non-200 upstream `AiClient` yields a `finish_reason=error` delta and the Session then raises
    `AgentError` (the `FINISH_REASON_ERROR` branch in `agent.py`): the turn ends by raising, not by returning
    chunks. So the exception must propagate and the row must already be written.
    """

    async def handler(request: web.Request) -> web.StreamResponse:
        raise web.HTTPInternalServerError(text="boom")

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    await web.SockSite(runner, sock).start()
    try:
        agent = SessionAgent(
            ai_client=AiClient(f"http://127.0.0.1:{port}"),
            conversation=Conversation(path=tmp_path / "session.jsonl"),
        )
        with pytest.raises(AgentError):
            _ = [c async for c in agent.run({"role": "user", "content": "hi"})]
    finally:
        await runner.cleanup()

    rows = _turns(_capture_metrics)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "error"


@pytest.mark.anyio
async def test_over_budget_turn_writes_a_budget_overrun_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _capture_metrics: list[dict[str, object]],
) -> None:
    """Over budget: besides the log, a machine-readable metric row with all key numbers must be written.

    The threshold is squeezed to 100 tokens so the system prompt plus the last two rows exceed the 150-character
    budget. That is the ``within_budget=False`` shape: elision is exhausted and the request is sent anyway.
    """
    monkeypatch.setenv("PSI_MAX_CONTEXT_TOKENS", "50")
    server = _MockAI([[_sse_raw(_STOP_CHUNK), _sse_raw(_USAGE_CHUNK)]])

    await _run_turn(tmp_path, server)

    overruns = [row for row in _capture_metrics if row.get("event") == "budget_overrun"]
    assert len(overruns) == 1, f"超预算回合必须恰好一行 budget_overrun, 实得 {overruns}"
    row = overruns[0]

    assert row["session_id"]
    assert row["turn_index"] == 1
    assert row["round_index"] == 1
    assert row["budget_chars"] == 75, "50 tokens x 1.5 chars/token"
    assert row["max_context_tokens"] == 50
    assert row["within_budget"] is False
    assert row["reason"] == "floor_exceeds"
    pre_elision = row["pre_elision_over_chars"]
    request_chars = row["request_chars"]
    budget_chars = row["budget_chars"]
    over_by = row["over_by_chars"]
    handle_chars = row["handle_chars"]
    non_handle_chars = row["non_handle_chars"]
    chars_per_token = row["chars_per_token"]
    assert isinstance(pre_elision, int) and pre_elision > 0
    assert isinstance(request_chars, int) and isinstance(budget_chars, int)
    assert isinstance(over_by, int)
    assert over_by == request_chars - budget_chars > 0
    assert isinstance(row["handle_rows"], int)
    assert isinstance(handle_chars, int) and handle_chars <= request_chars
    assert isinstance(non_handle_chars, int)
    assert non_handle_chars == request_chars - handle_chars
    assert isinstance(row["tool_schema_chars"], int)
    assert isinstance(row["prompt_chars"], int)
    assert isinstance(chars_per_token, (int, float)) and chars_per_token > 0
    assert isinstance(row["chars_per_token_calibrated"], bool)

    turn = _turns(_capture_metrics)[0]
    assert turn["budget_overruns"] == 1
    assert turn["max_over_budget_chars"] == pre_elision


@pytest.mark.anyio
async def test_rescued_over_budget_still_records_the_pre_elision_overshoot(
    _capture_metrics: list[dict[str, object]],
) -> None:
    """A request rescued by elision also leaves a row.

    This is the common shape: the request was over, fit after elision, and was only
    logged. Recording only ``over_budget_chars`` would drop this whole class from the metrics.
    """
    assembled = AssembledRequest(
        body={},
        chars=1000,
        budget_chars=800,
        elided_rows=3,
        within_budget=True,
        was_over_budget=True,
        initial_over_budget_chars=200,
        over_budget_chars=0,
        handle_rows=3,
        handle_chars=90,
        non_handle_chars=910,
        reason="elided",
    )

    await _record_budget_overrun(
        assembled,
        session_id="s1",
        turn_index=1,
        round_index=1,
        max_context_tokens=1000,
        chars_per_token=1.5,
        calibrated=True,
        tools_exposed=2,
        tools_total=3,
        tool_schema_chars=50,
        prompt_chars=500,
    )

    row = _capture_metrics[-1]
    assert row["event"] == "budget_overrun"
    assert row["within_budget"] is True
    assert row["reason"] == "elided"
    assert row["pre_elision_over_chars"] == 200
    assert row["over_by_chars"] == 0


@pytest.mark.anyio
async def test_cache_observation_is_logged_once_per_round(
    tmp_path: Path, _capture_metrics: list[dict[str, object]]
) -> None:
    """When upstream reports usage, emit one cache-hit observation line, once per turn."""
    lines: list[str] = []
    handler_id = logger.add(
        lambda message: lines.append(message.record["message"]),
        level="INFO",
        format="{message}",
    )
    try:
        server = _MockAI([[_sse_raw(_STOP_CHUNK), _sse_raw(_USAGE_CHUNK)]])
        await _run_turn(tmp_path, server)
    finally:
        logger.remove(handler_id)

    observations = [line for line in lines if "Cache observation" in line]
    assert len(observations) == 1
    assert "cached=512 tokens / prompt=800 tokens (64.0%)" in observations[0]
    assert "tools=0/0" in observations[0]
    assert "fingerprint=" in observations[0]
