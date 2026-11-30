"""Usage collection at the `ai_client` layer: all token fields, and "not measured" is never conflated with zero.

These tests feed SSE streams to `AiClient.stream()` and assert on the `AiDelta.usage` it yields. They do not call
Session-layer functions.

Core rule: when upstream returns no usage, record `null` and flag it as not measured, never 0. The existing
`_as_int()` returns 0 for a missing value; that 0 serves budget calibration (low means under-fill, which is
safe), but in cost totals it would silently understate spend. The tests pin both sides (field absent vs. field
really 0), or a mutation back to 0 would redden only one assertion.
"""

from __future__ import annotations

import json
import socket as _s
from collections.abc import Sequence

import pytest
from aiohttp import web

from psi_agent.session.ai_client import AiClient
from psi_agent.session.protocol import AiDelta


async def _deltas_for(chunks: Sequence[dict], request_body: dict | None = None) -> list[AiDelta]:
    """Send a list of chunks as SSE and collect the deltas `AiClient.stream()` yields.

    Uses a real HTTP socket, as the other ai_client tests in this directory do. Usage is parsed at the SSE
    boundary, so mocking `stream()` would mock the code under test.
    """

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for chunk in chunks:
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    await web.SockSite(runner, sock).start()
    try:
        client = AiClient(ai_socket=f"http://127.0.0.1:{port}")
        body = request_body if request_body is not None else {"messages": [], "stream": True}
        return [d async for d in client.stream(body)]
    finally:
        await runner.cleanup()


def _last_usage(deltas: Sequence[AiDelta]):
    """The usage on the last delta that carries one, or `None` if none does."""
    carried = [d.usage for d in deltas if d.usage is not None]
    return carried[-1] if carried else None


@pytest.mark.anyio
async def test_usage_chunk_yields_every_cost_input() -> None:
    """All four cost inputs must be read: prompt / completion / cached / reasoning.

    Reading only `prompt_tokens` would fail this test: OpenAI nests cached and reasoning tokens under
    `*_tokens_details`, and they are the only source of cache hit rate and thinking overhead.
    """
    deltas = await _deltas_for(
        [
            {"id": "a", "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]},
            {
                "id": "b",
                "choices": [],
                "usage": {
                    "prompt_tokens": 1200,
                    "completion_tokens": 340,
                    "total_tokens": 1540,
                    "prompt_tokens_details": {"cached_tokens": 1024},
                    "completion_tokens_details": {"reasoning_tokens": 256},
                },
            },
        ]
    )

    usage = _last_usage(deltas)
    assert usage is not None, "带 usage 的 chunk 没有把 usage 交出来"
    assert usage.reported is True
    assert usage.prompt_tokens == 1200
    assert usage.completion_tokens == 340
    assert usage.cached_tokens == 1024
    assert usage.reasoning_tokens == 256


@pytest.mark.anyio
async def test_absent_usage_is_null_and_flagged_not_reported() -> None:
    """Upstream returns no usage at all: token fields are `None` and flagged not measured, not 0.

    A 0 in cost totals asserts that the turn was free, while the truth is that the cost is unknown.
    """
    deltas = await _deltas_for([{"id": "a", "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}])

    assert deltas, "流里一个 delta 都没有"
    assert _last_usage(deltas) is None, "上游没报 usage 却凭空造出一份"
    # When nothing is reported, every place must be able to tell, not only the last delta lacking it.
    assert all(d.usage is None for d in deltas)


@pytest.mark.anyio
async def test_zero_tokens_reported_is_distinct_from_absent() -> None:
    """Upstream explicitly returns 0: record 0 with `reported` true, which differs from not measured.

    The opposite check: without it, recording everything as null would pass the missing-value test.
    """
    deltas = await _deltas_for(
        [
            {
                "id": "z",
                "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        ]
    )

    usage = _last_usage(deltas)
    assert usage is not None
    assert usage.reported is True
    assert usage.prompt_tokens == 0
    assert usage.completion_tokens == 0
    # A missing details sub-dict is not 0: without details, cached/reasoning were not measured.
    assert usage.cached_tokens is None
    assert usage.reasoning_tokens is None


@pytest.mark.anyio
async def test_json_true_is_not_counted_as_one_token() -> None:
    """A JSON `true` inside `usage` must not become 1 token.

    `bool` subclasses `int`, so a bare `isinstance(x, int)` turns `true` into 1. `_as_int()` rejects it
    explicitly and the new path must too. Record `None` (not measured), not 0: a boolean in a token slot means
    unreadable input, not zero tokens used.
    """
    deltas = await _deltas_for(
        [
            {
                "id": "t",
                "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": True,
                    "completion_tokens": 7,
                    "prompt_tokens_details": {"cached_tokens": False},
                },
            }
        ]
    )

    usage = _last_usage(deltas)
    assert usage is not None
    assert usage.prompt_tokens != 1, "JSON true 被当成了 1 token"
    assert usage.prompt_tokens is None
    assert usage.cached_tokens != 0, "JSON false 被当成了 0 token"
    assert usage.cached_tokens is None
    # Readable fields in the same usage are still read; one bad field does not affect the others.
    assert usage.completion_tokens == 7


@pytest.mark.anyio
async def test_model_id_comes_off_the_stream() -> None:
    """The model id comes from the stream, not the request body.

    The request carries the pre-routing name; the model actually served may differ, and cost follows the latter.
    """
    deltas = await _deltas_for(
        [
            {
                "id": "m",
                "model": "deepseek-v4-0711",
                "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
            }
        ],
        request_body={"messages": [], "stream": True, "model": "whatever-was-asked-for"},
    )

    usage = _last_usage(deltas)
    assert usage is not None
    assert usage.model == "deepseek-v4-0711"


@pytest.mark.anyio
async def test_prompt_token_calibration_still_sees_the_number() -> None:
    """The existing budget calibration path must keep working.

    `usage_prompt_tokens` feeds `RequestAssembler.calibrate`, and OpenAI sends the final usage chunk with an
    **empty** `choices` array. That chunk must still surface as a delta, or calibration gets no numbers.
    """
    deltas = await _deltas_for(
        [
            {"id": "a", "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]},
            {"id": "b", "choices": [], "usage": {"prompt_tokens": 999, "completion_tokens": 3}},
        ]
    )

    assert any(d.usage_prompt_tokens == 999 for d in deltas), "空 choices 的 usage chunk 被吞了"
