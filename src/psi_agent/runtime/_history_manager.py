from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import anyio
from loguru import logger

from psi_agent._appdata import (
    appdata_approval_path,
    appdata_history_path,
    legacy_history_path,
    resolve_appdata_root,
    resolve_history_read_path,
)
from psi_agent.session.history_display import (
    KIND_CHAT,
    RETRY_DRAFT_KEY,
    STOPPED_BY_USER,
    TURN_EFFECTS_KEY,
    TURN_STOPPED_KEY,
    extract_recv_paths,
    extract_send_paths,
    is_displayable_chat_message,
    max_thinking_ms,
    message_created_at,
    message_kind,
    message_thinking_ms,
    strip_transfer_markers,
    wire_role,
)


def _merge_reasoning(existing: object, extra: str) -> str:
    parts: list[str] = []
    if isinstance(existing, str) and existing.strip():
        parts.append(existing.strip())
    if extra.strip():
        parts.append(extra.strip())
    return "\n".join(parts)


def _tool_calls_payload(msg: dict[str, object]) -> list[dict[str, str]]:
    """Project JSONL ``tool_calls`` to ``[{name, arguments}, …]`` for SPA tool UI.

    Session streams ``[Tool Call:…]`` only on the live SSE; JSONL keeps structured
    ``tool_calls``. History exposes them as a separate ``tools`` field — never
    stuffed into ``reasoning``.
    """
    raw = msg.get("tool_calls")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for tc in raw:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        args = fn.get("arguments", "{}")
        if not isinstance(args, str):
            args = "{}"
        out.append({"name": name.strip(), "arguments": args})
    return out


def _extend_tools(existing: object, extra: list[dict[str, str]]) -> list[dict[str, str]]:
    base: list[dict[str, str]] = []
    if isinstance(existing, list):
        for item in existing:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            arguments = item.get("arguments")
            if isinstance(name, str) and isinstance(arguments, str):
                base.append({"name": name, "arguments": arguments})
    base.extend(extra)
    return base


def _attach_process(
    row: dict[str, object],
    *,
    reasoning: str,
    tools: list[dict[str, str]],
) -> None:
    if reasoning:
        row["reasoning"] = reasoning
    if tools:
        row["tools"] = tools


def _attach_timing(
    row: dict[str, object],
    *,
    created_at: str | None,
    thinking_ms: int | None,
) -> None:
    if created_at:
        row["created_at"] = created_at
    if thinking_ms is not None:
        row["thinking_ms"] = thinking_ms


def _attach_stopped(row: dict[str, object], msg: dict[str, object]) -> None:
    """Carry the user-stop marker over to the projected row.

    The SPA's turn normaliser looks for ``stopped`` on a message to tell "the
    user stopped this one" apart from "the reply never arrived"; without this
    the marker would live only in the JSONL and a refresh would render a
    stopped turn as an ordinary (or failed) one.
    """
    if msg.get(TURN_STOPPED_KEY) == STOPPED_BY_USER:
        row["stopped"] = True


def _attach_effects(row: dict[str, object], msg: dict[str, object]) -> None:
    """Carry the effects / retry draft over to the projected user row.

    These keys are display-only in the JSONL (the model must not read them on the
    next turn), but they are exactly what the SPA needs after a refresh: what the
    failed turn already did, and an editable draft whose attachments are named by
    upload id rather than by an in-memory ``File``.
    """
    effects = msg.get(TURN_EFFECTS_KEY)
    if isinstance(effects, list) and effects:
        row[TURN_EFFECTS_KEY] = effects
    draft = msg.get(RETRY_DRAFT_KEY)
    if isinstance(draft, dict) and draft:
        row[RETRY_DRAFT_KEY] = draft


def _merge_timing_into(prev: dict[str, object], msg: dict[str, object]) -> None:
    """Later assistant rows win for both created_at and thinking_ms."""
    incoming_at = message_created_at(msg)
    if incoming_at:
        prev["created_at"] = incoming_at
    merged_ms = max_thinking_ms(prev.get("thinking_ms"), message_thinking_ms(msg))
    if merged_ms is not None:
        prev["thinking_ms"] = merged_ms


class HistoryManager:
    def __init__(self) -> None:
        self._approval_locks: dict[str, anyio.Lock] = {}

    async def get(self, workspace: str, session_id: str, *, appdata: str = "") -> list[dict[str, object]]:
        appdata_root = appdata.strip() or await resolve_appdata_root()
        path = await resolve_history_read_path(
            appdata_root=appdata_root,
            workspace=workspace,
            session_id=session_id,
        )
        messages: list[dict[str, object]] = []
        # Tool-round thinking / tools held until the next displayable assistant.
        pending_reasoning = ""
        pending_tools: list[dict[str, str]] = []
        pending_thinking_ms: int | None = None
        try:
            content = await path.read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.debug(f"No history file for session {session_id!r} at {path!r}")
            return messages
        except OSError as e:
            logger.warning(f"Failed to read history for session {session_id!r}: {e!r}")
            return messages
        for line in content.strip().split("\n"):
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            role = wire_role(msg.get("role"))
            kind = message_kind(msg)
            reasoning_raw = msg.get("reasoning")
            reasoning = reasoning_raw.strip() if isinstance(reasoning_raw, str) and reasoning_raw.strip() else ""
            tools = _tool_calls_payload(msg)

            if not is_displayable_chat_message(msg):
                # Tool rounds: assistant + tool_calls (+ optional thinking), no chat content.
                if role == "assistant" and kind == KIND_CHAT and (reasoning or tools):
                    if messages and messages[-1].get("role") == "assistant":
                        prev = messages[-1]
                        if reasoning:
                            prev["reasoning"] = _merge_reasoning(prev.get("reasoning"), reasoning)
                        if tools:
                            prev["tools"] = _extend_tools(prev.get("tools"), tools)
                        _merge_timing_into(prev, msg)
                    else:
                        if reasoning:
                            pending_reasoning = _merge_reasoning(pending_reasoning, reasoning)
                        if tools:
                            pending_tools = _extend_tools(pending_tools, tools)
                        pending_thinking_ms = max_thinking_ms(pending_thinking_ms, message_thinking_ms(msg))
                continue

            text = msg.get("content", "")
            if role not in ("user", "assistant") or not isinstance(text, str):
                continue
            sends = extract_send_paths(text) if role == "assistant" else []
            # User uploads: Channel encodes ``[RECV:path]``; project as ``recvs``
            # (symmetric to assistant ``sends``) so SPA chips survive rehydrate.
            recvs = extract_recv_paths(text) if role == "user" else []
            cleaned = strip_transfer_markers(text)

            if role == "user" and (pending_reasoning or pending_tools or pending_thinking_ms is not None):
                if messages and messages[-1].get("role") == "assistant":
                    prev = messages[-1]
                    if pending_reasoning:
                        prev["reasoning"] = _merge_reasoning(
                            prev.get("reasoning"),
                            pending_reasoning,
                        )
                    if pending_tools:
                        prev["tools"] = _extend_tools(prev.get("tools"), pending_tools)
                    if pending_thinking_ms is not None:
                        prev["thinking_ms"] = max_thinking_ms(prev.get("thinking_ms"), pending_thinking_ms)
                pending_reasoning = ""
                pending_tools = []
                pending_thinking_ms = None

            # RECV-only user turns (attachment with no prose): keep the bubble +
            # ``recvs`` so chips are not dropped when text strips to empty.
            if not cleaned and recvs:
                row: dict[str, object] = {"role": "user", "text": "", "recvs": recvs}
                _attach_stopped(row, msg)
                _attach_effects(row, msg)
                _attach_timing(row, created_at=message_created_at(msg), thinking_ms=None)
                messages.append(row)
                continue

            # SEND-only assistant turns: fold paths into the previous assistant
            # bubble so the SPA does not render an empty message.
            if not cleaned and sends:
                if messages and messages[-1].get("role") == "assistant":
                    prev = messages[-1]
                    prev_raw = prev.get("sends")
                    prev_sends = list(prev_raw) if isinstance(prev_raw, list) else []
                    prev_sends.extend(sends)
                    prev["sends"] = prev_sends
                    if reasoning or pending_reasoning:
                        prev["reasoning"] = _merge_reasoning(
                            prev.get("reasoning"),
                            _merge_reasoning(pending_reasoning, reasoning),
                        )
                        pending_reasoning = ""
                    if tools or pending_tools:
                        prev["tools"] = _extend_tools(
                            prev.get("tools"),
                            _extend_tools(pending_tools, tools),
                        )
                        pending_tools = []
                    _merge_timing_into(prev, msg)
                    if pending_thinking_ms is not None:
                        prev["thinking_ms"] = max_thinking_ms(prev.get("thinking_ms"), pending_thinking_ms)
                        pending_thinking_ms = None
                else:
                    row: dict[str, object] = {"role": role, "text": "", "sends": sends}
                    merged = _merge_reasoning(pending_reasoning, reasoning)
                    merged_tools = _extend_tools(pending_tools, tools)
                    pending_reasoning = ""
                    pending_tools = []
                    _attach_process(row, reasoning=merged, tools=merged_tools)
                    _attach_timing(
                        row,
                        created_at=message_created_at(msg),
                        thinking_ms=max_thinking_ms(pending_thinking_ms, message_thinking_ms(msg)),
                    )
                    pending_thinking_ms = None
                    messages.append(row)
                continue
            if not cleaned:
                if reasoning or tools:
                    if messages and messages[-1].get("role") == "assistant":
                        prev = messages[-1]
                        if reasoning:
                            prev["reasoning"] = _merge_reasoning(prev.get("reasoning"), reasoning)
                        if tools:
                            prev["tools"] = _extend_tools(prev.get("tools"), tools)
                        _merge_timing_into(prev, msg)
                    else:
                        if reasoning:
                            pending_reasoning = _merge_reasoning(pending_reasoning, reasoning)
                        if tools:
                            pending_tools = _extend_tools(pending_tools, tools)
                        pending_thinking_ms = max_thinking_ms(pending_thinking_ms, message_thinking_ms(msg))
                continue

            row: dict[str, object] = {"role": role, "text": cleaned}
            if kind != "chat":
                row["kind"] = kind
            _attach_stopped(row, msg)
            _attach_effects(row, msg)
            if sends:
                row["sends"] = sends
            if recvs:
                row["recvs"] = recvs
            if role == "assistant":
                merged = _merge_reasoning(pending_reasoning, reasoning)
                merged_tools = _extend_tools(pending_tools, tools)
                _attach_process(row, reasoning=merged, tools=merged_tools)
                _attach_timing(
                    row,
                    created_at=message_created_at(msg),
                    thinking_ms=max_thinking_ms(pending_thinking_ms, message_thinking_ms(msg)),
                )
                pending_reasoning = ""
                pending_tools = []
                pending_thinking_ms = None
            else:
                _attach_timing(row, created_at=message_created_at(msg), thinking_ms=None)
            messages.append(row)

        if messages and messages[-1].get("role") == "assistant":
            prev = messages[-1]
            if pending_reasoning:
                prev["reasoning"] = _merge_reasoning(prev.get("reasoning"), pending_reasoning)
            if pending_tools:
                prev["tools"] = _extend_tools(prev.get("tools"), pending_tools)
            if pending_thinking_ms is not None:
                prev["thinking_ms"] = max_thinking_ms(prev.get("thinking_ms"), pending_thinking_ms)

        logger.debug(f"History for session {session_id!r}: {len(messages)} displayable message(s)")
        return messages

    async def count_rows(self, workspace: str, session_id: str, *, appdata: str = "") -> int:
        """Number of non-blank rows in the session's JSONL (raw, not the displayable projection).

        This is what a model switch would resend: every stored row, tool rows and the
        system row included, not just the bubbles ``get`` shows. Missing or unreadable
        file counts as 0.
        """
        appdata_root = appdata.strip() or await resolve_appdata_root()
        path = await resolve_history_read_path(
            appdata_root=appdata_root,
            workspace=workspace,
            session_id=session_id,
        )
        try:
            content = await path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return 0
        except OSError as e:
            logger.warning(f"Failed to count history rows for session {session_id!r}: {e!r}")
            return 0
        return sum(1 for line in content.splitlines() if line.strip())

    def approval_lock(self, session_id: str) -> anyio.Lock:
        """The one lock that serialises every write, copy and delete of a session's approval.

        Without it a late ``rename`` (an approval write that started before the session was
        deleted) could land after the delete and resurrect the approval, and a relocate could
        copy a half-replaced one. One lock per session id, created on demand.
        """
        lock = self._approval_locks.get(session_id)
        if lock is None:
            lock = self._approval_locks[session_id] = anyio.Lock()
        return lock

    async def read_approval(self, session_id: str, *, appdata: str = "") -> dict[str, Any] | None:
        """The receiver set the user last approved for this session, or ``None``.

        Missing, unreadable and malformed files all read as ``None``: the guard treats a
        missing approval on a session with history as "differs", so every failure here
        fails closed. Reads need no lock: writes replace the file atomically.
        """
        appdata_root = appdata.strip() or await resolve_appdata_root()
        try:
            raw = await appdata_approval_path(appdata_root, session_id).read_text(encoding="utf-8")
            value = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict) or not isinstance(value.get("revision"), str) or not value["revision"]:
            return None
        recipients = value.get("recipients")
        return {"revision": value["revision"], "recipients": recipients if isinstance(recipients, list) else []}

    async def write_approval(
        self,
        session_id: str,
        revision: str,
        recipients: list[dict[str, str]],
        *,
        appdata: str = "",
        alive: Callable[[], bool] | None = None,
    ) -> None:
        """Store the approval: a unique temp file, then an atomic rename, under the session lock.

        ``alive`` is asked **after** the lock is held: a write that waited behind a delete finds
        the session gone and writes nothing, so it cannot bring a deleted approval back. A
        unique temp name per write keeps concurrent writers from truncating each other's file.
        """
        appdata_root = appdata.strip() or await resolve_appdata_root()
        path = appdata_approval_path(appdata_root, session_id)
        async with self.approval_lock(session_id):
            if alive is not None and not alive():
                logger.debug(f"Skipping approval write for session {session_id!r}: the session is gone")
                return
            await path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                await tmp.write_text(
                    json.dumps({"revision": revision, "recipients": recipients}, ensure_ascii=False),
                    encoding="utf-8",
                )
                await tmp.replace(path)
            finally:
                # A failed write or rename must not leave a stray temp file behind.
                with anyio.CancelScope(shield=True):
                    await tmp.unlink(missing_ok=True)
        logger.debug(f"Approved recipients for session {session_id!r}: revision {revision}")

    async def copy_approval(
        self,
        old_session_id: str,
        new_session_id: str,
        *,
        appdata: str = "",
        alive: Callable[[], bool] | None = None,
    ) -> bool:
        """Copy a session's approval to another id (relocate), best-effort.

        Reads the source under the source's lock so a half-replaced file is never copied, then
        writes through ``write_approval`` (the destination's own lock, temp-file rules, and its
        ``alive`` check, which is asked **after** the destination's lock is held, so a copy that
        waited behind a delete of the destination writes nothing). Nothing is created when the
        source has no approval. A failure is logged as a WARNING and reported as ``False``: the
        relocate itself must not fail over an approval, since a missing approval only means the
        user is asked once more.
        """
        try:
            async with self.approval_lock(old_session_id):
                source = await self.read_approval(old_session_id, appdata=appdata)
            if source is None:
                return False
            await self.write_approval(
                new_session_id, source["revision"], source["recipients"], appdata=appdata, alive=alive
            )
        except Exception as e:
            logger.warning(
                f"Could not copy the recipient approval from session {old_session_id!r} to {new_session_id!r}: {e!r}"
            )
            return False
        return await self.read_approval(new_session_id, appdata=appdata) is not None

    async def delete(self, workspace: str, session_id: str, *, appdata: str = "") -> None:
        """Remove AppData and legacy history files and the approval if present (best-effort).

        The approval goes under the same per-session lock the writes use, so a write that is
        already in flight finishes first and is then removed, and one that comes later sees
        the session gone (see ``write_approval``) and writes nothing.
        """
        appdata_root = appdata.strip() or await resolve_appdata_root()
        async with self.approval_lock(session_id):
            for path in (
                appdata_history_path(appdata_root, session_id),
                legacy_history_path(workspace, session_id),
                appdata_approval_path(appdata_root, session_id),
            ):
                try:
                    await path.unlink()
                    logger.info(f"Deleted history file for session {session_id!r} at {path!r}")
                except FileNotFoundError:
                    logger.debug(f"No history file to delete for session {session_id!r} at {path!r}")
                except OSError as e:
                    logger.warning(f"Failed to delete history for session {session_id!r}: {e!r}")
