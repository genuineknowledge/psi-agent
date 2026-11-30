"""``trigger_manage`` create writes ``raw_event`` only when the caller passes one.

The raw fallback match is narrower-or-equal to the normalized one only when
``raw_filter`` comes with it, so the pack must not invent a platform type the
caller never asked for.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import anyio
import pytest
import yaml

from psi_agent.session.runtime_context import path_scope

# ``conftest`` puts ``agents/desktop/tools`` on ``sys.path``.
tm = importlib.import_module("trigger_manage")


async def _create(agent: Path, event: str, raw_event: str = "") -> dict[str, object]:
    with path_scope(workspace=str(agent), agent=str(agent)):
        out = await tm.trigger_manage(
            action="create",
            trigger_name="t1",
            event=event,
            raw_event=raw_event,
            filter='{"match":"all"}',
            raw_filter='{"match":"all"}',
            fire="prompt",
            content="say hello",
        )
    assert not out.startswith("[Error]"), out
    text = await anyio.Path(agent / "triggers" / "t1" / "TRIGGER.md").read_text(encoding="utf-8")
    header = text.split("---", 2)[1]
    return yaml.safe_load(header)


@pytest.mark.anyio
async def test_create_keeps_explicit_raw_event(tmp_path: Path) -> None:
    header = await _create(tmp_path, "chat.member_added", raw_event="platform.member.added_v1")
    assert header["event"] == "chat.member_added"
    assert header["raw_event"] == "platform.member.added_v1"


@pytest.mark.anyio
async def test_create_without_raw_event_writes_none(tmp_path: Path) -> None:
    header = await _create(tmp_path, "example.custom.thing_happened")
    assert "raw_event" not in header
