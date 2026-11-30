from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import anyio
import pytest

from psi_agent.gateway._state import GatewayState
from psi_agent.runtime._manager import _socket_path


def _state_at(state_path: anyio.Path, tmp_path: Path) -> GatewayState:
    """A store whose whole recovery chain stays inside *tmp_path*.

    ``_legacy_path`` defaults to a cwd-relative path, so it has to be pointed at an
    absent file here: otherwise a stray ``state/latest.json`` beside wherever pytest
    runs would join the chain and decide these tests.
    """
    return GatewayState(
        _path=state_path,
        _history_dir=state_path.parent,
        _legacy_path=anyio.Path(tmp_path) / "absent" / "latest.json",
    )


@pytest.mark.anyio
async def test_gateway_state_persistence_roundtrip(tmp_path: Path) -> None:
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    state = GatewayState(_path=state_path)

    ais_data = {
        "a1": {
            "id": "a1",
            "provider": "openai",
            "model": "gpt-4o",
            "api_key": "sk-abc",
            "base_url": "https://api.example.invalid",
        },
    }
    sessions_data = {
        "s1": {
            "id": "s1",
            "ai_id": "a1",
            "workspace": str(tmp_path),
            "agent": str(tmp_path / "pack"),
        },
    }
    titles_data = [{"id": "s1", "title": "Test Chat"}]

    await state.save(
        ais=list(ais_data.values()),
        sessions=list(sessions_data.values()),
        titles=titles_data,
    )

    raw = await state_path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert isinstance(parsed["ais"], list)
    assert parsed["ais"][0]["provider"] == "openai"
    assert isinstance(parsed["sessions"], list)
    assert parsed["sessions"][0]["backend_type"] == "ai"
    assert parsed["sessions"][0]["backend_id"] == "a1"
    assert parsed["sessions"][0]["agent"] == str(tmp_path / "pack")
    assert isinstance(parsed["titles"], list)
    assert parsed["titles"][0] == {"id": "s1", "title": "Test Chat"}

    snapshot = await state.load()
    assert len(snapshot["ais"]) == 1
    assert len(snapshot["sessions"]) == 1
    assert snapshot["sessions"][0]["agent"] == str(tmp_path / "pack")
    assert len(snapshot["titles"]) == 1


@pytest.mark.anyio
async def test_legacy_session_without_agent_field_is_kept(tmp_path: Path) -> None:
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    await state_path.parent.mkdir(parents=True)
    await state_path.write_text(
        json.dumps({"sessions": [{"id": "s1", "workspace": "w"}]}),
        encoding="utf-8",
    )

    snapshot = await GatewayState(_path=state_path).load()

    assert snapshot["sessions"] == [{"id": "s1", "workspace": "w"}]


@pytest.mark.anyio
async def test_fresh_install_starts_empty(tmp_path: Path) -> None:
    """No copies at all means a fresh install: start with empty state.

    Unlike "all copies lost", this is decided by whether any candidate file exists, so
    ``_unrecovered`` stays unset and save() writes normally.
    """
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"

    state = _state_at(state_path, tmp_path)
    snapshot = await state.load()

    assert snapshot == {
        "ais": [],
        "routers": [],
        "sessions": [],
        "titles": [],
        "summaries": [],
        # Channel-side routing table; old state loads as empty.
        "routes": {},
    }
    assert state._unrecovered is False

    await state.save(
        ais=[{"id": "a1", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[],
        titles=[],
    )

    assert [a["id"] for a in (await _state_at(state_path, tmp_path).load())["ais"]] == ["a1"]


@pytest.mark.anyio
async def test_corrupt_latest_recovers_from_previous_generation(tmp_path: Path) -> None:
    """latest truncated to '{' but the previous generation is valid: the registry must be recovered."""
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    state = _state_at(state_path, tmp_path)
    await state.save(
        ais=[{"id": "a1", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[{"id": "s1", "ai_id": "a1", "workspace": "w", "agent": "p"}],
        titles=[],
    )
    # Save again to rotate that generation into .prev, then truncate only latest.
    await state.save(
        ais=[{"id": "a1", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[{"id": "s1", "ai_id": "a1", "workspace": "w", "agent": "p"}],
        titles=[],
    )
    await state_path.write_text("{", encoding="utf-8")

    snapshot = await _state_at(state_path, tmp_path).load()

    assert [a["id"] for a in snapshot["ais"]] == ["a1"]
    assert [s["id"] for s in snapshot["sessions"]] == ["s1"]
    # The original file is kept for the user, not overwritten with empty state.
    assert await state_path.read_text(encoding="utf-8") == "{"


@pytest.mark.anyio
async def test_corrupt_latest_and_prev_recovers_from_dated_snapshot(tmp_path: Path) -> None:
    """With latest and .prev both bad, fall back to the dated snapshot that save() writes but old load() never read."""
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    state = _state_at(state_path, tmp_path)
    await state.save(
        ais=[{"id": "a9", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[],
        titles=[],
    )
    await state_path.write_text("{", encoding="utf-8")
    await (state_path.parent / "latest.json.prev").write_text("{", encoding="utf-8")

    snapshot = await _state_at(state_path, tmp_path).load()

    assert [a["id"] for a in snapshot["ais"]] == ["a9"]


@pytest.mark.anyio
async def test_all_copies_invalid_starts_empty_and_blocks_the_next_save(tmp_path: Path) -> None:
    """All copies invalid: start empty without interrupting the Gateway, but refuse the next save().

    load() sets ``_unrecovered`` and save() skips the whole beat, so the evidence the user needs
    for recovery is not overwritten: latest, .prev and dated are all left alone.
    """
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    prev_path = state_path.parent / "latest.json.prev"
    dated_path = state_path.parent / "20260101-000000.json"
    await state_path.parent.mkdir(parents=True)
    await state_path.write_text("{invalid json", encoding="utf-8")
    await prev_path.write_text("{also truncated", encoding="utf-8")
    await dated_path.write_text("also broken", encoding="utf-8")

    state = _state_at(state_path, tmp_path)
    snapshot = await state.load()

    # Startup still returns an empty snapshot and does not raise.
    assert snapshot == {
        "ais": [],
        "routers": [],
        "sessions": [],
        "titles": [],
        "summaries": [],
        "routes": {},
    }
    assert state._unrecovered is True

    # Record the bytes and the existing dated files before save().
    before = {p: await p.read_bytes() for p in (state_path, prev_path, dated_path)}
    dated_before = sorted([p.name async for p in state_path.parent.glob("*.json")])

    await state.save(
        ais=[{"id": "a1", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[{"id": "s1", "ai_id": "a1", "workspace": "w", "agent": "p"}],
        titles=[],
    )

    for path, original in before.items():
        assert await path.read_bytes() == original, f"{path} 被 save() 改动了"
    # No new dated snapshot either.
    assert sorted([p.name async for p in state_path.parent.glob("*.json")]) == dated_before


@pytest.mark.anyio
async def test_json_parseable_but_wrong_container_type_is_rejected(tmp_path: Path) -> None:
    """Parseable JSON is not enough: {"ais": "whoops"} parses but yields an empty registry."""
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    state = _state_at(state_path, tmp_path)
    await state.save(
        ais=[{"id": "good", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[],
        titles=[],
    )
    await state_path.write_text('{"ais": "whoops"}', encoding="utf-8")

    snapshot = await _state_at(state_path, tmp_path).load()

    assert [a["id"] for a in snapshot["ais"]] == ["good"]


@pytest.mark.anyio
async def test_interrupted_write_leaves_previous_state_intact(tmp_path: Path) -> None:
    """Interrupted write: latest keeps the previous complete content and no partial file remains."""
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    state = _state_at(state_path, tmp_path)
    await state.save(
        ais=[{"id": "before", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[],
        titles=[],
    )
    good = await state_path.read_text(encoding="utf-8")

    # Fail the validation step to simulate an incomplete tmp write.
    with mock.patch("psi_agent.gateway._state._validate", return_value=(None, "simulated short write")):
        await state.save(
            ais=[{"id": "after", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
            sessions=[],
            titles=[],
        )

    assert await state_path.read_text(encoding="utf-8") == good
    assert [a["id"] for a in (await _state_at(state_path, tmp_path).load())["ais"]] == ["before"]
    # No leftover tmp and no dated copy that never took effect.
    assert [p.name async for p in state_path.parent.glob("*.tmp")] == []


@pytest.mark.anyio
async def test_restart_is_stable_after_recovery(tmp_path: Path) -> None:
    """Restart once more: the same recovered registry comes back."""
    state_path = anyio.Path(tmp_path) / "state" / "latest.json"
    state = _state_at(state_path, tmp_path)
    await state.save(
        ais=[{"id": "a1", "provider": "openai", "model": "m", "api_key": "k", "base_url": "u"}],
        sessions=[{"id": "s1", "ai_id": "a1", "workspace": "w", "agent": "p"}],
        titles=[],
    )
    await state_path.write_text("{", encoding="utf-8")

    first = await _state_at(state_path, tmp_path).load()
    # After recovery, saves go through normally; read again.
    await _state_at(state_path, tmp_path).save(ais=first["ais"], sessions=first["sessions"], titles=first["titles"])
    second = await _state_at(state_path, tmp_path).load()

    assert [a["id"] for a in second["ais"]] == [a["id"] for a in first["ais"]] == ["a1"]
    assert [s["id"] for s in second["sessions"]] == [s["id"] for s in first["sessions"]] == ["s1"]


def test_aim_get_socket_computes_for_unknown_id() -> None:
    socket = _socket_path("test", "ais", "unknown-id")
    if sys.platform == "win32":
        assert socket.startswith("\\\\.\\pipe\\")
    else:
        assert socket.endswith(".sock")
    assert "unknown-id" in socket
