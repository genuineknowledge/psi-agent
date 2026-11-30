from __future__ import annotations

import json
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass

import aiohttp
import anyio
from aiohttp import ClientTimeout
from loguru import logger

from psi_agent._sockets import resolve_connector_and_endpoint
from psi_agent.channel._errors import ChannelError
from psi_agent.channel._markers import SendMarkerScanner, encode_input
from psi_agent.channel._stream import IDLE, StreamBuffer, StreamEnd, iter_sse_events
from psi_agent.channel._types import FileChunk, InputChunk, OutputChunk, ReasoningChunk, TextChunk
from psi_agent.i18n import language_from_env
from psi_agent.i18n import t as translate

_CHAT_PATH = "/chat/completions"
_EVENTS_PATH = "/events"
_CLEAR_PATH = "/clear"
_NEW_PATH = "/new"

#: The line appended at the end of a stream -- when the stream breaks, the user
#: at least knows "the text above may be incomplete" instead of taking it for a
#: complete answer.
#: It is concatenated **after** the content already sent, so not one character
#: emitted before it is touched (see ``post()``).


def _stream_interrupted_notice() -> str:
    return "\n\n" + translate("channel.stream_interrupted", language_from_env())


_STRICT_STREAM_END_ENV = "PSI_CHANNEL_STRICT_STREAM_END"


def _strict_stream_end() -> bool:
    """Whether a stream without a terminal marker counts as broken (default: yes).

    ``PSI_CHANNEL_STRICT_STREAM_END=0`` turns the check off, for self-hosted or
    proxied upstreams that never send ``[DONE]`` but do deliver complete replies —
    there the strict default would append the "incomplete" line to every single
    answer. Read per call, not at import time, so a case (or a deploy) can flip it.

    Only ``0`` disables and only ``1`` / unset enables: anything else is a typo and
    falls back to the strict default **with a WARNING, never an exception** — a
    rendering-layer knob must not fail a user's reply. Strict is the right fallback
    because a false "incomplete" line is visible and retryable, while the loose
    default is exactly the silence this check exists to end.
    """
    raw = (os.environ.get(_STRICT_STREAM_END_ENV) or "").strip()
    if raw == "0":
        return False
    if raw in ("", "1"):
        return True
    logger.warning(f"{_STRICT_STREAM_END_ENV}={raw!r} is not 0/1 — falling back to 1 (strict)")
    return True


@dataclass
class ChannelCore:
    session_socket: str
    interval: float = 1.0
    idle_drain: float = 5.0
    """Seconds of upstream silence after which a buffered tail is emitted (0 = off).

    ``StreamBuffer``'s window is lazy — checked only when the next delta arrives — so
    a model that goes quiet near the end of a reply (some upstream models pause
    for tens of seconds before ``[DONE]``) leaves the last chars invisible until stream end and
    the reply looks cut off mid-sentence. Ignored when ``interval == 0``: those
    callers emit every token as it arrives, so no tail can accumulate.
    """

    @staticmethod
    def _buffer_key(provenance: str, tool_name: str, tool_args: str = "") -> str:
        """Build the ``StreamBuffer`` bucket key for one reasoning provenance.

        Paired with :meth:`_to_chunk` — the buffer holds a single string key per
        bucket, so the tool name and arguments have to travel *inside* that key
        and be split back out on the way to a ``ReasoningChunk``. Changing one
        side alone silently drops them or mistakes one for the provenance.

        The tool name is part of the key, not just cargo, because
        ``StreamBuffer`` merges consecutive text sharing a key: tools run
        concurrently, so two ``tool_call`` deltas arrive back to back, and a
        key of ``reasoning:tool_call`` alone would fuse them into one block
        whose single ``tool_name`` could only name one of the two. Arguments
        ride along for the same reason and sharpen the same split: two calls to
        the *same* tool with different arguments now land in separate buckets.

        ``\\x1f`` stays a safe separator with arguments in the key: ``tool_args``
        is a JSON dump, and ``json.dumps`` escapes control characters, so a
        literal ``\\x1f`` cannot appear in it. Both fields are appended only
        together — args without a name has nothing to label it, and would shift
        into the ``tool_name`` slot on the way back out.
        """
        key = f"reasoning:{provenance}"
        if tool_name:
            key += f"\x1f{tool_name}"
            if tool_args:
                key += f"\x1f{tool_args}"
        return key

    @staticmethod
    def _to_chunk(kind: str, text: str) -> OutputChunk:
        # Buffer keys: "text" | "reasoning" | "reasoning:<provenance>"
        # | "reasoning:<provenance>\x1f<tool_name>[\x1f<tool_args>]".
        if kind == "text" or not kind.startswith("reasoning"):
            return TextChunk(text)
        provenance = kind.split(":", 1)[1] if ":" in kind else None
        tool_name = None
        tool_args = None
        if provenance and "\x1f" in provenance:
            # maxsplit=2: tool_args is JSON and may itself contain nothing that
            # splits, but bounding the split keeps a stray separator inside a
            # future non-JSON payload from silently dropping the tail.
            parts = provenance.split("\x1f", 2)
            provenance, tool_name = parts[0], parts[1]
            tool_args = parts[2] if len(parts) > 2 else None
        return ReasoningChunk(
            text=text,
            kind=provenance or None,
            tool_name=tool_name or None,
            tool_args=tool_args or None,
        )

    @property
    def _byte_source(self) -> str:
        """Where the bytes of outbound files should be fetched from; returns ``""`` for a local Session.

        Only a TCP address is filled in -- that is the "Session lives in another
        container" shape (a deployment whose Sessions run in separate containers).
        A Unix socket / named pipe means the same machine and the same filesystem,
        where the path is readable already, so filling in an address would only
        send the client on an extra HTTP round trip for bytes it can already read
        directly.
        """
        if self.session_socket.startswith(("http://", "https://")):
            return self.session_socket.rstrip("/")
        return ""

    @staticmethod
    def sibling_endpoint(chat_endpoint: str, path: str) -> str:
        """Derive ``path`` from the chat-completions endpoint on the same socket.

        Session mounts its non-chat routes (``/events``, ``/clear``) next to
        ``/chat/completions``, so a channel that only knows the chat endpoint can
        still reach them without a second address to keep in sync.
        """
        if chat_endpoint.endswith(_CHAT_PATH):
            return chat_endpoint[: -len(_CHAT_PATH)] + path
        return chat_endpoint.rstrip("/") + path

    @staticmethod
    def events_endpoint_from_chat(chat_endpoint: str) -> str:
        """Derive ``…/events`` from the chat-completions endpoint on the same socket.

        The ``/events`` specialization of ``sibling_endpoint`` -- **byte-for-byte
        identical** to ``sibling_endpoint(endpoint, "/events")``, and the tests
        pin the two together. ``_post_json_to`` uses ``sibling_endpoint``
        directly, so this is no longer on ``post_event``'s call path; it is kept
        because it is a public derivation entry point that predates ``/clear``
        (callers that only know the chat endpoint can still use it).
        """
        return ChannelCore.sibling_endpoint(chat_endpoint, _EVENTS_PATH)

    async def __aenter__(self) -> ChannelCore:
        connector, self._endpoint = resolve_connector_and_endpoint(self.session_socket)
        self._session = aiohttp.ClientSession(connector=connector, timeout=ClientTimeout(total=None))
        return self

    async def __aexit__(self, *args: object) -> None:
        with anyio.CancelScope(shield=True):
            await self._session.close()

    async def _post_json_to(
        self,
        path: str,
        *,
        payload: dict[str, object] | None = None,
        tolerate: tuple[int, ...] = (),
    ) -> dict[str, object]:
        """POST ``path`` on the session socket and return the JSON body.

        Session's **non-chat routes** (``/events`` / ``/clear``) all work as
        "hand over one JSON, get one JSON receipt back", so "status-code check +
        parse + shape check + raise ``ChannelError``" can only have one
        implementation -- a copy each in ``post_event`` and ``clear_context``
        would match line by line. The only real difference between the two is a
        single thing: **which non-2xx statuses also count as a normal answer**, and
        that is ``tolerate``.

        Status codes listed in ``tolerate`` are handled just like 2xx: parsed as
        usual and the receipt is **returned**, not raised. The caller uses it to
        translate "busy" into a sentence for the user -- that is not a transport
        fault and should not become an exception.

        The INFO log for the receipt stays at the call site: the two places
        report different facts (event dispatch result vs clear result), and
        merging them would degrade into a single ``data={...}`` line that is
        useless to everyone.

        Network errors are not translated here -- ``aiohttp``'s exceptions
        propagate upward as before and are handled by the channel's failure
        branch.
        """
        url = self.sibling_endpoint(self._endpoint, path)
        logger.debug(f"POST {url}")
        # No body is not the same thing as `json=None` (the latter sends a
        # literal `null` payload), hence the two separate constructions.
        request = self._session.post(url) if payload is None else self._session.post(url, json=payload)
        async with request as resp:
            text = await resp.text()
            if resp.status >= 400 and resp.status not in tolerate:
                logger.warning(f"POST {path} HTTP {resp.status}: {text[:500]!r}")
                raise ChannelError(f"POST {path} HTTP {resp.status}: {text[:500]}")
            try:
                data = json.loads(text) if text else {}
            except json.JSONDecodeError as e:
                raise ChannelError(f"POST {path} invalid JSON: {e}") from e
            if not isinstance(data, dict):
                raise ChannelError(f"POST {path} response must be a JSON object")
            return data

    async def post_event(self, envelope: dict[str, object]) -> dict[str, object]:
        """POST a Channel-built envelope to Session ``/events`` (unified forward).

        Returns the JSON body (``ok`` / ``matched`` / ``fired``). Raises
        ``ChannelError`` on non-2xx or invalid JSON.
        """
        data = await self._post_json_to(_EVENTS_PATH, payload=envelope)
        logger.info(
            f"POST /events ok event={envelope.get('event')!r} matched={data.get('matched')} fired={data.get('fired')!r}"
        )
        return data

    async def answer_approval(self, request_id: str, approve: bool) -> bool:
        """Answer a tool approval request the stream carried; ``False`` when it was no longer waiting."""
        data = await self._post_json_to(f"/approvals/{request_id}", payload={"approve": approve}, tolerate=(404,))
        return data.get("ok") is True

    async def clear_context(self) -> dict[str, object]:
        """POST Session ``/clear`` -- clear **the conversation context of the current session**.

        Only the conversation context is cleared: long-term memory / skills /
        the authorization ledger all live in the workspace, and this path does
        not touch a single character of them (see ``clear_context`` in
        ``session/agent.py``). Returns Session's JSON receipt (``status`` /
        ``cleared`` / ``persisted``).

        **A 409 is a normal receipt** (a turn is running / compaction is in
        progress, and nothing was cleared); the caller translates it into a
        sentence for the user, so it goes through ``tolerate=(409,)`` rather
        than raising here -- the semantics of "which route tolerates which
        status code" are written in this one place only. Other non-2xx statuses
        or bad JSON still raise ``ChannelError``, from which the caller says
        "it was not cleared" instead of passing off an empty receipt as
        success.
        """
        data = await self._post_json_to(_CLEAR_PATH, tolerate=(409,))
        logger.info(
            f"POST /clear status={data.get('status')!r} "
            f"cleared={data.get('cleared')!r} persisted={data.get('persisted')!r}"
        )
        return data

    async def prepare_new_session(self) -> dict[str, object]:
        """POST Session ``/new`` -- the busy precheck before starting a new session.

        The Session side **only decides whether a switch is possible**; it
        spawns nothing. New sessions are created by the Gateway's
        ``SessionManager`` (the ``start_new_session`` of a product surface's
        route manager), which is the host of all Sessions. What is asked here is
        the only thing this side knows -- "is a turn running in this session".

        Returns Session's JSON receipt (``status`` = ``ready`` / ``busy_turn`` /
        ``busy_compaction``, plus ``session_id`` / ``messages``); **a 409 is a
        normal receipt** (busy), and goes through ``tolerate=(409,)`` just like
        ``/clear`` -- which leaves the status-code check, parsing, and shape
        check with a single implementation in ``_post_json_to``. Other non-2xx
        statuses or bad JSON still raise ``ChannelError``, from which the caller
        says "it did not start" instead of going on to switch routes.
        """
        data = await self._post_json_to(_NEW_PATH, tolerate=(409,))
        logger.info(
            f"POST /new status={data.get('status')!r} "
            f"session={data.get('session_id')!r} messages={data.get('messages')!r}"
        )
        return data

    async def post(self, chunks: list[InputChunk], *, approvals: bool = False) -> AsyncGenerator[OutputChunk]:
        """Stream one turn. Set ``approvals`` only if this caller answers ``approval_request`` chunks
        with ``answer_approval``; otherwise an ``ask`` tool is refused instead of waiting.
        """
        logger.debug(
            f"{len(chunks)} chunk(s) — "
            f"FileChunks={sum(1 for c in chunks if isinstance(c, FileChunk))} "
            f"TextChunks={sum(1 for c in chunks if isinstance(c, TextChunk))}"
        )

        content = encode_input(chunks)
        body: dict[str, object] = {"messages": [{"role": "user", "content": content}], "stream": True}
        if approvals:
            body["approvals"] = True

        buffer = StreamBuffer(self.interval)
        scanner = SendMarkerScanner()

        # Broken-stream check: "upstream finished speaking" must be a fact that
        # was **actually observed**, not "the byte stream stopped". An upstream
        # connection dropping and a normal completion look exactly the same to
        # the channel -- the only difference is whether that ``[DONE]`` /
        # ``finish_reason`` terminal marker ever arrived.
        strict_end = _strict_stream_end()
        stream_end: StreamEnd | None = None
        deltas = 0
        # How many characters have been produced so far (reasoning included):
        # both the "nothing was emitted" decision and the diagnostic record
        # rely on it.
        produced_chars = 0

        logger.debug(f"POST {self._endpoint} content_len={len(content)}")
        async with self._session.post(self._endpoint, json=body) as resp:
            logger.info(f"HTTP {resp.status}")

            if resp.status != 200:
                msg = await resp.text()
                try:
                    error = json.loads(msg)
                    msg = error.get("error", {}).get("message", msg)
                except Exception:
                    pass
                logger.debug(f"non-200 error: {msg!r}")
                raise ChannelError(msg)

            # idle_drain only means something for a buffered channel: at
            # interval=0 every token goes straight out, so the buffer never has
            # a tail to drain, and passing a timeout in would only set up a
            # cancel scope for nothing.
            idle_timeout = self.idle_drain if self.interval > 0 else 0.0
            async with aclosing(iter_sse_events(resp.content, idle_timeout)) as events:
                logger.debug("Starting to consume SSE stream")
                async for delta in events:
                    if isinstance(delta, StreamEnd):
                        # The terminal marker (``[DONE]`` or a standard
                        # ``finish_reason``): this is the only positive
                        # evidence that "the model finished speaking". It is
                        # not content, so it neither enters the buffer nor
                        # counts toward the character total.
                        stream_end = delta
                        logger.debug(f"SSE terminal marker: {delta.reason}")
                        continue
                    if delta is IDLE:
                        for k, t in buffer.drain_if_idle():
                            yield self._to_chunk(k, t)
                        continue

                    deltas += 1
                    reasoning_text = delta.get("reasoning") or ""
                    content_text = delta.get("content") or ""
                    raw_kind = delta.get("kind")
                    raw_tool = delta.get("tool_name")
                    raw_args = delta.get("tool_args")
                    reasoning_buf_kind = "reasoning"
                    if reasoning_text and isinstance(raw_kind, str) and raw_kind.strip():
                        tool_name = raw_tool.strip() if isinstance(raw_tool, str) else ""
                        tool_args = raw_args if isinstance(raw_args, str) else ""
                        reasoning_buf_kind = self._buffer_key(raw_kind.strip(), tool_name, tool_args)

                    for incoming_kind, text in (
                        (reasoning_buf_kind, reasoning_text),
                        ("text", content_text),
                    ):
                        if not text:
                            continue
                        produced_chars += len(text)

                        for k, t in buffer.switch(incoming_kind):
                            yield self._to_chunk(k, t)

                        if incoming_kind == "text":
                            logger.debug(f"delta.content ({len(text)} chars): {text[:1000]!r}")
                            for file_chunk in scanner.feed(text):
                                # Across containers, fill in the address to
                                # fetch bytes from; left empty locally, so the
                                # client reads the path directly as before.
                                # Filled here rather than in the scanner: the
                                # scanner is pure decoding and should not know
                                # about transport addresses.
                                file_chunk.source = self._byte_source
                                yield file_chunk
                        else:
                            logger.debug(f"delta.reasoning kind={raw_kind!r} ({len(text)} chars): {text[:1000]!r}")

                        for k, t in buffer.append(text):
                            yield self._to_chunk(k, t)

        if stream_end is not None:
            logger.debug(f"SSE stream consumed successfully ({stream_end.reason})")
        elif not strict_end:
            # The old behavior: no marker still counts as finished. Kept at
            # DEBUG only -- deployments like these hit this path every single
            # turn, and a WARNING would only train readers to ignore this file.
            logger.debug(
                f"SSE stream ended without a terminal marker — strict check disabled "
                f"({_STRICT_STREAM_END_ENV}=0), treating it as complete "
                f"(deltas={deltas} chars={produced_chars})"
            )
        elif produced_chars == 0:
            # Nothing emitted and no terminal marker = this turn has nothing to
            # deliver. Raise, and let the existing failure branch in client.py
            # tell the user -- staying silent here is exactly what "the reply is
            # stuck" looks like.
            logger.error(
                f"SSE stream ended without a terminal marker and produced nothing "
                f"(deltas={deltas} interval={self.interval} idle_drain={self.idle_drain}) "
                f"— failing the turn instead of leaving the card silent"
            )
            raise ChannelError(translate("channel.stream_empty", language_from_env()))
        else:
            # Content but no terminal state: **not one character** of what has
            # already been sent is touched; only a visible notice is appended at
            # the end of the stream. Swallowing it silently would let the user
            # take half a reply for a complete answer; raising would throw away
            # the part already received.
            logger.error(
                f"SSE stream ended without a terminal marker — reply may be incomplete "
                f"(deltas={deltas} chars={produced_chars} interval={self.interval} "
                f"idle_drain={self.idle_drain})"
            )

        for k, t in buffer.flush():
            yield self._to_chunk(k, t)

        if stream_end is None and strict_end and produced_chars:
            yield TextChunk(_stream_interrupted_notice())
