"""Gateway state recovery across interrupted writes and corrupt copies.

Uses ``GatewayState`` directly. ``tests/integration/test_gateway_persistence.py`` already
pins the file outcomes; this file adds what an operator actually relies on to act: **which
copy was used** (the log says so) and **what the visible recovery hint says** when no copy
is usable. The only visible hint today is the ERROR log (``_unrecoverable_detail``); there
is no SPA or REST surface for it, and these tests deliberately say so by asserting on the
log rather than on anything user-facing.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from loguru import logger

from psi_agent.gateway._state import GatewayState

_EMPTY = {"ais": [], "routers": [], "sessions": [], "titles": [], "summaries": [], "routes": {}}


def _ai(ai_id: str) -> dict[str, Any]:
    return {"id": ai_id, "provider": "openai", "model": "m", "api_key": "", "base_url": "http://127.0.0.1:1/v1"}


def _state(tmp_path: Path, *, stamp: str = "20261121-100000") -> GatewayState:
    """A store whose whole recovery chain stays inside *tmp_path* (no cwd-relative legacy file)."""
    state_dir = anyio.Path(tmp_path) / "state"
    return GatewayState(
        _path=state_dir / "latest.json",
        _history_dir=state_dir,
        _legacy_path=anyio.Path(tmp_path) / "absent" / "latest.json",
        _startup_ts=stamp,
    )


async def _save(state: GatewayState, *ai_ids: str, sessions: list[dict[str, str]] | None = None) -> None:
    await state.save(ais=[_ai(i) for i in ai_ids], sessions=sessions or [], titles=[])


async def _ids(state: GatewayState) -> list[str]:
    return [row["id"] for row in (await state.load())["ais"]]


async def _snapshot_files(directory: anyio.Path) -> dict[str, bytes]:
    return {p.name: await p.read_bytes() async for p in directory.iterdir() if await p.is_file()}


@pytest.fixture
def log_lines() -> Iterator[Callable[[str], list[str]]]:
    """Capture loguru output; the returned callable lists lines at or above a level."""
    records: list[tuple[str, str]] = []
    handler_id = logger.add(
        lambda message: records.append((message.record["level"].name, message.record["message"])), level="DEBUG"
    )
    order = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}

    def at_least(level: str) -> list[str]:
        return [text for name, text in records if order.get(name, 0) >= order[level]]

    try:
        yield at_least
    finally:
        logger.remove(handler_id)


@pytest.fixture
def real_replace() -> Callable[[Any, Any], None]:
    return os.replace


@pytest.mark.anyio
async def test_interrupted_write_before_the_swap_keeps_the_previous_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_replace: Callable[[Any, Any], None]
) -> None:
    """The atomic step raises before anything moves: ``latest.json`` is byte-identical to the last good one."""
    state = _state(tmp_path)
    await _save(state, "before")
    await _save(state, "before")  # gives ``.prev`` a generation too
    directory = anyio.Path(tmp_path) / "state"
    good = await _snapshot_files(directory)

    def fail_rotation(src: Any, dst: Any) -> None:
        if str(dst).endswith(".prev"):
            raise OSError("synthetic: crash before the swap")
        real_replace(src, dst)

    monkeypatch.setattr("psi_agent.gateway._state.os.replace", fail_rotation)
    await _save(state, "after")
    monkeypatch.undo()

    assert await _snapshot_files(directory) == good, "an interrupted write must not change any file"
    assert await _ids(_state(tmp_path)) == ["before"]
    assert not [p.name async for p in directory.glob("*.tmp")], "the temp file must not be left behind"


@pytest.mark.anyio
async def test_short_write_of_the_new_file_is_refused_before_anything_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_lines: Callable[[str], list[str]]
) -> None:
    """The new file lands truncated (disk full, killed mid-write): it is read back, rejected, and dropped.

    This is the check that runs *before* ``latest.json`` is rotated to ``.prev``. Without it a
    truncated file would be installed as ``latest`` and the good generation pushed to ``.prev``.
    """
    state = _state(tmp_path)
    await _save(state, "before")
    await _save(state, "before")
    directory = anyio.Path(tmp_path) / "state"
    good = await _snapshot_files(directory)

    def short_write(path: Any, text: str) -> None:
        Path(str(path)).write_text(text[: len(text) // 2], encoding="utf-8")

    monkeypatch.setattr("psi_agent.gateway._state._write_and_fsync", short_write)
    await _save(state, "after")
    monkeypatch.undo()

    assert await _snapshot_files(directory) == good
    assert any("Refusing to install state" in line for line in log_lines("ERROR"))
    assert await _ids(_state(tmp_path)) == ["before"]


@pytest.mark.anyio
async def test_interrupted_write_between_rotate_and_install_is_recovered_from_previous(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_replace: Callable[[Any, Any], None],
    log_lines: Callable[[str], list[str]],
) -> None:
    """The narrow window: current moved to ``.prev``, the new file not yet in place.

    ``latest.json`` is absent here, so it does *not* "still hold the previous version"; the
    previous version is recoverable from ``.prev`` and the log says so. The next successful
    save heals the layout.
    """
    state = _state(tmp_path)
    await _save(state, "before")
    directory = anyio.Path(tmp_path) / "state"
    latest = directory / "latest.json"

    def fail_install(src: Any, dst: Any) -> None:
        if str(dst) == str(latest):
            raise OSError("synthetic: crash after rotating, before installing")
        real_replace(src, dst)

    monkeypatch.setattr("psi_agent.gateway._state.os.replace", fail_install)
    await _save(state, "after")
    monkeypatch.undo()

    assert not await latest.exists()
    assert not [p.name async for p in directory.glob("*.tmp")]
    restarted = _state(tmp_path)
    assert await _ids(restarted) == ["before"]
    assert restarted._unrecovered is False
    assert any("previous generation" in line for line in log_lines("WARNING"))

    await _save(restarted, "after")
    assert await _ids(_state(tmp_path)) == ["after"], "the next save installs latest again"


@pytest.mark.anyio
async def test_truncated_latest_with_valid_previous_recovers_and_names_the_copy(
    tmp_path: Path, log_lines: Callable[[str], list[str]]
) -> None:
    state = _state(tmp_path)
    await _save(state, "old")
    await _save(state, "new")
    directory = anyio.Path(tmp_path) / "state"
    await (directory / "latest.json").write_text('{"ais": [{"id": "ne', encoding="utf-8")

    restarted = _state(tmp_path)
    snapshot = await restarted.load()

    # ``.prev`` holds the generation that ``latest`` replaced.
    assert [row["id"] for row in snapshot["ais"]] == ["old"]
    assert restarted._unrecovered is False
    warnings = log_lines("WARNING")
    assert any("latest.json" in line and "rejected" in line for line in warnings), "the bad copy is named"
    assert any("Recovered Gateway state from the previous generation" in line for line in warnings)
    assert await (directory / "latest.json").read_text(encoding="utf-8") == '{"ais": [{"id": "ne', (
        "the damaged file is kept for inspection, not overwritten by loading"
    )


@pytest.mark.anyio
async def test_latest_truncated_inside_a_multibyte_character_recovers_from_previous(tmp_path: Path) -> None:
    state = _state(tmp_path)
    titles = [{"id": "s1", "title": "海豚会话"}]
    await state.save(ais=[_ai("old")], sessions=[], titles=titles)
    await state.save(ais=[_ai("new")], sessions=[], titles=titles)
    latest = anyio.Path(tmp_path) / "state" / "latest.json"
    data = await latest.read_bytes()
    await latest.write_bytes(data[: data.index("豚".encode()) + 1])  # cut after the first byte of the character

    snapshot = await _state(tmp_path).load()

    assert [row["id"] for row in snapshot["ais"]] == ["old"]


@pytest.mark.anyio
async def test_all_copies_invalid_keeps_every_file_and_gives_a_visible_recovery_hint(
    tmp_path: Path, log_lines: Callable[[str], list[str]]
) -> None:
    directory = anyio.Path(tmp_path) / "state"
    await directory.mkdir(parents=True)
    bad = {
        "latest.json": b"{invalid",
        "latest.json.prev": b"{also truncated",
        "20260101-000000.json": b'{"ais": "whoops"}',
    }
    for name, content in bad.items():
        await (directory / name).write_bytes(content)
    state = _state(tmp_path)

    snapshot = await state.load()

    assert snapshot == _EMPTY, "start empty rather than refuse to start"
    assert state._unrecovered is True
    assert sorted(path.name for path in state._unrecovered_paths) == sorted(bad)
    # The visible hint: names every file, says they were left alone, and says what to do.
    hints = [line for line in log_lines("ERROR") if "state copies are unusable" in line]
    assert len(hints) == 1
    for name in bad:
        assert name in hints[0]
    assert "left untouched" in hints[0]
    assert "restore one by hand" in hints[0] and "move them aside" in hints[0]

    # The next save is refused, loudly, and changes nothing.
    await _save(state, "must-not-land")
    assert await _snapshot_files(directory) == bad
    assert any("Skipped this snapshot write" in line for line in log_lines("ERROR"))


@pytest.mark.anyio
async def test_the_recovery_hint_advice_works(tmp_path: Path) -> None:
    """Follow the hint: move the unusable files aside, and the gateway starts empty and saves again."""
    directory = anyio.Path(tmp_path) / "state"
    await directory.mkdir(parents=True)
    await (directory / "latest.json").write_text("{invalid", encoding="utf-8")
    assert (await _state(tmp_path).load()) == _EMPTY

    aside = anyio.Path(tmp_path) / "moved-aside"
    await aside.mkdir()
    await (directory / "latest.json").rename(aside / "latest.json")

    fresh = _state(tmp_path)
    assert await fresh.load() == _EMPTY
    assert fresh._unrecovered is False
    await _save(fresh, "after-recovery")
    assert await _ids(_state(tmp_path)) == ["after-recovery"]
    assert await (aside / "latest.json").read_text(encoding="utf-8") == "{invalid", "the evidence stays intact"


@pytest.mark.anyio
async def test_restart_is_stable_after_recovery(tmp_path: Path) -> None:
    """Loading is read-only: recovering, then restarting again and again, yields the same registry."""
    state = _state(tmp_path)
    await _save(state, "old", sessions=[{"id": "s1", "ai_id": "old", "workspace": "w", "agent": "p"}])
    await _save(state, "old", sessions=[{"id": "s1", "ai_id": "old", "workspace": "w", "agent": "p"}])
    directory = anyio.Path(tmp_path) / "state"
    await (directory / "latest.json").write_text("{", encoding="utf-8")
    before = await _snapshot_files(directory)

    first = await _state(tmp_path).load()
    second = await _state(tmp_path).load()
    third = await _state(tmp_path).load()

    assert first == second == third
    assert [row["id"] for row in first["sessions"]] == ["s1"]
    assert await _snapshot_files(directory) == before, "loading must not rewrite any copy"


@pytest.mark.anyio
async def test_restart_is_stable_when_nothing_is_recoverable(tmp_path: Path) -> None:
    """The unrecoverable case is stable too: every restart reports it again and touches nothing."""
    directory = anyio.Path(tmp_path) / "state"
    await directory.mkdir(parents=True)
    await (directory / "latest.json").write_text("{invalid", encoding="utf-8")
    before = await _snapshot_files(directory)

    for _ in range(3):
        state = _state(tmp_path)
        assert await state.load() == _EMPTY
        assert state._unrecovered is True
        await _save(state, "must-not-land")

    assert await _snapshot_files(directory) == before


@pytest.mark.anyio
async def test_fresh_install_starts_empty(tmp_path: Path, log_lines: Callable[[str], list[str]]) -> None:
    """No copy anywhere is a new install, not a failure: empty state, no alarm, saving works."""
    state = _state(tmp_path)

    snapshot = await state.load()

    assert snapshot == _EMPTY
    assert state._unrecovered is False
    assert not await (anyio.Path(tmp_path) / "state").exists(), "loading creates nothing"
    assert not [line for line in log_lines("WARNING") if "state" in line.lower() or "Gateway" in line]

    await _save(state, "first")
    assert await _ids(_state(tmp_path)) == ["first"]
