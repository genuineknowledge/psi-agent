from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any

import anyio
from loguru import logger

from psi_agent._appdata import UploadRecord, appdata_uploads_path, uploads_root_dir
from psi_agent.channel._core import ChannelCore
from psi_agent.channel._types import FileChunk, InputChunk, ReasoningChunk, TextChunk

#: One lock per ledger path, so appends to the same session ledger never overlap in this process.
_LEDGER_LOCKS: dict[str, anyio.Lock] = {}


def _ledger_lock(path: str) -> anyio.Lock:
    return _LEDGER_LOCKS.setdefault(path, anyio.Lock())


class ChatManager:
    async def handle(
        self,
        channel_socket: str,
        body: dict[str, Any],
        *,
        session_id: str = "",
        appdata_root: str = "",
    ) -> AsyncGenerator[dict[str, Any]]:
        """Send chat chunks to a Session and yield SSE-ready dicts.

        Args:
            channel_socket: The Session channel socket path.
            body: A dict with key ``"chunks"`` mapping to a list of chunk
                objects. Each chunk has a ``"type"`` field:

                - ``{"type": "text", "text": "..."}`` — a text message
                - ``{"type": "blob", "name": "...", "data": "<base64>"}``
                  — an inline binary (decoded and persisted to
                  ``~/Downloads/.psi/<date>/<id>/``)

                ``"approvals": True`` says the caller answers tool approval requests.
            session_id: Session these chunks belong to. Used **only** to append inbound
                files to that session's upload ledger; empty simply means "do not
                record", which is the honest behaviour for callers that have no session.
            appdata_root: AppData root for the ledger (see :func:`_record_upload`).

        Yields:
            Dicts suitable for SSE output:

            - ``{"type": "text", "text": "..."}``
            - ``{"type": "reasoning", "text": "...", "kind":
              "thinking"|"tool_call"|"tool_result"?, "tool_name": "..."?,
              "tool_args": "<json>"?}``
            - ``{"type": "blob", "name": "...", "data": "<base64>"}``
            - ``{"type": "error", "error": "..."}`` — on blob read failure
        """
        chunks: list[InputChunk] = []

        raw_chunks = body.get("chunks", [])
        if not isinstance(raw_chunks, list):
            raw_chunks = []
        for c in raw_chunks:
            if not isinstance(c, dict):
                continue
            t = c.get("type")
            match t:
                case "text":
                    text = c.get("text")
                    if isinstance(text, str):
                        chunks.append(TextChunk(text=text))
                case "blob":
                    data_b64 = c.get("data")
                    if not isinstance(data_b64, str):
                        continue
                    try:
                        data = base64.b64decode(data_b64)
                    except ValueError as e:
                        logger.warning(f"Skipping invalid base64 blob: {e!r}")
                        continue
                    record = await self._save_upload(c.get("name", "file.bin"), data)
                    # The bytes are on disk but not yet authorized by any ledger line.
                    # ``_record_upload`` shields its own open/write/close, so the line is
                    # either fully appended or not at all, and ``recorded`` is set with no
                    # await between the append returning and the flag (a cancel is only
                    # delivered at an await). Anything that stops this block before then
                    # takes the bytes with it: an unrecorded upload can never be opened
                    # again by anyone, and a recorded one must never lose its file.
                    recorded = False
                    ledger_error: OSError | None = None
                    try:
                        await self._record_upload(session_id, appdata_root, record)
                        recorded = True
                    except OSError as e:
                        ledger_error = e
                    finally:
                        if not recorded:
                            await self._discard_upload(record)
                    if ledger_error is not None:
                        logger.warning(
                            f"Upload {record.display_name!r} rejected for session {session_id!r}: "
                            f"ledger write failed ({ledger_error!r}); removed {record.path!r}"
                        )
                        yield {
                            "type": "error",
                            "error": f"Could not save the upload {record.display_name!r}: {ledger_error}. "
                            "It was not sent; please attach it again.",
                        }
                        return
                    chunks.append(FileChunk(path=record.path))
                case _:
                    raise ValueError(f"Unknown chunk type: {t!r}")
            logger.debug(f"Inbound chunk type={t!r} (total {len(chunks)})")

        logger.info(f"Chat: posting {len(chunks)} chunk(s) to {channel_socket!r}")
        async with ChannelCore(session_socket=channel_socket, interval=0.0) as core:
            async for chunk in core.post(chunks, approvals=body.get("approvals") is True):
                if isinstance(chunk, TextChunk):
                    yield {"type": "text", "text": chunk.text}
                elif isinstance(chunk, ReasoningChunk):
                    event: dict[str, Any] = {"type": "reasoning", "text": chunk.text}
                    if chunk.kind:
                        event["kind"] = chunk.kind
                    # Forward the name and the arguments along with it. With
                    # only ``kind`` forwarded, the consumer (desktop) knows
                    # "this is a tool call" but not which tool, so it can only
                    # show fallback text -- and these two fields travel all the
                    # way from the session to here, only to be dropped on the
                    # last hop.
                    if chunk.tool_name:
                        event["tool_name"] = chunk.tool_name
                    if chunk.tool_args:
                        event["tool_args"] = chunk.tool_args
                    yield event
                elif isinstance(chunk, FileChunk):
                    yield await self._file_blob(chunk.path)

    async def _save_upload(self, name: str, data: bytes) -> UploadRecord:
        """Persist an inbound file under ~/Downloads/.psi/{date}/{id}/ and return its record.

        The displayed filename stays the caller's basename. Each upload gets its own
        directory, so a later file with the same name does not replace an earlier one.
        Used for both multipart uploads and inline base64 blobs. Files are kept.

        The returned ``UploadRecord`` is the **stable identity** the download route
        authorizes against: a path string alone is not enough, because a later
        same-named upload would be indistinguishable from this one.
        """
        upload_id = uuid.uuid4().hex
        path = self._downloads_path(name, upload_id=upload_id)
        await anyio.Path(path).parent.mkdir(parents=True, exist_ok=True)
        written = False
        try:
            await anyio.Path(path).write_bytes(data)
            written = True
        finally:
            if not written:
                # A failed or cancelled write can leave a partial file nobody holds a record of.
                await self._remove_upload_files(path)
        logger.debug(f"Saved inbound file to {path} ({len(data)} bytes)")
        return UploadRecord(
            upload_id=upload_id,
            path=path,
            display_name=os.path.basename(name),
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )

    @staticmethod
    async def _remove_upload_files(path: str) -> None:
        """Delete one upload's file and its per-upload directory (best-effort, cancel-shielded).

        Each upload owns its ``{date}/{upload_id}/`` directory, so removing the directory
        never touches another upload. The date directory is left alone: it is shared.
        """
        with anyio.CancelScope(shield=True):
            target = anyio.Path(path)
            try:
                await target.unlink(missing_ok=True)
                await target.parent.rmdir()
            except OSError as e:
                logger.warning(f"Could not remove orphan upload {path!r}: {e!r}")

    async def _discard_upload(self, record: UploadRecord) -> None:
        await self._remove_upload_files(record.path)
        logger.debug(f"Discarded unrecorded upload {record.upload_id} ({record.path})")

    @staticmethod
    def _downloads_path(name: str, *, upload_id: str | None = None) -> str:
        date = datetime.now().strftime("%Y-%m-%d")
        base = os.path.join(str(uploads_root_dir()), date, upload_id or uuid.uuid4().hex)
        return os.path.join(base, os.path.basename(name))

    async def _record_upload(self, session_id: str, appdata_root: str, record: UploadRecord) -> bool:
        """Append *record* to this session's inbound-file ledger; return whether it landed.

        The ledger is the **only** source of truth for "this file is a deliverable of
        this session", so it must be written by the side that just put the bytes on
        disk. Deriving it from the history text (``[RECV:…]`` markers) would make the
        whitelist user-controlled: typing a marker naming any server file would be
        enough to download it.

        ``False`` means "nothing to record against" (no session or no AppData): the
        caller keeps the file, since the upload was never meant to be tracked.

        A ledger write that **fails** raises ``OSError``; it is not swallowed. A file with
        no ledger line can never be authorized again, so keeping it is an orphan, and
        the caller removes the bytes and tells the chat request the upload failed
        (``handle``). Earlier versions logged and carried on, which left exactly those
        orphans behind and let the turn run with an attachment the UI could not reopen.
        """
        if not session_id or not appdata_root:
            return False
        target = appdata_uploads_path(appdata_root, session_id)
        stored = dataclasses.replace(record, session_id=session_id)
        line = json.dumps(stored.to_json(), ensure_ascii=False).encode("utf-8") + b"\n"
        await target.parent.mkdir(parents=True, exist_ok=True)
        # Deliberate: the whole append (lock, read tail, truncate, write, close) is ONE shielded
        # step. A cancel that lands inside must not leave a line the caller then deletes the
        # file for (ghost record), and a text-mode handle buffers until close, so a cancel that
        # skipped the close would lose the line. ``buffering=0`` makes the single ``write``
        # below the append itself.
        with anyio.CancelScope(shield=True):
            # One writer per ledger file in this process. The unterminated tail is cut and the
            # row appended under the same lock, so two uploads cannot both trim and interleave.
            async with _ledger_lock(str(target)), await target.open("ab+", buffering=0) as handle:
                start = await self._terminated_length(handle)
                end = await handle.seek(0, os.SEEK_END)
                if start < end:
                    # Bytes after the last newline are an append that died midway (it may be
                    # cut inside a UTF-8 character). Drop them: never keep a row we cannot trust.
                    logger.warning(f"Dropping {end - start}-byte unterminated tail of {str(target)!r}")
                    await handle.truncate(start)
                await handle.seek(start)
                written = await handle.write(line)
                if written != len(line):
                    # ``write`` may accept fewer bytes than asked without raising. A half row is
                    # not a record: take it back out and fail the upload (``handle`` cleans up).
                    await handle.truncate(start)
                    raise OSError(f"short write to the upload ledger ({written} of {len(line)} bytes)")
        return True

    @staticmethod
    async def _terminated_length(handle: Any) -> int:
        """Offset just past the last ``\\n`` in *handle* (0 when there is none)."""
        await handle.seek(0)
        data = await handle.read()
        return data.rfind(b"\n") + 1

    async def _file_blob(self, path: str) -> dict[str, str]:
        try:
            content = await anyio.Path(path).read_bytes()
            name = os.path.basename(path)
            return {
                "type": "blob",
                "name": name,
                "data": base64.b64encode(content).decode(),
                # Absolute path so spa-v2 can offer "show in folder" without waiting for /history.
                "path": str(path).replace("\\", "/"),
            }
        except Exception as e:
            logger.warning(f"Failed to read file blob {path!r}: {e!r}")
            return {"type": "error", "error": str(e)}
