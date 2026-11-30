"""SessionInfo.attention is read from Method job files the pack already writes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import cast

import anyio
import pytest
from anyio.to_thread import run_sync as run_sync_in_worker_thread

from psi_agent.gateway.server import _session_data
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._router_manager import RouterManager
from psi_agent.runtime._session_manager import (
    SessionInfo,
    SessionManager,
    _SessionEntry,
    method_attentions,
)


def _waiting(run_id: str, question: str, *, created_at: str | None = None) -> str:
    payload: dict[str, object] = {
        "status": "waiting_for_human",
        "run_id": run_id,
        "prepared_request": {"request_id": f"req-{run_id}", "question": question},
    }
    if created_at is not None:
        payload["created_at"] = created_at
    return json.dumps(payload)


@pytest.mark.anyio
async def test_every_waiting_question_is_listed_in_creation_order(tmp_path: Path) -> None:
    runs = anyio.Path(tmp_path) / ".psi" / "method" / "runs"
    await runs.mkdir(parents=True)
    # created_at order is the reverse of run_id order, so a run_id sort would fail.
    await (runs / "a.json").write_text(
        _waiting("a", "second", created_at="2026-11-02T10:00:00+00:00"), encoding="utf-8"
    )
    await (runs / "b.json").write_text(_waiting("b", "first", created_at="2026-11-01T10:00:00+00:00"), encoding="utf-8")
    await (runs / "done.json").write_text(
        json.dumps({"status": "completed", "run_id": "done", "prepared_request": None}),
        encoding="utf-8",
    )
    await (runs / "broken.json").write_text("{", encoding="utf-8")

    listed = await method_attentions(str(tmp_path))
    assert listed == [
        {
            "run_id": "b",
            "request_id": "req-b",
            "question": "first",
            "created_at": "2026-11-01T10:00:00+00:00",
        },
        {
            "run_id": "a",
            "request_id": "req-a",
            "question": "second",
            "created_at": "2026-11-02T10:00:00+00:00",
        },
    ]

    # Answering one clears only that one.
    await (runs / "b.json").write_text(
        json.dumps({"status": "completed", "run_id": "b", "prepared_request": None}),
        encoding="utf-8",
    )
    assert [item["run_id"] for item in await method_attentions(str(tmp_path))] == ["a"]


@pytest.mark.anyio
async def test_missing_created_at_falls_back_to_file_mtime_then_run_id(tmp_path: Path) -> None:
    runs = anyio.Path(tmp_path) / ".psi" / "method" / "runs"
    await runs.mkdir(parents=True)
    for name in ("a", "b", "c"):
        await (runs / f"{name}.json").write_text(_waiting(name, name), encoding="utf-8")
    # a is newest, b and c share the oldest mtime so run_id breaks the tie.
    for name, stamp in (("a", 2_000_000_000), ("b", 1_700_000_000), ("c", 1_700_000_000)):
        await run_sync_in_worker_thread(os.utime, str(runs / f"{name}.json"), (stamp, stamp))

    listed = await method_attentions(str(tmp_path))
    assert [item["run_id"] for item in listed] == ["b", "c", "a"]
    assert all(item["created_at"] for item in listed)


@pytest.mark.anyio
async def test_origin_session_id_is_passed_through_when_the_run_records_it(tmp_path: Path) -> None:
    runs = anyio.Path(tmp_path) / ".psi" / "method" / "runs"
    await runs.mkdir(parents=True)
    with_origin = json.loads(_waiting("a", "first", created_at="2026-11-01T00:00:00+00:00"))
    with_origin["origin_session_id"] = "session-a"
    await (runs / "a.json").write_text(json.dumps(with_origin), encoding="utf-8")
    await (runs / "b.json").write_text(
        _waiting("b", "second", created_at="2026-11-02T00:00:00+00:00"), encoding="utf-8"
    )
    listed = await method_attentions(str(tmp_path))
    assert listed[0]["origin_session_id"] == "session-a"
    assert "origin_session_id" not in listed[1], "legacy run files keep the old item shape"


@pytest.mark.anyio
async def test_empty_workspace_lists_nothing(tmp_path: Path) -> None:
    assert await method_attentions(str(tmp_path)) == []
    assert await method_attentions("  ") == []


@pytest.mark.anyio
async def test_legacy_run_directory_is_read(tmp_path: Path) -> None:
    runs = anyio.Path(tmp_path) / ".psi" / "fusion-flow" / "runs"
    await runs.mkdir(parents=True)
    await (runs / "old.json").write_text(_waiting("old", "legacy"), encoding="utf-8")
    listed = await method_attentions(str(tmp_path))
    assert [(item["run_id"], item["question"]) for item in listed] == [("old", "legacy")]


@pytest.mark.anyio
async def test_list_all_puts_the_question_on_the_session(tmp_path: Path) -> None:
    runs = anyio.Path(tmp_path) / ".psi" / "method" / "runs"
    await runs.mkdir(parents=True)
    await (runs / "a.json").write_text(
        _waiting("a", "Which file?", created_at="2026-11-01T00:00:00+00:00"), encoding="utf-8"
    )
    await (runs / "b.json").write_text(
        _waiting("b", "Which name?", created_at="2026-11-02T00:00:00+00:00"), encoding="utf-8"
    )
    manager = SessionManager(
        _aim=cast(AIManager, object()),
        _rm=cast(RouterManager, None),
        _prefix="gw",
        _tg=None,
    )
    info = SessionInfo(
        id="s1",
        backend_type="ai",
        backend_id="ai-1",
        workspace=str(tmp_path),
        channel_socket="sock",
    )
    with anyio.CancelScope() as scope:
        manager._entries[info.id] = _SessionEntry(scope=scope, info=info)
        listed = await manager.list_all()
    assert [item["run_id"] for item in listed[0].attentions] == ["a", "b"]
    # Legacy single field stays: the first list item, for old SPA builds.
    assert listed[0].attention == listed[0].attentions[0]
    assert listed[0].attention is not None
    assert listed[0].attention["question"] == "Which file?"
    assert listed[0].id == "s1"
    assert listed[0].workspace == str(tmp_path)


def test_sessions_payload_carries_both_fields() -> None:
    info = SessionInfo(
        id="s1",
        backend_type="ai",
        backend_id="ai-1",
        workspace="/w",
        channel_socket="sock",
    )
    info.attentions = [
        {"run_id": "a", "request_id": "req-a", "question": "q1", "created_at": "t1"},
        {"run_id": "b", "request_id": "req-b", "question": "q2", "created_at": "t2"},
    ]
    info.attention = info.attentions[0]
    data = _session_data(info)
    assert [item["run_id"] for item in data["attentions"]] == ["a", "b"]
    assert data["attention"]["run_id"] == "a"

    empty = SessionInfo(id="s2", backend_type="ai", backend_id="ai-1", workspace="/w", channel_socket="sock")
    empty_data = _session_data(empty)
    assert empty_data["attentions"] == []
    assert empty_data["attention"] is None
