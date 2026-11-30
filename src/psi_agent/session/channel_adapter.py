"""Right-side protocol adapter.  ``ChannelAdapter.parse_request()`` decodes
HTTP JSON into ``(user_message, extra_params)``.  ``ChannelAdapter.write()``
consumes an ``AgentChunk`` iterator and produces SSE.  Stateless — no
agent/lock/``run()`` references.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable
from contextlib import aclosing
from typing import Any, Protocol

from aiohttp import web
from loguru import logger

from psi_agent._turn_receipt import append as _append_receipt
from psi_agent.protocol import FINISH_REASON_ERROR
from psi_agent.session.protocol import AgentChunk, AgentError, ChatCompletionChunk, DeltaMessage, StreamChoice
from psi_agent.session.side_effects import receipt_of


class _ChunkStream(Protocol):
    """A closeable ``AgentChunk`` stream — ``AgentRun`` or a bare generator.

    Structural on purpose: importing ``AgentRun`` here would make
    ``agent`` ↔ ``channel_adapter`` a cycle, and the adapter needs nothing from
    a run beyond iterating and closing it.

    ``aclose`` is a plain def returning ``Awaitable[None]`` rather than an
    ``async def``: the latter pins the return type to ``CoroutineType``, which a
    bare ``AsyncGenerator`` (returning ``Coroutine``) then fails to satisfy.
    """

    def __aiter__(self) -> AsyncIterator[AgentChunk]: ...
    def aclose(self) -> Awaitable[None]: ...


class ChannelAdapter:
    """Protocol adapter for the Channel side — stateless encode/decode.

    ``parse_request``: HTTP JSON body → ``(user_message, extra_params)``.
    ``write``: consumes an ``AgentChunk`` iterator and writes SSE to the response.
    """

    class ParseError(Exception):
        """Raised by ``parse_request()`` for malformed or empty requests."""

    @staticmethod
    async def parse_request(request: web.Request) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            body = await request.json()
        except Exception as e:
            raise ChannelAdapter.ParseError(str(e)) from e

        if not isinstance(body, dict):
            raise ChannelAdapter.ParseError("Request body must be a JSON object")

        messages = body.pop("messages", [])
        if not isinstance(messages, list) or not messages:
            raise ChannelAdapter.ParseError("No messages in request")

        user_message = messages[-1]
        if not isinstance(user_message, dict):
            user_message = {"role": "user", "content": str(user_message)}
        elif user_message.get("role") != "user":
            user_message = {"role": "user", "content": str(user_message.get("content", ""))}

        return user_message, body

    @staticmethod
    async def write(response: web.StreamResponse, chunks: _ChunkStream) -> None:
        """Consume the agent's ``AgentChunk`` iterator and write SSE to *response*.

        Handles ``AgentError`` and unexpected exceptions by writing an error
        ``ChatCompletionChunk`` (with ``finish_reason="error"``) before returning.

        Accepts a bare ``AgentChunk`` generator or an ``AgentRun``; both are just
        closeable async iterables here.  The SSE wire shape does not change
        either way — a run's terminal result is the caller's to read, never a
        chunk on the stream.
        """
        try:
            async with aclosing(chunks):
                async for chunk in chunks:
                    await response.write(ChannelAdapter._to_sse(chunk))
                    logger.debug(
                        f"SSE chunk: content={chunk.content!r}, reasoning={chunk.reasoning!r}, kind={chunk.kind!r}"
                    )
                await response.write(b"data: [DONE]\n\n")
        except AgentError as e:
            await ChannelAdapter._write_error(response, e.message)
            logger.warning(f"Agent error: {e.message!r}")
        except ConnectionResetError:
            # Downstream client (channel) disconnected — e.g. user pressed "stop".
            # aclosing() above already cancelled the agent run; nothing to report.
            logger.info("Channel client disconnected; agent run cancelled")
        except Exception as e:
            # A failed turn may already have applied write tools;
            # ``SessionAgent.run`` hangs the receipt on the exception, and it must
            # ride the failure text exactly like ``AgentError.message`` does.
            await ChannelAdapter._write_error(response, _append_receipt(f"[Session Error: {e}]", receipt_of(e)))
            logger.error(f"Unexpected error in agent run: {e!r}")

    @staticmethod
    def _to_sse(chunk: AgentChunk) -> bytes:
        delta = DeltaMessage(
            content=chunk.content,
            reasoning=chunk.reasoning,
            kind=chunk.kind,
            tool_name=chunk.tool_name,
            tool_args=chunk.tool_args,
        )
        cc = ChatCompletionChunk(choices=[StreamChoice(index=0, delta=delta)])
        return cc.to_sse().encode()

    @staticmethod
    async def _write_error(response: web.StreamResponse, message: str) -> None:
        err_chunk = ChatCompletionChunk(
            id="error",
            choices=[
                StreamChoice(
                    index=0,
                    delta=DeltaMessage(content=message),
                    finish_reason=FINISH_REASON_ERROR,
                )
            ],
        )
        try:
            await response.write(err_chunk.to_sse().encode())
        except Exception:
            logger.warning("Failed to write error chunk to SSE stream")
