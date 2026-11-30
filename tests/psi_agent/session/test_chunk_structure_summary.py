"""Tests for the AI client's per-response chunk structure summary, with a real loguru sink.

``caplog`` hooks stdlib ``logging`` and receives nothing from loguru, so negative cases would pass
vacuously. This file adds its own sink and records the level too: "INFO, not DEBUG" can only be
checked when the level is captured.

``summarize_chunk_structure()`` lives in ``session/ai_client.py`` and is called directly. One test also
runs ``AiClient.stream()`` on a fake SSE response, to prove the line is actually emitted.

The summary reports structure (how many tool calls, at which index, with or without a name), and the
assertions check that structure rather than matching text with a regex.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from loguru import logger

import psi_agent.session.ai_client as ai_client_mod
from psi_agent.session.ai_client import AiClient, summarize_chunk_structure

#: Looks like a key. The tests prove not one byte of it reaches the summary.
FAKE_SECRET = "sk-nonexistent1234567890ABCDEFGHIJKLMNOPQRSTUV"


@pytest.fixture
def captured() -> Any:
    """Add a loguru sink that records level and message.

    ``caplog`` cannot see loguru, so this is the only entry for log assertions here. It records
    ``record["level"].name``, not formatted text, which may not include the level.
    """
    rows: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: rows.append((m.record["level"].name, m.record["message"])),
        level=0,  # every level, so a line demoted to DEBUG is still received and fails on its level
        format="{message}",
    )
    yield rows
    logger.remove(sink_id)


def _chunk(**delta: object) -> dict:
    return {"choices": [{"index": 0, "delta": delta}]}


# --------------------------------------------------------------------------
# Structure
# --------------------------------------------------------------------------


def test_reports_reasoning_presence_without_the_text() -> None:
    """Record whether a reasoning field exists, never its content."""
    s = summarize_chunk_structure(_chunk(reasoning="模型的内心独白, 不该进日志"))
    assert "reasoning=reasoning" in s
    assert "内心独白" not in s


def test_reasoning_absent_is_stated_explicitly() -> None:
    """No reasoning is stated as ``absent``, the shape when thinking is off.

    Otherwise "no such field" and "the summary skipped it" look the same.
    """
    s = summarize_chunk_structure(_chunk(content="hi"))
    assert "reasoning=absent" in s


def test_mirrored_reasoning_pair_is_not_flagged_as_anomaly() -> None:
    """Identical ``reasoning_content`` and ``reasoning`` are not a bug.

    The AI layer mirrors one value under both spellings. The summary says ``mirrored`` plainly and
    has no warning word such as ``DIFFER``, which would send debugging the wrong way.
    """
    same = "一模一样的思考内容"
    s = summarize_chunk_structure(_chunk(reasoning=same, reasoning_content=same))
    assert "mirrored" in s
    assert "DIFFER" not in s


def test_differing_reasoning_pair_is_flagged() -> None:
    """Different content under the two spellings is flagged; paired with the test above, it proves
    the check compares content rather than always printing ``mirrored``."""
    s = summarize_chunk_structure(_chunk(reasoning="甲", reasoning_content="乙"))
    assert "reasoning_pair=DIFFER" in s
    assert "mirrored" not in s
    # Neither side's content may leak.
    assert "甲" not in s and "乙" not in s


def test_tool_calls_recorded_as_structure_not_matched_by_regex() -> None:
    """tool_calls are recorded as structure: how many, at which index, with or without a name."""
    s = summarize_chunk_structure(
        _chunk(
            tool_calls=[
                {"index": 0, "function": {"name": "read", "arguments": '{"path":"a"}'}},
                {"index": 1, "function": {"arguments": '{"more":1}'}},
            ]
        )
    )
    assert "tool_calls=2(" in s
    assert "[0]name" in s
    assert "[1]nameless" in s
    # Arguments are recorded by length only; they hold user data.
    assert '{"path":"a"}' not in s


def test_absent_tool_calls_distinguished_from_empty_list() -> None:
    """A missing tool_calls field is not the same as an empty list.

    A model that says it will call a tool but does not produces the first shape.
    """
    assert "tool_calls=absent" in summarize_chunk_structure(_chunk(content="x"))
    assert "tool_calls=0(" in summarize_chunk_structure(_chunk(content="x", tool_calls=[]))


def test_malformed_tool_calls_reported_not_crashing() -> None:
    """A tool_calls value that is not a list is reported as MALFORMED instead of raising.

    The summary is a probe; a crashing probe would turn an upstream anomaly into a failed turn.
    """
    s = summarize_chunk_structure(_chunk(content="x", tool_calls={"not": "a list"}))
    assert "tool_calls=MALFORMED(dict)" in s


def test_content_fingerprint_carries_no_characters_of_the_content() -> None:
    """The fingerprint is derived and contains no character of the content.

    A literal prefix could leak an API key, and even 32 characters identify a key,
    so the fingerprint is a hash plus a character-class shape.
    """
    text = "甲乙丙丁戊己庚辛"
    s = summarize_chunk_structure(_chunk(content=text))
    assert "content=8c" in s  # the real length is still recorded
    for ch in text:
        assert ch not in s, f"指纹漏出了原文字符 {ch}"
    assert "h=" in s and "shape=" in s


def test_fingerprint_is_stable_and_distinguishes_different_openings() -> None:
    """Equal openings give equal fingerprints and different openings differ, so two turns can be
    compared. No salt and no per-process seed: a fingerprint that changes per process cannot be
    compared across log lines, which is its only use.
    """
    a = summarize_chunk_structure(_chunk(content="我先想一下这个问题"))
    b = summarize_chunk_structure(_chunk(content="我先想一下这个问题"))
    c = summarize_chunk_structure(_chunk(content="好的, 结果如下"))
    assert a == b
    assert a != c


def test_fingerprint_shape_tells_prose_from_token_blob() -> None:
    """The character-class shape tells Chinese prose from a token-like blob. It shows the shape, not
    the value, and the shape is not secret."""
    prose = summarize_chunk_structure(_chunk(content="这是一段中文回答内容"))
    blob = summarize_chunk_structure(_chunk(content="aGVsbG8gd29ybGQ5OTk5MTIzNA"))
    assert "H" in prose.split("shape=")[1]
    assert "H" not in blob.split("shape=")[1]


def test_summary_is_always_a_single_line() -> None:
    """The summary is always one line; several lines would split a chunk across log records."""
    for content in ("第一行\n第二行\n第三行", "带\r\n回车", "tab\t分隔"):
        assert "\n" not in summarize_chunk_structure(_chunk(content=content))
        assert "\r" not in summarize_chunk_structure(_chunk(content=content))


def test_empty_summary_for_substanceless_chunk() -> None:
    """A chunk with nothing to describe gives an empty string.

    The first chunk often carries only ``role`` and looks the same in every healthy stream; logging it
    would spend the one line per response on the least informative chunk.
    """
    assert summarize_chunk_structure({"choices": [{"index": 0, "delta": {"role": "assistant"}}]}) == ""
    assert summarize_chunk_structure({"choices": []}) == ""
    assert summarize_chunk_structure({}) == ""
    # An empty content string is no content, but a falsy string such as "0" counts.
    assert summarize_chunk_structure(_chunk(content="")) == ""
    assert summarize_chunk_structure(_chunk(content="0")) != ""


def test_finish_reason_alone_is_substance() -> None:
    """A closing chunk with only finish_reason is recorded: ending with no output is itself a finding."""
    s = summarize_chunk_structure({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    assert s and "finish=stop" in s


# --------------------------------------------------------------------------
# No raw text: keys
# --------------------------------------------------------------------------


def test_secret_looking_content_never_appears_in_summary() -> None:
    """A key-shaped value in an SSE chunk never appears in the summary.

    Raw bodies hold user content and keys, and log files outlive the incident they are for. The key is
    tried in each of four places it could leak from.
    """
    places = [
        _chunk(content=f"这是我的 key: {FAKE_SECRET}"),
        _chunk(reasoning=f"我应该用 {FAKE_SECRET}"),
        _chunk(reasoning="a", reasoning_content=FAKE_SECRET),
        _chunk(
            content="x",
            tool_calls=[
                {"index": 0, "function": {"name": "http", "arguments": json.dumps({"token": FAKE_SECRET})}},
            ],
        ),
    ]
    for chunk in places:
        s = summarize_chunk_structure(chunk)
        assert FAKE_SECRET not in s, f"密钥泄漏进摘要: {s}"
        # Not even a fragment: a prefix fingerprint could cut off the key's first characters.
        assert "sk-nonexistent" not in s


def test_secret_at_start_of_content_is_not_leaked_by_fingerprint() -> None:
    """A key at the very start of content must not leak through the fingerprint, the worst case."""
    s = summarize_chunk_structure(_chunk(content=FAKE_SECRET + " 剩下的话"))
    assert "sk-nonexistent" not in s, f"前缀指纹漏出了密钥头部: {s}"


# --------------------------------------------------------------------------
# Emitted at INFO, and actually wired in
# --------------------------------------------------------------------------


class _FakeContent:
    """A fake ``resp.content`` that yields SSE lines asynchronously."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines

    def __aiter__(self):
        async def gen():
            for line in self._lines:
                yield line

        return gen()


class _FakeResp:
    def __init__(self, lines: list[bytes]) -> None:
        self.status = 200
        self.content = _FakeContent(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class _FakeSession:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines

    def post(self, *a, **kw):
        return _FakeResp(self._lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


async def _drain(monkeypatch: pytest.MonkeyPatch, chunks: list[dict]) -> None:
    """Run ``AiClient.stream()`` for real on a list of SSE lines."""
    mod = ai_client_mod
    lines = [b"data: " + json.dumps(c).encode() + b"\n" for c in chunks] + [b"data: [DONE]\n"]
    monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda *a, **kw: _FakeSession(lines))
    monkeypatch.setattr(mod, "resolve_connector_and_endpoint", lambda socket: (None, "http://nonexistent.invalid/v1"))
    client = AiClient("nonexistent.invalid:1")
    async for _ in client.stream({"messages": [{"role": "user", "content": "hi"}]}):
        pass


@pytest.mark.anyio
async def test_structure_summary_is_emitted_at_info_level(
    monkeypatch: pytest.MonkeyPatch, captured: list[tuple[str, str]]
) -> None:
    """The summary is emitted, and at INFO.

    Batch mode pins the level at INFO, so a DEBUG probe there prints nothing. The sink receives every
    level, so demoting the line still delivers it; the test fails on ``level == "INFO"``, not on the
    message disappearing.
    """
    await _drain(
        monkeypatch,
        [
            {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            _chunk(content="你好", tool_calls=[{"index": 0, "function": {"name": "read", "arguments": "{}"}}]),
        ],
    )

    hits = [(lvl, msg) for lvl, msg in captured if "AI chunk structure" in msg]
    assert hits, f"结构摘要一行都没打出来; 收到的是 {captured}"
    level, message = hits[0]
    assert level == "INFO", f"结构摘要必须是 INFO, 实际 {level}"
    # It really is the structure summary, not another line with a similar name.
    assert "tool_calls=1(" in message and "[0]name" in message


@pytest.mark.anyio
async def test_summary_logged_once_per_response_not_per_chunk(
    monkeypatch: pytest.MonkeyPatch, captured: list[tuple[str, str]]
) -> None:
    """One line per response, not one per chunk: a turn has hundreds of deltas."""
    await _drain(monkeypatch, [_chunk(content=f"第{i}段") for i in range(40)])
    hits = [msg for _, msg in captured if "AI chunk structure" in msg]
    assert len(hits) == 1, f"打了 {len(hits)} 行"


@pytest.mark.anyio
async def test_role_only_opener_does_not_consume_the_one_line_budget(
    monkeypatch: pytest.MonkeyPatch, captured: list[tuple[str, str]]
) -> None:
    """A role-only first chunk does not use up the one line; the summary lands on a chunk with content."""
    await _drain(
        monkeypatch,
        [
            {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            _chunk(reasoning="在想事情"),
        ],
    )
    hits = [msg for _, msg in captured if "AI chunk structure" in msg]
    assert len(hits) == 1
    assert "reasoning=reasoning" in hits[0], f"摘要落在了空的首 chunk 上: {hits[0]}"


@pytest.mark.anyio
async def test_raw_sse_body_is_never_logged(monkeypatch: pytest.MonkeyPatch, captured: list[tuple[str, str]]) -> None:
    """After a full stream, no byte of the raw body is in any log line at any level."""
    user_text = "我的密钥是 " + FAKE_SECRET + ", 请不要记到日志里"
    await _drain(monkeypatch, [_chunk(content=user_text)])
    blob = "\n".join(msg for _, msg in captured)
    assert FAKE_SECRET not in blob
    assert "sk-nonexistent" not in blob
