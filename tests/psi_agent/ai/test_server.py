from __future__ import annotations

import contextlib
import json
import re
import socket
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web
from any_llm.exceptions import InsufficientFundsError
from loguru import logger

from psi_agent.ai.server import _describe_delta, _describe_messages, handle_chat_completions


class _FakeChunk:
    """Minimal stand-in for an any-llm ChatCompletionChunk."""

    def model_dump_json(self) -> str:
        return json.dumps({"id": "x", "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]})


class _TrackingStream:
    """Async iterator that records whether ``aclose()`` was awaited."""

    def __init__(self, chunks: list[Any], *, raise_after: int | None = None) -> None:
        self._chunks = list(chunks)
        self._i = 0
        self._raise_after = raise_after
        self.closed = False

    def __aiter__(self) -> _TrackingStream:
        return self

    async def __anext__(self) -> Any:
        if self._raise_after is not None and self._i >= self._raise_after:
            raise RuntimeError("upstream boom")
        if self._i >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._i]
        self._i += 1
        return chunk

    async def aclose(self) -> None:
        self.closed = True


async def _serve_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: _TrackingStream,
    received_provider_kwargs: dict[str, Any] | None = None,
    *,
    provider: str = "openai",
    base_url: str = "http://upstream",
) -> tuple[web.AppRunner, str]:
    async def fake_acompletion(**kwargs: Any) -> _TrackingStream:
        if received_provider_kwargs is not None:
            received_provider_kwargs.update(kwargs)
        return stream

    monkeypatch.setattr("psi_agent.ai.server.acompletion", fake_acompletion)

    app = web.Application()
    app["provider"] = provider
    app["model"] = "test"
    app["api_key"] = "k"
    app["base_url"] = base_url
    app.router.add_post("/chat/completions", handle_chat_completions)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    site = web.SockSite(runner, sock)
    await site.start()
    await anyio.sleep(0.1)
    return runner, f"http://127.0.0.1:{sock.getsockname()[1]}"


async def _drain(socket_path: str) -> None:
    body = {"model": "test", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    timeout = ClientTimeout(total=5)
    async with (
        ClientSession(timeout=timeout) as s,
        s.post(f"{socket_path}/chat/completions", json=body) as resp,
    ):
        assert resp.status == 200
        async for _ in resp.content:
            pass


async def _collect_stream(socket_path: str) -> str:
    body = {"model": "test", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    timeout = ClientTimeout(total=5)
    chunks: list[bytes] = []
    async with (
        ClientSession(timeout=timeout) as s,
        s.post(f"{socket_path}/chat/completions", json=body) as resp,
    ):
        assert resp.status == 200
        async for chunk in resp.content:
            chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", "replace")


class _RawQuotaError(Exception):
    """Stand-in for an OpenAI SDK ``APIStatusError`` (unified exceptions off)."""

    def __init__(self, body: Any) -> None:
        super().__init__("Error code: 402 - Payment Required")
        self.status_code = 402
        if body is not None:
            self.body = body


async def _run_raising(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    *,
    base_url: str = "http://upstream",
) -> str:
    async def exploding(**kwargs: Any) -> Any:
        raise exc

    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, _TrackingStream([]), base_url=base_url)
    monkeypatch.setattr("psi_agent.ai.server.acompletion", exploding)
    try:
        return await _collect_stream(socket_path)
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_upstream_stream_closed_after_normal_completion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The upstream stream must be closed once the handler finishes streaming."""
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        await _drain(socket_path)
        await anyio.sleep(0.05)
        assert stream.closed is True
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_upstream_stream_closed_after_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The upstream stream must be closed even when iteration raises mid-stream."""
    stream = _TrackingStream([_FakeChunk()], raise_after=1)
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        await _drain(socket_path)
        await anyio.sleep(0.05)
        assert stream.closed is True
    finally:
        await runner.cleanup()


@pytest.mark.anyio
async def test_handler_strips_internal_routing_before_calling_the_external_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider-facing calls must never receive the Router's Session metadata."""

    received_provider_kwargs: dict[str, Any] = {}
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream, received_provider_kwargs)
    try:
        async with (
            ClientSession() as session,
            session.post(
                f"{socket_path}/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                    "routing": {"session_id": "private-session"},
                    "temperature": 0.2,
                },
            ) as response,
        ):
            assert response.status == 200
            async for _ in response.content:
                pass
    finally:
        await runner.cleanup()

    assert "routing" not in received_provider_kwargs
    assert received_provider_kwargs["temperature"] == 0.2


async def test_handler_passes_http_client_through_client_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bundled httpx client must reach the provider's client constructor via ``client_args``.

    It must not go into the request body (**body), which is sent upstream as JSON fields.
    Breaking this makes every chat request time out; see psi_agent._tls.
    """
    received: dict[str, Any] = {}
    stream = _TrackingStream([_FakeChunk()])
    sentinel = object()
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream, received)
    runner.app["http_client"] = sentinel
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()

    assert received["client_args"] == {"http_client": sentinel}


async def test_handler_omits_client_args_without_http_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a configured client, do not pass an empty ``client_args``: those providers use the any-llm default."""
    received: dict[str, Any] = {}
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream, received)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()

    assert "client_args" not in received


async def test_handler_requests_thinking_mode_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``deepseek`` provider needs a default ``reasoning_effort`` when none is given, or thinking is turned off.

    The any-llm DeepSeek provider reads the default ``"auto"`` as "no thinking" and sends
    ``extra_body.thinking={"type": "disabled"}``. The model then reasons into ``content``,
    which leaks its thinking.
    """
    received: dict[str, Any] = {}
    stream = _TrackingStream([_FakeChunk()])
    # The default applies only to providers that would wrongly disable thinking (deepseek).
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream, received, provider="deepseek")
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()

    assert received["reasoning_effort"] == "medium"


async def test_handler_openai_provider_keeps_upstream_reasoning_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``openai`` provider on a DeepSeek-compatible endpoint must not get a default ``reasoning_effort``.

    That provider has no auto-to-disabled logic: thinking is already on and goes to ``reasoning_content``.
    Forcing ``"medium"`` makes the model narrate its process in ``content``, which the user sees in chat.
    """
    received: dict[str, Any] = {}
    stream = _TrackingStream([_FakeChunk()])
    # _serve_handler defaults to provider="openai"
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream, received)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()

    assert "reasoning_effort" not in received


async def test_handler_keeps_caller_supplied_reasoning_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit caller value wins, including ``"none"``.

    This is a forwarding layer: the default only fills the case where nobody expressed a preference.
    """
    received: dict[str, Any] = {}
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream, received)
    try:
        async with (
            ClientSession() as session,
            session.post(
                f"{socket_path}/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                    "reasoning_effort": "none",
                },
            ) as response,
        ):
            assert response.status == 200
            async for _ in response.content:
                pass
    finally:
        await runner.cleanup()

    assert received["reasoning_effort"] == "none"


def _delta_payload(delta: dict[str, Any]) -> str:
    return json.dumps({"id": "x", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})


def test_census_distinguishes_content_only_from_reasoning_content() -> None:
    """The census line must separate hypothesis (a) from (b).

    (a) the model never used a reasoning channel — self-talk came straight out
    of ``content``; (b) it emitted ``reasoning_content`` and ``ai_client.py``,
    which reads ``reasoning`` only, dropped it. Both look identical in the
    stored history, which is why the raw stream needs its own judgement.
    """
    only_content = _describe_delta(_delta_payload({"content": "wait, let me think about this", "role": "assistant"}))
    assert "content=29ch" in only_content
    assert "reasoning=ABSENT" in only_content
    assert "reasoning_content=ABSENT" in only_content
    assert "thinking=ABSENT" in only_content

    only_reasoning_content = _describe_delta(_delta_payload({"reasoning_content": "hmm, the user wants"}))
    assert "reasoning_content=19ch" in only_reasoning_content
    assert "reasoning=ABSENT" in only_reasoning_content
    assert "content=ABSENT" in only_reasoning_content


def test_census_is_not_truncated_by_a_long_content() -> None:
    """The whole point: a huge ``content`` must not hide the reasoning keys.

    The raw-chunk line truncates; this one is bounded by field *count*, so a key
    that was never sent stays distinguishable from one pushed past a cutoff.
    """
    payload = _delta_payload({"content": "x" * 50_000, "reasoning_content": "the-tell"})
    census = _describe_delta(payload)

    assert len(census) < 200
    assert "content=50000ch" in census
    assert "reasoning_content=8ch" in census


def test_census_never_echoes_message_text() -> None:
    """Only names, lengths and presence — the census must not repeat content."""
    census = _describe_delta(_delta_payload({"content": "sensitive-user-secret"}))
    assert "sensitive-user-secret" not in census


def test_census_reports_unknown_delta_fields() -> None:
    """An unrecognised reasoning-ish key must not vanish silently."""
    census = _describe_delta(_delta_payload({"content": "hi", "reasoning_detail": "x"}))
    assert "other=['reasoning_detail']" in census


def test_census_counts_tool_calls() -> None:
    census = _describe_delta(_delta_payload({"tool_calls": [{"id": "a"}, {"id": "b"}]}))
    assert "tool_calls=2" in census


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("not json at all", "unparseable"),
        ("[1, 2]", "non-object payload (list)"),
        ('{"choices": []}', "no choices"),
        ('{"choices": [1]}', "non-object choice (int)"),
        ('{"choices": [{"delta": null}]}', "no delta (NoneType)"),
    ],
)
def test_census_survives_malformed_payloads(payload: str, expected: str) -> None:
    """A logging helper must never be the thing that breaks the stream."""
    assert _describe_delta(payload) == expected


def test_message_census_distinguishes_reasoning_on_the_wire() -> None:
    """The request-side judgement: was ``reasoning_content`` sent, or not?

    When every response chunk shows reasoning ABSENT, that rules out "the model
    sent it and we dropped it", but not why the channel stayed shut. This line
    answers the other half: what *we* sent.
    """
    without = _describe_messages([{"role": "user", "content": "继续啊"}])
    assert "reasoning_carriers=0" in without
    assert "reasoning_content" not in without

    with_reasoning = _describe_messages(
        [
            {"role": "user", "content": "继续啊"},
            {
                "role": "assistant",
                "content": "",
                "reasoning_content": "hmm, the user wants",
                "tool_calls": [{"id": "a"}],
            },
        ]
    )
    assert "reasoning_carriers=1" in with_reasoning
    assert "1assistant(reasoning_content=19ch, tool_calls=1, content=0ch)" in with_reasoning


def test_message_census_is_not_truncated_by_a_long_history() -> None:
    """Bounded by message *count*, not payload size — the whole point.

    ``Request body`` truncates, so a ``reasoning_content`` sitting past the
    cutoff is indistinguishable from one never sent. This line must stay short
    no matter how large the history is.
    """
    history = [{"role": "user", "content": "x" * 50_000} for _ in range(20)]
    history.append({"role": "assistant", "content": "y" * 90_000, "reasoning_content": "z" * 40_000})
    census = _describe_messages(history)

    assert "reasoning_carriers=1" in census
    assert "reasoning_content=40000ch" in census
    assert len(census) < 900, f"census grew with payload size: {len(census)} chars"


def test_message_census_never_echoes_message_text() -> None:
    """Logs already carry real conversations; the census must not add more."""
    census = _describe_messages(
        [{"role": "user", "content": "sensitive-user-secret", "reasoning_content": "private-thought"}]
    )
    assert "sensitive-user-secret" not in census
    assert "private-thought" not in census
    assert "content=21ch" in census


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ("not a list", "non-list messages (str)"),
        ([], "no messages"),
        (None, "non-list messages (NoneType)"),
    ],
)
def test_message_census_survives_malformed_input(messages: Any, expected: str) -> None:
    """Same rule as the delta census: never break the request over a log line."""
    assert _describe_messages(messages) == expected


def test_message_census_tolerates_non_dict_and_odd_content() -> None:
    """Multimodal ``content`` is a list, and a malformed entry must not raise."""
    census = _describe_messages(["bare string", {"role": "user", "content": [{"type": "text"}]}])
    assert "0non-object(str)" in census
    assert "content=list" in census


# -- turn markers ------------------------------------------------------------
#
# These two ends are the *authoritative* pair for model wall time (see the
# comment on ``_TURN_MARKER_OPEN`` in ai/server.py). Their counts must balance:
# a shortfall in the agent-side markers under-reports model time by far more
# than the shortfall itself, because the turns that fall off are exactly the
# slow ones on unusual branches.


def _capture_records() -> tuple[list[Any], int]:
    """Capture whole records at INFO — batch mode's level, not DEBUG."""
    records: list[Any] = []
    sink_id = logger.add(lambda m: records.append(m.record), level="INFO")
    return records, sink_id


def _markers(records: list[Any]) -> tuple[list[str], list[str]]:
    messages = [r["message"] for r in records]
    return (
        [m for m in messages if m.startswith("ai-turn open")],
        [m for m in messages if m.startswith("ai-turn close")],
    )


@pytest.mark.anyio
async def test_turn_markers_balance_on_the_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One open, one close, both at INFO, close carrying elapsed + outcome."""
    records, sink_id = _capture_records()
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    opens, closes = _markers(records)
    assert len(opens) == 1
    assert len(closes) == 1, "an unclosed turn is invisible to the probe scripts"
    assert "outcome=ok" in closes[0]
    assert re.search(r"elapsed_ms=\d+", closes[0]), closes[0]


@pytest.mark.anyio
async def test_turn_markers_balance_when_upstream_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The error branch closes too, and says so in ``outcome``."""
    records, sink_id = _capture_records()
    stream = _TrackingStream([_FakeChunk()], raise_after=1)
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    opens, closes = _markers(records)
    assert len(opens) == len(closes) == 1
    assert "outcome=upstream_error" in closes[0]


@pytest.mark.anyio
async def test_turn_markers_balance_when_the_provider_call_itself_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing before a single chunk arrives still has to close the turn.

    This branch returns early; returning with no terminal log at all would be
    one of the two sources of the count imbalance.
    """

    async def exploding_acompletion(**kwargs: Any) -> Any:
        raise RuntimeError("provider refused")

    records, sink_id = _capture_records()
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    monkeypatch.setattr("psi_agent.ai.server.acompletion", exploding_acompletion)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    opens, closes = _markers(records)
    assert len(opens) == len(closes) == 1, f"opens={opens} closes={closes}"


@pytest.mark.anyio
async def test_turn_markers_balance_when_the_client_vanishes_before_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``response.prepare`` failure branch must close its turn too.

    An early return that logs only a warning and no terminal line would be
    the second source of the open/close imbalance (the first being
    agent.py's markers never covering every path). Reached by making ``prepare``
    itself raise, which is what a client disconnecting mid-handshake does.
    """

    async def refuse_to_prepare(self: Any, request: Any) -> None:
        raise ConnectionResetError("client vanished")

    monkeypatch.setattr(web.StreamResponse, "prepare", refuse_to_prepare)

    records, sink_id = _capture_records()
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        with contextlib.suppress(Exception):
            await _drain(socket_path)
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    opens, closes = _markers(records)
    assert len(opens) == 1, f"opens={opens}"
    assert len(closes) == 1, f"the turn was opened and never closed: closes={closes}"
    assert "outcome=prepare_failed" in closes[0]


@pytest.mark.anyio
async def test_unparseable_body_is_not_counted_as_a_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that never became a turn must not open one.

    It gets the third marker word instead, so it stays countable without
    unbalancing the open/close pair.
    """
    records, sink_id = _capture_records()
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=5)) as session,
            session.post(
                f"{socket_path}/chat/completions",
                data=b"{not json",
                headers={"Content-Type": "application/json"},
            ) as response,
        ):
            assert response.status == 400
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    opens, closes = _markers(records)
    assert opens == [] and closes == []
    rejected = [r["message"] for r in records if r["message"].startswith("ai-turn rejected")]
    assert len(rejected) == 1, "still has to leave a trace, just not a turn-shaped one"


@pytest.mark.anyio
async def test_session_id_from_routing_reaches_the_turn_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``routing.session_id`` is the only way this process learns whose turn it is.

    AI is a separate aiohttp app behind a socket, so the Session's ContextVar
    does not reach it. Without this the markers cannot be attributed to a person
    — which is the whole point of item 1.
    """
    records, sink_id = _capture_records()
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=5)) as session,
            session.post(
                f"{socket_path}/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                    "routing": {"session_id": "client-user-marker"},
                },
            ) as response,
        ):
            assert response.status == 200
            async for _ in response.content:
                pass
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    marked = [r for r in records if r["message"].startswith(("ai-turn open", "ai-turn close"))]
    assert marked, "no turn markers captured"
    for record in marked:
        assert record["extra"].get("psi_session") == "client-user-marker", record["message"]


@pytest.mark.anyio
async def test_census_is_logged_for_each_chunk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The census must actually reach the log, once per chunk."""
    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    census_lines = [m for m in messages if m.startswith("delta keys:")]
    assert len(census_lines) == 1
    assert "content=2ch" in census_lines[0]
    assert "reasoning=ABSENT" in census_lines[0]


@pytest.mark.anyio
async def test_message_census_is_logged_once_per_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The request census must reach the log too — once, describing what we sent."""
    logged: list[str] = []
    sink_id = logger.add(lambda m: logged.append(m.record["message"]), level="DEBUG")
    stream = _TrackingStream([_FakeChunk()])
    runner, socket_path = await _serve_handler(tmp_path, monkeypatch, stream)
    try:
        await _drain(socket_path)
    finally:
        await runner.cleanup()
        logger.remove(sink_id)

    census_lines = [m for m in logged if m.startswith("message census:")]
    assert len(census_lines) == 1
    # ``_drain`` sends a single user message with no reasoning field.
    assert "n=1 reasoning_carriers=0" in census_lines[0]
    assert "0user(content=2ch)" in census_lines[0]


@pytest.mark.anyio
async def test_free_quota_402_becomes_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloud 402 free_quota_exceeded → fixed marker, never ``[Upstream Error]``."""
    exc = _RawQuotaError({"error": "free_quota_exceeded", "message": "免费模型额度已用完"})
    text = await _run_raising(tmp_path, monkeypatch, exc)
    assert "[Free Quota Exceeded]" in text
    assert "[Upstream Error]" not in text


@pytest.mark.anyio
async def test_unified_insufficient_funds_with_quota_code_becomes_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ANY_LLM_UNIFIED_EXCEPTIONS=1 the body is gone but ``code`` survives."""
    exc = InsufficientFundsError(
        "Insufficient funds or budget exceeded",
        status_code=402,
        code="free_quota_exceeded",
    )
    text = await _run_raising(tmp_path, monkeypatch, exc)
    assert "[Free Quota Exceeded]" in text


@pytest.mark.anyio
async def test_user_key_402_stays_generic_upstream_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user's own API key returning 402 (balance) must not show the quota dialog."""
    exc = _RawQuotaError({"error": {"message": "Insufficient Balance"}})
    text = await _run_raising(tmp_path, monkeypatch, exc)
    assert "[Upstream Error]" in text
    assert "[Free Quota Exceeded]" not in text


@pytest.mark.anyio
async def test_402_without_body_only_trusts_the_cloud_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK dropped the body: only a 402 from our cloud endpoint counts."""
    monkeypatch.setenv("PSI_CLOUD_FORWARDER_BASE_URL", "https://cloud.example.test/llm/v1")
    text = await _run_raising(
        tmp_path,
        monkeypatch,
        _RawQuotaError(None),
        base_url="https://cloud.example.test/llm/v1",
    )
    assert "[Free Quota Exceeded]" in text

    other = await _run_raising(
        tmp_path,
        monkeypatch,
        _RawQuotaError(None),
        base_url="https://api.deepseek.com/v1",
    )
    assert "[Free Quota Exceeded]" not in other
    assert "[Upstream Error]" in other
