from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, cast
from urllib.parse import urlsplit

import anyio
from aiohttp import web
from any_llm.api import ChatCompletionChunk, acompletion
from any_llm.exceptions import InsufficientFundsError
from loguru import logger

from psi_agent._cloud_endpoints import cloud_forwarder_base_url
from psi_agent._session_context import session_id_scope
from psi_agent.i18n import language_from_env, t
from psi_agent.protocol import make_compaction_signal, make_error_chunk

# Raised from 1000 so a long ``content`` no longer pushes sibling keys out of
# the line. ``_describe_delta`` is the actual safeguard — see below.
_CHUNK_LOG_LIMIT = 8000

# Turn markers bracket every upstream call in this handler, so open and close counts
# stay equal on every return path; latency is measured between them, not on the
# agent.py side, which misses turns that take special branches.
_TURN_MARKER_OPEN = "ai-turn open"
_TURN_MARKER_CLOSE = "ai-turn close"
# For the class of requests whose body did not even parse, a deliberately
# different third word: it has no matching open and must not be mixed into the
# balance count.
_TURN_MARKER_REJECTED = "ai-turn rejected"

# Every field a provider might carry reasoning in, plus the ones we consume.
# ``session/ai_client.py`` reads ``reasoning`` only, so a provider emitting
# ``reasoning_content`` or ``thinking`` would be silently dropped — telling that
# apart from "the model never emitted reasoning at all" is exactly what the
# census line is for.
_DELTA_FIELDS = ("content", "reasoning", "reasoning_content", "thinking", "role")

# The same names, looked for on the *request* side. A run of response chunks with
# all three reasoning fields ABSENT rules out "the model emitted reasoning and we
# dropped it" but not *why* it never used the channel. Answering that needs the request we sent, and ``Request body`` is
# truncated — so the outgoing messages get a census of their own.
_MESSAGE_REASONING_FIELDS = ("reasoning_content", "reasoning", "thinking")

# **Why reasoning_effort is passed explicitly for some providers**: any-llm's
# DeepSeek provider (``providers/deepseek/deepseek.py``, added after 1.21.0)
# reads the ``"auto"`` default as "no thinking wanted" and sends
# ``extra_body.thinking={"type": "disabled"}``. The model then reasons inside
# ``content`` instead of ``reasoning_content``.
#
# The fallback is limited to providers with that auto-to-disabled logic. Others
# (e.g. ``openai`` pointed at a DeepSeek-compatible endpoint) already think by
# default, and forcing ``"medium"`` there moves step-by-step narration into
# ``content``.
#
# Only fall back when the caller **did not supply** a value; if they did, use
# theirs -- this is a forwarding layer and should not override upstream intent.
_DEFAULT_REASONING_EFFORT = "medium"
# Fall back only for providers that would disable thinking because of the
# ``auto`` default (see above); for all other providers leave it unset and defer
# to the upstream default behavior.
_REASONING_EFFORT_DEFAULT_PROVIDERS = frozenset({"deepseek"})

# The hosted forwarder answers an exhausted free quota with
# ``402 {"error":"free_quota_exceeded"}``. any-llm surfaces it either as the raw
# SDK ``APIStatusError`` or as ``InsufficientFundsError``. A user's own key can
# also return 402, so only the code (or, when the SDK dropped the body, the
# configured forwarder host) marks it as the free quota.
_FREE_QUOTA_MARKER = "[Free Quota Exceeded]"
_FREE_QUOTA_CODE = "free_quota_exceeded"


def _is_free_quota_error(exc: Exception, base_url: str) -> bool:
    """True only for the hosted forwarder's free-quota 402, not a user-key 402."""
    if not (isinstance(exc, InsufficientFundsError) or getattr(exc, "status_code", None) == 402):
        return False
    body = getattr(exc, "body", None)
    # ``code`` is the structured field on a unified exception; a raw SDK
    # exception puts the error body in ``body`` instead.
    text = f"{exc} {body!r} {getattr(exc, 'code', '')} {getattr(exc, 'original_exception', '')}"
    if _FREE_QUOTA_CODE in text:
        return True
    # Empty when no forwarder is configured, so self-hosted builds never match here.
    configured = (urlsplit(cloud_forwarder_base_url()).hostname or "").lower()
    host = (urlsplit(base_url).hostname or "").lower()
    return body is None and bool(configured) and host == configured


def _describe_delta(data: str) -> str:
    """One never-truncated line naming which delta fields exist, and how long.

    Truncating the raw chunk is not merely lossy, it destroys the judgement:
    a key sitting past the cutoff and a key that was never sent look identical.
    This line is bounded by the *number* of fields rather than their size, so it
    survives any ``content`` length.

    Values are never echoed — only names, lengths, and presence.
    """
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        return "unparseable"
    if not isinstance(parsed, dict):
        return f"non-object payload ({type(parsed).__name__})"
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        return "no choices"
    first = choices[0]
    if not isinstance(first, dict):
        return f"non-object choice ({type(first).__name__})"
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return f"no delta ({type(delta).__name__})"

    parts: list[str] = []
    for field in _DELTA_FIELDS:
        if field not in delta or delta[field] is None:
            parts.append(f"{field}=ABSENT")
            continue
        value = delta[field]
        parts.append(f"{field}={len(value)}ch" if isinstance(value, str) else f"{field}={value!r}")
    tool_calls = delta.get("tool_calls")
    parts.append(f"tool_calls={len(tool_calls) if isinstance(tool_calls, list) else 0}")
    # Any reasoning-ish key we do not know about yet.
    extra = [k for k in delta if k not in {*_DELTA_FIELDS, "tool_calls"}]
    if extra:
        parts.append(f"other={sorted(extra)}")
    parts.append(f"finish_reason={first.get('finish_reason')!r}")
    return " ".join(parts)


def _describe_messages(messages: Any) -> str:
    """One never-truncated line describing the messages we are about to send.

    The counterpart to ``_describe_delta``, and bounded the same way: by the
    *number* of messages rather than their size, so a 100 KB history still fits
    on one line. ``Request body`` truncates, which cannot answer "was
    ``reasoning_content`` on the wire at all" — a key past the cutoff and a key
    never sent look identical, the same trap the delta census exists for.

    Reports each message as ``<index><role>`` plus any reasoning-ish key it
    carries with that key's length, e.g. ``3assistant(reasoning_content=812ch,
    tool_calls=1)``. Values are never echoed — only names, lengths, and counts.
    """
    if not isinstance(messages, list):
        return f"non-list messages ({type(messages).__name__})"
    if not messages:
        return "no messages"

    parts: list[str] = []
    carriers = 0
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            parts.append(f"{i}non-object({type(msg).__name__})")
            continue
        role = msg.get("role")
        notes: list[str] = []
        for field in _MESSAGE_REASONING_FIELDS:
            value = msg.get(field)
            if value is None:
                continue
            carriers += 1
            notes.append(f"{field}={len(value)}ch" if isinstance(value, str) else f"{field}={type(value).__name__}")
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            notes.append(f"tool_calls={len(tool_calls)}")
        content = msg.get("content")
        if isinstance(content, str):
            notes.append(f"content={len(content)}ch")
        elif content is None:
            notes.append("content=ABSENT")
        else:
            notes.append(f"content={type(content).__name__}")
        parts.append(f"{i}{role}({', '.join(notes)})" if notes else f"{i}{role}")
    # The headline number: how many messages carry a reasoning field at all.
    # Zero here alongside zero on the response side means the channel was never
    # opened in either direction.
    return f"n={len(messages)} reasoning_carriers={carriers} | " + " ".join(parts)


async def handle_chat_completions(request: web.Request) -> web.StreamResponse:
    """Entry point for one upstream call -- and it also binds this turn's session id for log attribution.

    The session id can only come from ``routing.session_id`` in the request
    body: AI is another aiohttp process behind a socket, so the ContextVar on
    the Session side cannot reach here.
    """
    try:
        body: dict[str, Any] = await request.json()
    except Exception as e:
        # A deliberately different third marker word: it has no matching open and
        # must not be mixed into the balance count -- but it cannot go unlogged
        # either, otherwise "upstream was never called" and "the request never
        # arrived at all" look identical in the logs.
        logger.error(f"{_TURN_MARKER_REJECTED} unparseable body: {e!r}")
        # OpenAI-compatible error response.
        return web.json_response(
            {"error": {"message": str(e), "type": "invalid_request_error", "param": None, "code": 400}},
            status=400,
        )

    routing = body.get("routing")
    turn_session_id = ""
    if isinstance(routing, dict):
        raw_sid = routing.get("session_id")
        if isinstance(raw_sid, str):
            turn_session_id = raw_sid.strip()

    with session_id_scope(turn_session_id):
        return await _forward_chat_completion(request, body)


async def _forward_chat_completion(request: web.Request, body: dict[str, Any]) -> web.StreamResponse:
    logger.info(_TURN_MARKER_OPEN)
    logger.debug(f"Request body: {json.dumps(body, ensure_ascii=False)[:_CHUNK_LOG_LIMIT]}")
    turn_started = anyio.current_time()

    provider = request.app["provider"]
    model = request.app["model"]
    api_key = request.app["api_key"]
    base_url = request.app["base_url"]
    # ``client_args`` goes into the provider's client construction, not the
    # request body -- replacing the TLS context can only get in through here,
    # since any-llm news up its own httpx client internally. The client is
    # built per provider by ``serve_ai`` (providers that do not accept
    # http_client get None) and closed when the process exits. See
    # psi_agent._tls and _build_http_client.
    # Use get rather than []: this handler is also used by apps that are not
    # assembled through ``serve_ai`` (tests, future embedded usage), and a
    # missing key should not turn into a 500. When absent, fall through to
    # any-llm's default client.
    http_client = request.app.get("http_client")
    client_args: dict[str, Any] = {"client_args": {"http_client": http_client}} if http_client else {}

    logger.debug(f"Body keys before pop: {list(body)}")
    messages = body.pop("messages", [])
    # Logged after the pop so it describes exactly what goes upstream.
    logger.debug(f"message census: {_describe_messages(messages)}")
    body.pop("stream", None)
    body.pop("provider", None)
    body.pop("model", None)
    body.pop("api_key", None)
    body.pop("api_base", None)
    body.pop("routing", None)
    # See ``_DEFAULT_REASONING_EFFORT``: not passing it is the same as telling
    # the DeepSeek provider to turn thinking mode off.
    # ``setdefault`` rather than assignment -- a value the caller supplied
    # explicitly (including ``"none"``) takes precedence.
    # Fall back only for the provider that wrongly disables thinking
    # (deepseek); when openai points at a DeepSeek-compatible endpoint, forcing
    # medium instead makes the model write its process narration into content
    # (the leakage described there), see the comment on the constant.
    if provider in _REASONING_EFFORT_DEFAULT_PROVIDERS:
        body.setdefault("reasoning_effort", _DEFAULT_REASONING_EFFORT)
    stream_opts = body.get("stream_options", {})
    if isinstance(stream_opts, dict):
        stream_opts["include_usage"] = True
        body["stream_options"] = stream_opts
    else:
        body["stream_options"] = {"include_usage": True}
    logger.debug(f"Body keys to passthrough: {list(body)}")

    response = web.StreamResponse(
        status=200,
        reason="OK",
        headers={
            # SSE standard headers — per MDN / HTML spec
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    try:
        await response.prepare(request)
    except Exception:
        logger.warning("Client disconnected before SSE response prepared")
        # This early-return branch originally had only the warning above and no
        # close at all -- it was the second source of unbalanced open/close
        # counts (the other being that the markers on the agent.py side were
        # incomplete to begin with).
        logger.info(f"{_TURN_MARKER_CLOSE} elapsed_ms=0 outcome=prepare_failed")
        return response

    logger.debug(f"Forwarding to upstream: provider={provider!r}, model={model!r}, base_url={base_url!r}")
    upstream_error = False
    client_gone = False
    compaction_needed = False
    stream: AsyncIterator[ChatCompletionChunk] | None = None
    try:
        stream = cast(
            AsyncIterator[ChatCompletionChunk],
            # ``acompletion()`` returns ``ChatCompletion | AsyncIterator[ChatCompletionChunk]``
            # depending on the ``stream`` flag.  We always pass ``stream=True``, so the
            # runtime type is always ``AsyncIterator[ChatCompletionChunk]`` — the cast is safe.
            await acompletion(
                provider=provider,
                model=model,
                messages=messages,
                stream=True,
                api_key=api_key,
                api_base=base_url,
                **client_args,
                **body,
            ),
        )
        logger.debug("Starting to consume upstream SSE stream")
        max_context_tokens: int = request.app.get("max_context_tokens", 0)
        compaction_usage: dict[str, int] = {}
        async for chunk in stream:
            if max_context_tokens > 0 and chunk.usage and chunk.usage.prompt_tokens > max_context_tokens:
                compaction_needed = True
                compaction_usage = {
                    "prompt_tokens": chunk.usage.prompt_tokens,
                    "completion_tokens": chunk.usage.completion_tokens,
                    "total_tokens": chunk.usage.total_tokens,
                }
                logger.debug(
                    f"Compaction needed: prompt_tokens={chunk.usage.prompt_tokens} > threshold={max_context_tokens}"
                )
            data = chunk.model_dump_json()
            logger.debug(f"delta keys: {_describe_delta(data)}")
            logger.debug(f"SSE chunk: {data[:_CHUNK_LOG_LIMIT]}")
            await response.write(f"data: {data}\n\n".encode())
        if compaction_needed:
            signal = json.dumps(
                make_compaction_signal(
                    prompt_tokens=compaction_usage.get("prompt_tokens", 0),
                    threshold=max_context_tokens,
                )
            )
            logger.debug(f"SSE compaction signal: {signal[:500]}")
            await response.write(f"data: {signal}\n\n".encode())
    except ConnectionResetError:
        # Downstream client (session/channel) disconnected — e.g. user pressed
        # "stop". The finally block closes the upstream provider stream.
        client_gone = True
        logger.info("Client disconnected; cancelling upstream stream")
    except Exception as e:
        upstream_error = True
        logger.error(f"Error forwarding to upstream (provider={provider!r}, model={model!r}): {e!r}")
        # A used-up free quota is a product-level outcome, not an upstream
        # fault: emit a fixed marker that the SPA turns into a dialog, instead
        # of showing the user a line of ``[Upstream Error]: ...``.
        if _is_free_quota_error(e, base_url):
            logger.info(f"Free model quota exceeded (provider={provider!r}, model={model!r})")
            message = f"{_FREE_QUOTA_MARKER} {t('ai.free_quota_exceeded', language_from_env())}"
        else:
            message = f"[Upstream Error]: {e}"
        err_chunk = json.dumps(make_error_chunk(message))
        logger.debug(f"SSE error chunk: {err_chunk[:1000]}")
        try:
            await response.write(f"data: {err_chunk}\n\n".encode())
        except Exception:
            logger.warning("Failed to send upstream error chunk to client")
    else:
        if compaction_needed:
            logger.debug("Request completed with compaction signal")
        else:
            logger.debug("Upstream stream completed successfully")
    finally:
        # Always release the upstream connection, even on cancellation
        # (client disconnect / shutdown). Shielded so aclose() completes
        # while a CancelledError is propagating through this finally.
        if stream is not None:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                logger.debug("Closing upstream stream")
                with anyio.CancelScope(shield=True):
                    try:
                        await aclose()
                    except Exception as close_err:
                        logger.warning(f"Failed to close upstream stream: {close_err}")

    # Three terminal-state logs collapsed into one exit: the outcome goes into
    # an ``outcome=`` field, so "balancing" only needs to count two words and
    # does not need to know how many ways there are to finish -- adding another
    # outcome later will not make the script miss a close.
    if client_gone:
        outcome = "client_disconnect"
    elif upstream_error:
        outcome = "upstream_error"
    else:
        outcome = "ok"
    elapsed_ms = int((anyio.current_time() - turn_started) * 1000)
    logger.info(f"{_TURN_MARKER_CLOSE} elapsed_ms={elapsed_ms} outcome={outcome}")
    return response
