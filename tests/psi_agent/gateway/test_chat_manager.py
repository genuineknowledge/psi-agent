from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
import pytest

from psi_agent._appdata import appdata_uploads_path
from psi_agent.runtime._chat_manager import ChatManager


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``Path.home()`` to *tmp_path*.

    ``_downloads_path`` resolves the home directory through ``Path.home()``,
    which reads ``USERPROFILE`` on Windows and ``HOME`` elsewhere - patching
    only ``HOME`` left these tests writing into the developer's real Downloads
    folder (and failing the location assertion on Windows).
    """
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


@pytest.mark.anyio
async def test__save_upload_writes_to_downloads(fake_home: Path) -> None:
    cm = ChatManager()

    record = await cm._save_upload("hello.png", b"payload")

    assert record.display_name == "hello.png"
    assert os.path.basename(record.path) == "hello.png"
    assert str(fake_home) in record.path
    assert await anyio.Path(record.path).read_bytes() == b"payload"
    assert record.size == len(b"payload")
    assert record.upload_id in record.path
    assert len(record.sha256) == 64


@pytest.mark.anyio
async def test__save_upload_same_name_keeps_both_copies(fake_home: Path) -> None:
    cm = ChatManager()

    first = await cm._save_upload("test.txt", b"A")
    second = await cm._save_upload("test.txt", b"B")

    assert first.upload_id != second.upload_id
    assert first.path != second.path
    assert os.path.basename(first.path) == "test.txt"
    assert os.path.basename(second.path) == "test.txt"
    assert await anyio.Path(first.path).read_bytes() == b"A"
    assert await anyio.Path(second.path).read_bytes() == b"B"
    assert str(fake_home) in first.path


@pytest.mark.anyio
async def test__save_upload_sanitizes_filename(fake_home: Path) -> None:
    cm = ChatManager()

    record = await cm._save_upload("../../evil.txt", b"x")

    assert os.path.basename(record.path) == "evil.txt"
    assert ".." not in record.path
    assert str(fake_home) in record.path
    assert await anyio.Path(record.path).exists()


@pytest.mark.anyio
async def test__record_upload_writes_the_session_ledger(tmp_path: Path) -> None:
    """An inbound file must be registered when it is saved; the download allowlist trusts only server-written records.

    Pairs with the line after ``_save_upload`` in ``chat.handle()``: without registration an uploaded
    attachment cannot be downloaded after a refresh, and an allowlist that user text could forge is no gate.
    """
    cm = ChatManager()
    appdata = str(tmp_path / "appdata")
    record = await cm._save_upload("a.pdf", b"payload")

    assert await cm._record_upload("s1", appdata, record) is True

    ledger = appdata_uploads_path(appdata, "s1")
    line = json.loads((await anyio.Path(ledger).read_text(encoding="utf-8")).strip())
    assert line["v"] == 2
    assert line["session_id"] == "s1"
    assert line["upload_id"] == record.upload_id
    assert line["path"] == record.path
    assert line["display_name"] == "a.pdf"
    assert line["sha256"] == record.sha256
    assert line["size"] == len(b"payload")
    # Append, not overwrite: one session can receive several files.
    second = await cm._save_upload("b.pdf", b"B")
    assert await cm._record_upload("s1", appdata, second) is True
    assert len((await anyio.Path(ledger).read_text(encoding="utf-8")).splitlines()) == 2
    # One file per session: another session's registry must not contain this path.
    assert not await anyio.Path(appdata_uploads_path(appdata, "s2")).exists()


@pytest.mark.anyio
async def test__record_upload_without_session_or_appdata_is_a_noop(tmp_path: Path) -> None:
    """With no session or no AppData, write nothing and do not raise: registration is best effort."""
    cm = ChatManager()
    record = await cm._save_upload("a.pdf", b"x")

    assert await cm._record_upload("", str(tmp_path), record) is False
    assert await cm._record_upload("s1", "", record) is False

    assert [str(p) async for p in anyio.Path(tmp_path).rglob("*.jsonl")] == []
