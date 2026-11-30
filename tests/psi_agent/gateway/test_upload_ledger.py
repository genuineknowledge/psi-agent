"""Upload ledger identity: only a v2 record is an identity.

The ledger is written by ``ChatManager`` at the moment bytes land on disk. The
download route must trust **records**, never a path string: a user can type
``[RECV:/etc/passwd]`` into the chat, and a path alone cannot say which upload,
which session, or which content it refers to.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from anyio import to_thread
from loguru import logger

from psi_agent._appdata import (
    UploadRecord,
    appdata_uploads_path,
    is_authorized_upload,
    is_upload_path,
    iter_upload_records,
    legacy_upload_disposition,
    parse_upload_record,
    upload_record_for_path,
    verify_upload_bytes,
)
from psi_agent.gateway.desktop._routes import _read_workspace_file
from psi_agent.gateway.desktop._workspace_manager import WorkspaceManager
from psi_agent.runtime import _chat_manager
from psi_agent.runtime._chat_manager import ChatManager


@pytest.fixture
def caplog_loguru() -> Iterator[list[str]]:
    messages: list[str] = []
    handler_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    yield messages
    logger.remove(handler_id)


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


def _v2_line(tmp_path: Path, *, session_id: str = "s1", upload_id: str = "a" * 32) -> str:
    path = tmp_path / "Downloads" / ".psi" / "2026-11-11" / upload_id / "a.pdf"
    return json.dumps(
        {
            "v": 2,
            "session_id": session_id,
            "upload_id": upload_id,
            "path": str(path),
            "display_name": "a.pdf",
            "sha256": "0" * 64,
            "size": 3,
            "created_at": "2026-11-11T10:00:00+08:00",
        }
    )


def test_parse_v2_record() -> None:
    raw = _v2_line(Path("/tmp"))
    record = parse_upload_record(raw)
    assert record is not None
    assert record.upload_id == "a" * 32
    assert record.display_name == "a.pdf"


def test_legacy_and_malformed_lines_are_not_trusted() -> None:
    # The pre-identity schema: a path is not enough to authorize anything.
    assert parse_upload_record('{"path": "/etc/passwd"}') is None
    assert parse_upload_record("not json") is None
    # A v2-shaped line with a missing/invalid id fails closed too.
    bad = json.loads(_v2_line(Path("/tmp")))
    bad["upload_id"] = "../../etc"
    assert parse_upload_record(json.dumps(bad)) is None


@pytest.mark.anyio
async def test_authorized_only_for_the_owning_session(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    cm = ChatManager()
    record = await cm._save_upload("a.pdf", b"abc")
    assert await cm._record_upload("s1", appdata, record) is True

    assert await is_authorized_upload(appdata_root=appdata, session_id="s1", requested_path=record.path)
    # Another session's id must not inherit this record.
    assert not await is_authorized_upload(appdata_root=appdata, session_id="s2", requested_path=record.path)
    # A different file must not ride on the same record.
    other = await cm._save_upload("a.pdf", b"xyz")
    assert not await is_authorized_upload(appdata_root=appdata, session_id="s1", requested_path=other.path)


@pytest.mark.anyio
async def test_legacy_record_file_is_not_authorized(tmp_path: Path) -> None:
    appdata = tmp_path / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    target = tmp_path / "Downloads" / ".psi" / "2026-11-11" / "legacy" / "a.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")
    await ledger.write_text(json.dumps({"path": str(target)}) + "\n", encoding="utf-8")

    assert not await is_authorized_upload(appdata_root=str(appdata), session_id="s1", requested_path=str(target))
    assert await upload_record_for_path(appdata_root=str(appdata), session_id="s1", path=str(target)) is None


@pytest.mark.anyio
async def test_legacy_located_file_opens_and_missing_file_explains(fake_home: Path) -> None:
    appdata = fake_home / "appdata"
    target = fake_home / "Downloads" / ".psi" / "legacy" / "legacy.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"OLD")
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    await ledger.write_text(json.dumps({"path": str(target)}) + "\n", encoding="utf-8")
    assert (
        await legacy_upload_disposition(appdata_root=str(appdata), session_id="s1", requested_path=str(target))
        == "located"
    )
    assert not await is_authorized_upload(appdata_root=str(appdata), session_id="s1", requested_path=str(target))

    class _Sessions:
        def get_workspace(self, _session_id: str) -> str:
            return ""

    app = web.Application()
    app["wm"] = WorkspaceManager()
    app["sm"] = _Sessions()
    app["appdata"] = str(appdata)
    opened = await _read_workspace_file(
        make_mocked_request("GET", f"/workspace/file?path={target}&session_id=s1", app=app)
    )
    assert opened.status == 200
    body = json.loads(opened.text or "")
    assert base64.b64decode(body["data"]) == b"OLD"

    target.unlink()
    assert (
        await legacy_upload_disposition(appdata_root=str(appdata), session_id="s1", requested_path=str(target))
        == "unverifiable"
    )
    missing = await _read_workspace_file(
        make_mocked_request("GET", f"/workspace/file?path={target}&session_id=s1", app=app)
    )
    assert missing.status == 403
    assert "cannot be verified" in (missing.text or "")
    # A machine-readable code, so the UI can say "original cannot be checked" instead of
    # a bare refusal. A session that never owned the path keeps the plain 403.
    assert json.loads(missing.text or "")["code"] == "upload_unverifiable"

    other = await _read_workspace_file(
        make_mocked_request("GET", f"/workspace/file?path={target}&session_id=s2", app=app)
    )
    assert other.status == 403
    assert "not an authorized upload" in (other.text or "")
    assert "code" not in json.loads(other.text or "")


@pytest.mark.anyio
async def test_record_lookup_returns_the_identity_for_retry(tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    cm = ChatManager()
    record = await cm._save_upload("retry.pdf", b"payload")
    assert await cm._record_upload("s1", appdata, record) is True

    found = await upload_record_for_path(appdata_root=appdata, session_id="s1", path=record.path)
    assert found is not None
    assert found.upload_id == record.upload_id
    assert found.sha256 == record.sha256


def test_upload_path_is_confined_to_downloads_psi(fake_home: Path) -> None:
    inside = fake_home / "Downloads" / ".psi" / "2026-11-11" / ("b" * 32) / "a.pdf"
    outside = fake_home / "Documents" / "a.pdf"
    assert is_upload_path(str(inside))
    assert not is_upload_path(str(outside))
    # Traversal out of the uploads directory is not an upload path either.
    assert not is_upload_path(str(fake_home / "Downloads" / ".psi" / ".." / ".." / "secret.txt"))


class _NoopChannel:
    """Stands in for ``ChannelCore``: the upload tests stop at the file/ledger step."""

    def __init__(self, **_kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _NoopChannel:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def post(self, _chunks: object, *, approvals: bool = False) -> AsyncIterator[object]:
        for item in ():
            yield item


async def _count_files(root: Path) -> int:
    return len([p async for p in anyio.Path(root).rglob("*") if await p.is_file()])


async def _ledger_records(appdata: Path, session_id: str) -> list[Any]:
    ledger = appdata_uploads_path(str(appdata), session_id)
    try:
        text = await ledger.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _blob(name: str, payload: bytes) -> dict[str, Any]:
    return {"type": "blob", "name": name, "data": base64.b64encode(payload).decode()}


@pytest.mark.anyio
async def test_failed_ledger_write_removes_the_orphan_file(fake_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ledger write that fails must not leave bytes nobody can ever authorize."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    real_open = anyio.Path.open

    async def failing_ledger_open(self: anyio.Path, *args: Any, **kwargs: Any) -> Any:
        if self.suffix == ".jsonl":
            raise OSError("disk full")
        return await real_open(self, *args, **kwargs)

    monkeypatch.setattr(anyio.Path, "open", failing_ledger_open)

    events = [
        event
        async for event in ChatManager().handle(
            "sock", {"chunks": [_blob("a.pdf", b"payload")]}, session_id="s1", appdata_root=str(fake_home / "appdata")
        )
    ]

    # Not a silent continue: the chat request is told the upload failed.
    assert [e["type"] for e in events] == ["error"]
    assert "a.pdf" in events[0]["error"]
    # The bytes that were just written are gone, and so is their per-upload directory.
    assert await _count_files(fake_home / "Downloads") == 0
    upload_dirs = [p async for p in anyio.Path(fake_home / "Downloads" / ".psi").glob("*/*") if await p.is_dir()]
    assert upload_dirs == []


@pytest.mark.anyio
async def test_cancelled_upload_before_the_ledger_line_removes_the_file(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling between "bytes on disk" and "ledger line" must not strand the bytes."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)

    async def hang(_self: Any, _session_id: str, _appdata_root: str, _record: Any) -> bool:
        await anyio.sleep_forever()
        return True

    monkeypatch.setattr(ChatManager, "_record_upload", hang)

    async def drive() -> None:
        async for _ in ChatManager().handle(
            "sock", {"chunks": [_blob("a.pdf", b"x")]}, session_id="s1", appdata_root=str(fake_home / "appdata")
        ):
            pass

    with anyio.move_on_after(0.2):
        await drive()
    assert await _count_files(fake_home / "Downloads") == 0


@pytest.mark.anyio
async def test_concurrent_uploads_leave_no_orphans(fake_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two same-named uploads at once: every byte on disk has exactly one ledger record."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    appdata = fake_home / "appdata"

    async def upload(payload: bytes) -> None:
        async for _ in ChatManager().handle(
            "sock", {"chunks": [_blob("same.txt", payload)]}, session_id="s1", appdata_root=str(appdata)
        ):
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(upload, b"AAAA")
        tg.start_soon(upload, b"BBBBBB")

    records = await _ledger_records(appdata, "s1")
    assert len(records) == 2
    assert await _count_files(fake_home / "Downloads" / ".psi") == len(records)
    assert {r["size"] for r in records} == {4, 6}
    assert len({r["path"] for r in records}) == 2


@pytest.mark.anyio
async def test_concurrent_uploads_with_one_ledger_failure_leave_no_orphans(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    appdata = fake_home / "appdata"
    real_open = anyio.Path.open
    failed = False

    async def fail_first_ledger_open(self: anyio.Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal failed
        if self.suffix == ".jsonl" and not failed:
            failed = True
            raise OSError("disk full")
        return await real_open(self, *args, **kwargs)

    monkeypatch.setattr(anyio.Path, "open", fail_first_ledger_open)
    errors: list[dict[str, Any]] = []

    async def upload(payload: bytes) -> None:
        async for event in ChatManager().handle(
            "sock", {"chunks": [_blob("same.txt", payload)]}, session_id="s1", appdata_root=str(appdata)
        ):
            if event["type"] == "error":
                errors.append(event)

    async with anyio.create_task_group() as tg:
        tg.start_soon(upload, b"AAAA")
        tg.start_soon(upload, b"BBBBBB")

    records = await _ledger_records(appdata, "s1")
    assert len(errors) == 1
    assert len(records) == 1
    assert await _count_files(fake_home / "Downloads" / ".psi") == 1


@pytest.mark.anyio
async def test_upload_without_session_keeps_its_file_by_design(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No session / AppData means "do not record", not "failed": the file stays."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    events = [e async for e in ChatManager().handle("sock", {"chunks": [_blob("a.pdf", b"x")]})]
    assert events == []
    assert await _count_files(fake_home / "Downloads" / ".psi") == 1


@pytest.mark.anyio
async def test_failed_byte_write_leaves_no_partial_file(fake_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write that dies midway must not strand a partial file with no record."""

    real_write_bytes = anyio.Path.write_bytes

    async def partial_write(self: anyio.Path, data: bytes) -> int:
        await real_write_bytes(self, data[:1])
        raise OSError("no space left")

    monkeypatch.setattr(anyio.Path, "write_bytes", partial_write)
    with pytest.raises(OSError, match="no space"):
        await ChatManager()._save_upload("a.pdf", b"payload")
    assert await _count_files(fake_home / "Downloads") == 0


def _run_slowly(method: Callable[..., Any], *args: Any) -> Any:
    """Runs in a worker thread, so the cancel lands while the thread is mid-call."""
    time.sleep(0.2)
    return method(*args)


@pytest.mark.anyio
@pytest.mark.parametrize("op", ["write", "aclose"])
async def test_cancel_during_ledger_write_or_close_keeps_file_and_record_together(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The append and "recorded" are one step: a cancel that lands while the ledger
    line is being written or its handle closed must not delete a file whose line
    already landed (a ghost record), nor keep a file whose line did not."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    appdata = fake_home / "appdata"
    real = getattr(anyio.AsyncFile, op)
    entered = anyio.Event()

    async def slowed(self: anyio.AsyncFile, *args: Any) -> Any:
        fp = self.wrapped
        if str(getattr(fp, "name", "")).endswith(".jsonl"):
            entered.set()
            return await to_thread.run_sync(_run_slowly, getattr(fp, "write" if op == "write" else "close"), *args)
        return await real(self, *args)

    monkeypatch.setattr(anyio.AsyncFile, op, slowed)

    async def drive() -> None:
        async for _ in ChatManager().handle(
            "sock", {"chunks": [_blob("a.pdf", b"x")]}, session_id="s1", appdata_root=str(appdata)
        ):
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(drive)
        with anyio.fail_after(5):
            await entered.wait()
        tg.cancel_scope.cancel()

    records = await _ledger_records(appdata, "s1")
    # Whatever the ledger says, the bytes agree with it.
    assert await _count_files(fake_home / "Downloads" / ".psi") == len(records)
    for record in records:
        assert await anyio.Path(record["path"]).exists()
    # The line is written by the time the worker thread returns, so it must survive.
    assert len(records) == 1


@pytest.mark.anyio
async def test_partial_trailing_ledger_fragment_does_not_corrupt_the_next_row(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous append that died mid-line leaves a fragment without a newline. The
    next upload must start on a fresh line instead of gluing onto it."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    first = _v2_line(fake_home, session_id="s1", upload_id="b" * 32)
    await ledger.write_bytes(first.encode() + b'\n{"v": 2, "session_id": "s1", "upload_id": "ab')

    async for _ in ChatManager().handle(
        "sock", {"chunks": [_blob("n.txt", b"new")]}, session_id="s1", appdata_root=str(appdata)
    ):
        pass

    found = [record async for record in iter_upload_records(ledger)]
    assert found[0].upload_id == "b" * 32
    assert len(found) == 2
    assert found[1].display_name == "n.txt"
    assert await anyio.Path(found[1].path).exists()
    assert (await ledger.read_bytes()).endswith(b"\n")


@pytest.mark.anyio
async def test_reader_skips_an_unterminated_final_line(fake_home: Path) -> None:
    """A final line with no newline may be a half-written append: never trust it."""
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    legacy = anyio.Path(fake_home / "Downloads" / ".psi" / "legacy" / "old.txt")
    await legacy.parent.mkdir(parents=True)
    await legacy.write_bytes(b"OLD")

    await ledger.write_text(_v2_line(fake_home), encoding="utf-8")  # no trailing newline
    assert [record async for record in iter_upload_records(ledger)] == []
    await ledger.write_text(_v2_line(fake_home) + "\n", encoding="utf-8")
    assert len([record async for record in iter_upload_records(ledger)]) == 1

    await ledger.write_text(json.dumps({"path": str(legacy)}), encoding="utf-8")
    assert (
        await legacy_upload_disposition(appdata_root=str(appdata), session_id="s1", requested_path=str(legacy))
        == "absent"
    )


@pytest.mark.anyio
async def test_short_ledger_write_is_an_upload_failure_and_cleans_up(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``write()`` may accept fewer bytes than asked without raising. A half line is not a
    record: the upload must fail and take its bytes with it."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    appdata = fake_home / "appdata"
    real_write = anyio.AsyncFile.write

    async def short_write(self: anyio.AsyncFile, data: Any) -> int:
        if str(getattr(self.wrapped, "name", "")).endswith(".jsonl"):
            await real_write(self, data[: len(data) // 2])
            return len(data) // 2
        return await real_write(self, data)

    monkeypatch.setattr(anyio.AsyncFile, "write", short_write)

    events = [
        e
        async for e in ChatManager().handle(
            "sock", {"chunks": [_blob("a.pdf", b"payload")]}, session_id="s1", appdata_root=str(appdata)
        )
    ]
    assert [e["type"] for e in events] == ["error"]
    assert await _count_files(fake_home / "Downloads" / ".psi") == 0
    # The half line is not left for the next writer to trip over either.
    ledger = appdata_uploads_path(str(appdata), "s1")
    assert not await ledger.exists() or (await ledger.read_bytes()) in (b"",)


@pytest.mark.anyio
async def test_writer_truncates_an_unterminated_tail_before_appending(fake_home: Path) -> None:
    """The tail after the last newline is an append that died midway: the next append
    drops it (under the writer lock) instead of keeping a garbage row between records."""
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    good = _v2_line(fake_home, session_id="s1", upload_id="c" * 32).encode()
    await ledger.write_bytes(good + b"\n" + b'{"v": 2, "upload_id": "dd')

    cm = ChatManager()
    record = await cm._save_upload("n.txt", b"new")
    next_id = record.upload_id
    assert await cm._record_upload("s1", str(appdata), record) is True

    raw = await ledger.read_bytes()
    assert b'"dd' not in raw
    assert raw.startswith(good + b"\n")
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 2
    assert [r.upload_id async for r in iter_upload_records(ledger)] == ["c" * 32, next_id]


@pytest.mark.anyio
async def test_tail_cut_inside_a_utf8_character_is_dropped_not_decoded(fake_home: Path) -> None:
    """A tail cut inside a multi-byte character is invalid UTF-8. The earlier rows still
    read, and the next append still lands on a clean line."""
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    good = _v2_line(fake_home, session_id="s1", upload_id="e" * 32).encode()
    cut = '{"v": 2, "display_name": "报'.encode()[:-1]  # the last byte of a 3-byte character is gone
    with pytest.raises(UnicodeDecodeError):
        cut.decode("utf-8")
    await ledger.write_bytes(good + b"\n" + cut)

    assert [r.upload_id async for r in iter_upload_records(ledger)] == ["e" * 32]

    cm = ChatManager()
    record = await cm._save_upload("n.txt", b"new")
    assert await cm._record_upload("s1", str(appdata), record) is True
    found = [r async for r in iter_upload_records(ledger)]
    assert found[0].upload_id == "e" * 32
    assert found[1].display_name == "n.txt"
    assert (await ledger.read_bytes()).count(b"\n") == 2


@pytest.mark.anyio
async def test_an_undecodable_middle_row_is_skipped_with_a_warning_not_the_whole_ledger(
    fake_home: Path, caplog_loguru: list[str]
) -> None:
    """One bad row (invalid UTF-8) must not take the rest of the ledger down with it."""
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    a = _v2_line(fake_home, session_id="s1", upload_id="a" * 32).encode()
    b = _v2_line(fake_home, session_id="s1", upload_id="b" * 32).encode()
    await ledger.write_bytes(a + b"\n" + b'{"display_name": "\xff\xfe"}\n' + b + b"\n")

    assert [r.upload_id async for r in iter_upload_records(ledger)] == ["a" * 32, "b" * 32]
    assert any("undecodable" in m for m in caplog_loguru)


@pytest.mark.anyio
async def test_parseable_unterminated_row_is_not_trusted_and_not_extended(fake_home: Path) -> None:
    """A last row that parses but has no newline may still be a half-finished append."""
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    await ledger.write_bytes(_v2_line(fake_home, session_id="s1", upload_id="f" * 32).encode())  # no "\n"

    assert [r async for r in iter_upload_records(ledger)] == []

    cm = ChatManager()
    record = await cm._save_upload("n.txt", b"new")
    assert await cm._record_upload("s1", str(appdata), record) is True
    found = [r async for r in iter_upload_records(ledger)]
    # The unterminated row stays untrusted: it was dropped, not promoted by appending "\n".
    assert [r.display_name for r in found] == ["n.txt"]


@pytest.mark.anyio
async def test_concurrent_appends_on_a_dirty_tail_do_not_interleave(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two appends racing on a ledger that ends in a fragment: the tail is cut once, both
    rows land whole."""
    monkeypatch.setattr(_chat_manager, "ChannelCore", _NoopChannel)
    appdata = fake_home / "appdata"
    ledger = appdata_uploads_path(str(appdata), "s1")
    await ledger.parent.mkdir(parents=True)
    await ledger.write_bytes(b'{"v": 2, "upload_id": "zz')

    async def upload(payload: bytes) -> None:
        async for _ in ChatManager().handle(
            "sock", {"chunks": [_blob("same.txt", payload)]}, session_id="s1", appdata_root=str(appdata)
        ):
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(upload, b"AAAA")
        tg.start_soon(upload, b"BBBBBB")

    found = [r async for r in iter_upload_records(ledger)]
    assert sorted(r.size for r in found) == [4, 6]
    assert (await ledger.read_bytes()).count(b"\n") == 2


@pytest.mark.anyio
async def test_verify_upload_bytes_streams_large_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 40 MiB upload is hashed in chunks of at most 1 MiB; never one whole-file read."""
    chunk = b"0123456789abcdef" * (64 * 1024)  # 1 MiB
    target = tmp_path / "big.bin"
    digest = hashlib.sha256()
    with target.open("wb") as handle:
        for _ in range(40):
            handle.write(chunk)
            digest.update(chunk)
    record = UploadRecord(
        upload_id="a" * 32,
        path=str(target),
        display_name="big.bin",
        sha256=digest.hexdigest(),
        size=40 * 1024 * 1024,
        created_at="2026-11-11T10:00:00+08:00",
        session_id="s1",
    )

    sizes: list[int] = []
    original = anyio.AsyncFile.read

    async def counting_read(self: anyio.AsyncFile, size: int = -1) -> bytes:
        sizes.append(size)
        return await original(self, size)

    monkeypatch.setattr(anyio.AsyncFile, "read", counting_read)

    assert await verify_upload_bytes(record) == "ok"
    assert sizes, "the file was never read through AsyncFile.read"
    assert all(0 < size <= 1024 * 1024 for size in sizes), sizes
