"""The kernel metrics mechanism ``psi_agent.metrics``; all checks sit at the metrics layer.

No business field names (`ttft` / `user_id` / model ids) appear on purpose: the kernel does not know content, and
if someone puts product concepts into `metrics.py`, the field names here are made up (`喵数` / `bogus_field`)
and will not happen to match.

Three lessons shaped the checks below:

1. `caplog` cannot see loguru logs, so negative tests would pass vacuously. We attach our own `logger.add` sink
   and **record the level too**, or an INFO line could pass for a WARNING.
2. The `suppress(CancelledError)` shape causes an anyio livelock (100% busy, no logs). So "swallow only
   `Exception`; `CancelledError` still propagates" needs a watcher: without it, a mutation from
   `except Exception` to `except BaseException` stays green.
3. Fallback/cleanup checks are built with **resource names that do not exist in the repo**. The retention test
   uses synthetic date names computed relative to today plus a name that is not a date at all, to check that
   cleanup neither hits innocent files nor chokes on odd names.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

import psi_agent.metrics as metrics
from psi_agent.metrics import RETENTION_DAYS, record, set_sink


@pytest.fixture(autouse=True)
def _isolated_metrics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A clean appdata root and clean module-level state for each test.

    `set_sink` and the cleanup-day marker are module-level and would leak between tests if not reset.
    """
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path))
    monkeypatch.delenv("PSI_METRICS", raising=False)
    default_sink = metrics._jsonl_sink
    metrics._purged_day = None
    yield
    set_sink(default_sink)
    metrics._purged_day = None


def _capture_logs() -> tuple[list[tuple[str, str]], int]:
    """Attach a logger with its own sink that records **level and message together**.

    With only the message, "a DEBUG line" and "a WARNING line" cannot be told apart.
    """
    seen: list[tuple[str, str]] = []
    handler_id = logger.add(
        lambda m: seen.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    return seen, handler_id


def _today_file(root: Path) -> Path:
    return root / "metrics" / f"{date.today().isoformat()}.jsonl"


async def test_record_writes_exactly_one_parseable_line_with_fields_verbatim(tmp_path: Path) -> None:
    """One record gives exactly one row, with the fields as given."""
    await record("turn", 喵数=3, bogus_field="abc", 缺失=None)

    path = _today_file(tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["event"] == "turn"
    assert row["喵数"] == 3
    assert row["bogus_field"] == "abc"
    # None must land as null: "not measured" is not "zero", and the kernel must not fill in 0 for the caller.
    assert row["缺失"] is None
    assert isinstance(row["ts"], str) and row["ts"]


async def test_two_records_append_instead_of_overwrite(tmp_path: Path) -> None:
    await record("turn", seq=1)
    await record("compaction", seq=2)

    lines = _today_file(tmp_path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert [json.loads(line)["seq"] for line in lines] == [1, 2]
    assert [json.loads(line)["event"] for line in lines] == ["turn", "compaction"]


async def test_chinese_field_value_stays_readable(tmp_path: Path) -> None:
    """`ensure_ascii=False`: Chinese is readable on disk, not escaped."""
    await record("turn", 结束原因="取消")

    raw = _today_file(tmp_path).read_text(encoding="utf-8")
    assert "取消" in raw
    assert "\\u" not in raw


async def test_line_terminator_is_written_explicitly(tmp_path: Path) -> None:
    """The newline must be an explicit LF and not rewritten to CRLF by the platform.

    The report layer reads files written by the container on the host (Linux), and a CR would end up in the last
    field's value.
    """
    await record("turn", seq=1)
    await record("turn", seq=2)

    raw = _today_file(tmp_path).read_bytes()
    assert raw.endswith(b"\n")
    assert b"\r" not in raw


async def test_disabled_is_a_cheap_no_op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`PSI_METRICS=0`: no directory, no bytes written, and **no serializing first and then discarding**.

    The unserializable field is the cheapness check: an implementation that calls `json.dumps` before checking the
    switch would raise TypeError, get swallowed, and log a WARNING. So `seen` must be empty.
    """
    monkeypatch.setenv("PSI_METRICS", "0")
    seen, handler_id = _capture_logs()
    try:
        await record("turn", unserializable=object())
    finally:
        logger.remove(handler_id)

    assert not (tmp_path / "metrics").exists()
    assert seen == []


async def test_sink_failure_never_reaches_the_caller_and_logs_one_warning() -> None:
    """A broken metrics write must not take down the business turn: the exception is swallowed and degraded to one
    WARNING line."""

    async def _broken_sink(payload: dict[str, Any]) -> None:
        raise OSError("no space left on device")

    set_sink(_broken_sink)
    seen, handler_id = _capture_logs()
    try:
        await record("turn", seq=1)  # must not raise
    finally:
        logger.remove(handler_id)

    warnings = [(lvl, msg) for lvl, msg in seen if lvl == "WARNING"]
    assert len(warnings) == 1, f"expected exactly one WARNING, got {seen}"
    assert "no space left on device" in warnings[0][1]


async def test_cancelled_error_is_not_swallowed() -> None:
    """`CancelledError` must still propagate.

    This watches "swallow only `Exception`". Changing `except Exception` to `except BaseException` turns it red;
    otherwise the cancel signal is eaten by instrumentation, the caller's cancel scope never gets delivery, and
    that is the anyio livelock shape (100% busy, no logs).
    """

    async def _cancelling_sink(payload: dict[str, Any]) -> None:
        raise asyncio.CancelledError

    set_sink(_cancelling_sink)
    seen, handler_id = _capture_logs()
    try:
        with pytest.raises(asyncio.CancelledError):
            await record("turn", seq=1)
    finally:
        logger.remove(handler_id)

    # Cancellation is not a "metrics failure" and must not degrade into a WARNING in the alert surface.
    assert [lvl for lvl, _ in seen if lvl == "WARNING"] == []


async def test_retention_purges_expired_days_and_leaves_the_rest(tmp_path: Path) -> None:
    """Old day files past retention are removed, unexpired ones are left, and non-date names are not hit.

    All use **synthetic** date names computed relative to today, never real file names from the repo.
    """
    metrics_dir = tmp_path / "metrics"
    metrics_dir.mkdir(parents=True)
    today = date.today()
    expired = metrics_dir / f"{(today - timedelta(days=RETENTION_DAYS + 5)).isoformat()}.jsonl"
    fresh = metrics_dir / f"{(today - timedelta(days=1)).isoformat()}.jsonl"
    not_a_date = metrics_dir / "喵喵喵.jsonl"
    for f in (expired, fresh, not_a_date):
        f.write_text('{"event":"turn"}\n', encoding="utf-8")

    await record("turn", seq=1)

    assert not expired.exists(), "到期的天文件必须被清掉"
    assert fresh.exists(), "未到期的天文件不得被动"
    assert not_a_date.exists(), "名字不是日期的文件不得被清理误伤"
    assert _today_file(tmp_path).exists()


async def test_sink_holds_no_file_handle_between_records(tmp_path: Path) -> None:
    """The sink opens and closes the file on every append and **does not hold a handle on a module-level singleton**.

    Check shape: write a row, delete the file, write another row; it must reappear with exactly one row. With a
    held handle each platform turns red its own way: on Windows unlink raises PermissionError, and on POSIX the
    second row goes into the unlinked old inode and the new path never appears.

    Background: psi-agent recompiles the whole workspace per session (hundreds of KB to several MB each; the
    module name carries session_id and blocks file_hash reuse), so a module-level singleton holding a handle could
    become one handle per session appending to the same file. Holding no handle avoids having to confirm that
    behavior first.
    """
    await record("turn", seq=1)
    path = _today_file(tmp_path)
    path.unlink()

    await record("turn", seq=2)

    assert path.exists(), "句柄被持有时这里为假"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["seq"] == 2
