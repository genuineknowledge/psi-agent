"""A JSONL row must survive a load when its *content* holds a line separator.

``json.dumps(..., ensure_ascii=False)`` leaves U+2028 / U+2029 / U+0085 inside
string values unescaped -- they are valid JSON characters.  ``str.splitlines()``
treats all three as line boundaries, so reading the file with it cut a valid row
in two, skipped both halves as malformed, and returned no append baseline; the
next ``save`` then rewrote the whole history without that row.  Consequence: a
tool result whose text carries one U+2028 is gone after the next
process start, leaving an assistant ``tool_calls`` row with
no ``role=tool`` answer, so every later request fails upstream with
"insufficient tool messages following tool_calls message".

These tests pin the loss itself: row count, the tool content, and the append
baseline (``None`` is what triggers the rewrite that makes the loss permanent).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from loguru import logger

from psi_agent.session.conversation import Conversation

_SEPARATORS = {"u2028": "\u2028", "u2029": "\u2029", "nel-0085": "\u0085"}


def _rows(separator: str) -> list[dict[str, object]]:
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "look at this CV"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_pdf",
                    "type": "function",
                    "function": {"name": "read_pdf", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_pdf",
            "name": "read_pdf",
            "content": f"page one{separator}page two",
        },
        {"role": "assistant", "content": "read it"},
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("separator", _SEPARATORS.values(), ids=_SEPARATORS.keys())
async def test_tool_row_holding_a_line_separator_survives_a_reload(tmp_path: Path, separator: str) -> None:
    """Write -> reload: all five rows, the exact tool content, and a baseline."""
    path = tmp_path / "unicode-separator.jsonl"
    rows = _rows(separator)
    assert await Conversation(messages=rows, path=path).save()

    loaded, baseline = await Conversation._load_with_baseline(path)

    assert [row.get("role") for row in loaded] == [row["role"] for row in rows]
    assert loaded[3]["content"] == rows[3]["content"]
    # A clean load keeps the append baseline.  ``None`` here is exactly what made
    # the old loss permanent: it forced the next save to rewrite the file from the
    # (already short) loaded messages.
    assert baseline == path.stat().st_size


@pytest.mark.anyio
@pytest.mark.parametrize("separator", _SEPARATORS.values(), ids=_SEPARATORS.keys())
async def test_reload_then_save_keeps_the_tool_row_on_disk(tmp_path: Path, separator: str) -> None:
    """The restart path: load, append a user row, save -- nothing may vanish."""
    path = tmp_path / "restart.jsonl"
    assert await Conversation(messages=_rows(separator), path=path).save()

    loaded, baseline = await Conversation._load_with_baseline(path)
    restarted = Conversation(messages=loaded, path=path, persisted_bytes=baseline)
    restarted.add({"role": "user", "content": "go on"})
    assert await restarted.save()

    on_disk = [json.loads(line)["role"] for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]
    assert on_disk == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert "page one" in path.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_malformed_line_is_reported_at_error_level_with_its_lineno(tmp_path: Path) -> None:
    """A genuinely unreadable row must be loud: it is about to be rewritten away."""
    path = tmp_path / "torn.jsonl"
    path.write_text(
        '{"role": "user", "content": "ok"}\n{"role": "tool", "content": "torn\n{"role": "user", "content": "next"}\n',
        encoding="utf-8",
    )
    records: list[str] = []
    sink_id = logger.add(lambda message: records.append(message.record["message"]), level="ERROR")
    try:
        loaded, baseline = await Conversation._load_with_baseline(path)
    finally:
        logger.remove(sink_id)

    assert [row.get("role") for row in loaded] == ["user", "user"]
    assert baseline is None
    assert any("line 2" in record and "tool result" in record for record in records), records
