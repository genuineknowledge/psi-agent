from __future__ import annotations

import hashlib
import json
import re
from base64 import b64encode
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import anyio
from aiohttp import web
from loguru import logger

from psi_agent._card_markers import SILENT_REPLY, is_silent_reply
from psi_agent.channel._core import ChannelCore
from psi_agent.gateway._defaults import (
    resolve_appdata_root,
    resolve_default_agent,
    resolve_default_workspace,
)
from psi_agent.gateway._openapi import render_openapi
from psi_agent.gateway._secret_store import SecretStore, ai_key_ref, is_sentinel
from psi_agent.i18n import DEFAULT_LANGUAGE, normalize_language
from psi_agent.runtime._ai_manager import AiInfo, AIManager
from psi_agent.runtime._chat_manager import ChatManager
from psi_agent.runtime._history_manager import HistoryManager
from psi_agent.runtime._router_manager import RouterDependencyError, RouterManager, RouterUpstreamInfo
from psi_agent.runtime._scheduler_manager import SchedulerManager
from psi_agent.runtime._session_manager import SessionInfo, SessionManager
from psi_agent.runtime._session_relocate import (
    copy_session_artifacts,
    delete_session_todo_files,
)
from psi_agent.runtime._summary_manager import SummaryManager
from psi_agent.runtime._title_manager import TitleManager
from psi_agent.runtime._todo_manager import TodoManager
from psi_agent.session.runtime_context import client_context_spec

# Browser fetch often dies during multi-minute tool silence; SSE comments keep it open.
_SSE_KEEPALIVE_SEC = 15.0

#: Command hook for ``_serve_chat_sse``: this turn's plain text → receipt text
#: (``None`` = not a command).
_CommandRunner = Callable[[str], Awaitable[str | None]]


async def _single_text_stream(text: str) -> AsyncGenerator[dict[str, Any]]:
    """One text piece is the whole turn — command receipts use this shape to go
    through the existing SSE channel.

    Deliberately reuses ``{"type": "text"}`` instead of inventing a new
    ``{"type": "receipt"}``: the frontend's handling of text frames (bubbles,
    markdown, history concatenation) is all already there, and a receipt is just
    one sentence anyway.
    """
    yield {"type": "text", "text": text}


async def _suppress_silent_reply(chunks: AsyncGenerator[dict[str, Any]]) -> AsyncGenerator[dict[str, Any]]:
    """Turn a round whose entire output is ``NO_REPLY`` into a single
    ``{"type": "silent"}`` terminal state.

    ``NO_REPLY`` is an **internal sentinel** (the model uses it to say "this turn
    needs no reply", see ``_card_markers.SILENT_REPLY``). Without this the web
    path would render ``NO_REPLY`` verbatim, thinking process included.

    The test is ``is_silent_reply`` (strict equality
    after stripping the whole segment, no substring containment), but here it must
    be applied **while buffering**: the model streams ``NO_`` / ``REPLY`` character
    by character, and a frame sent early can never be taken back. So buffering only
    applies while "the text accumulated so far could still be a prefix of this
    token"; the moment it diverges, everything is released — so normal Q&A
    streaming costs only one extra frame of latency.

    Non-text events (reasoning / tool / file) flush the buffer first: their presence
    means this round is more than just that marker. **Flushing loses nothing**, it
    just emits the already-buffered frames in their original order.

    When the round ends and it is still silent, no body frame is sent; a
    ``{"type": "silent"}`` goes out instead — the frontend uses that to show "this
    turn needs no reply", which neither leaves an empty bubble nor mistakes silence
    for "no reply received".
    """
    pending: list[dict[str, Any]] = []
    candidate = ""
    decided = False

    async with aclosing(chunks) as stream:
        async for event in stream:
            if decided:
                yield event
                continue
            if event.get("type") != "text":
                for buffered in pending:
                    yield buffered
                pending = []
                candidate = ""
                decided = True
                yield event
                continue
            candidate += str(event.get("text") or "")
            # Could still be a prefix of this token (the empty string counts too —
            # leading whitespace/newlines are buffered as well), keep buffering.
            if not candidate.strip() or SILENT_REPLY.startswith(candidate.strip()):
                pending.append(event)
                continue
            decided = True
            for buffered in pending:
                yield buffered
            pending = []
            yield event
        if decided:
            return
        if is_silent_reply(candidate):
            logger.info("web chat: suppressed a standalone NO_REPLY reply (no text frame emitted)")
            yield {"type": "silent"}
            return
        for buffered in pending:
            yield buffered


@dataclass(slots=True)
class ChatStreamOutcome:
    """The **facts** about one chat SSE — lets the product layer judge "did this
    turn's result actually reach the frontend".

    The skeleton itself does not use it (the bare route hands ``response`` straight
    back), but the evidence has to be produced by whoever actually writes the
    stream: the product layer only receives an already-finished ``StreamResponse``
    and can do nothing but guess after the fact.

    All three fields are observable facts; not one of them is inferred:

    * ``text`` — the ``type: text`` body actually written out (reasoning / tool /
      blob are process, not counted);
    * ``completed`` — the upstream generator ran to normal completion (not
      cancelled, not errored);
    * ``write_failed`` — the client was already gone when writing SSE (connection
      RST / write timeout).

    **``write_failed`` is only a fact, not evidence of "not delivered"**: a
    successful server-side write only means the bytes reached the kernel / reverse
    proxy buffer. Real delivery evidence lives on the frontend ack side.
    """

    response: web.StreamResponse
    text: str = ""
    completed: bool = False
    write_failed: bool = False


async def _write_chat_sse_with_keepalive(
    resp: web.StreamResponse,
    chunks: AsyncGenerator[dict[str, Any]],
    *,
    session_id: str,
    keepalive_sec: float = _SSE_KEEPALIVE_SEC,
    preamble: bytes | None = None,
    on_chunk: Callable[[dict[str, Any]], None] | None = None,
    on_write_error: Callable[[BaseException], None] | None = None,
) -> None:
    """Write chat SSE chunks, emitting comment keepalives on idle.

    Keepalives must **not** wrap ``agen.__anext__()`` in ``anyio.fail_after``.
    Cancelling ``__anext__`` tears down ChatManager / ChannelCore, so the browser
    gets early ``[DONE]`` while Session is still waiting on the model — SPA then
    spins forever on "syncing" and the assistant reply is never committed.

    ``preamble`` is the frame between the response headers and the first chunk
    (callers use it to send the turn id to the frontend); ``on_chunk`` reports the
    content actually written, chunk by chunk; ``on_write_error`` reports **the write
    that failed**. All three exist only so the caller can truthfully answer "what
    happened on this stream"; none of them take part in any control flow.
    """
    send, recv = anyio.create_memory_object_stream[dict[str, Any]](64)
    pump_error: Exception | None = None

    async def pump() -> None:
        nonlocal pump_error
        try:
            async with send, aclosing(chunks) as stream:
                async for chunk in stream:
                    await send.send(chunk)
        except Exception as exc:
            # ** anyio wraps child-task exceptions into an ExceptionGroup **. The
            # caller ``_serve_chat_sse`` returns ``str(e)`` to the SPA; without
            # catching it here and re-raising it as-is, the frontend only sees
            # "unhandled errors in a TaskGroup" and the real cause (for example
            # the ``[Free Quota Exceeded]`` marker on a 402) stays buried in the
            # group, so the quota dialog never fires.
            pump_error = exc
            raise

    async def write(data: bytes) -> None:
        """Write once to the response; on failure report to the caller first, then
        re-raise (the upstream cancellation semantics are unchanged, word for
        word)."""
        try:
            await resp.write(data)
        except Exception as e:
            if on_write_error is not None:
                on_write_error(e)
            raise

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(pump)
            async with recv:
                if preamble is not None:
                    await write(preamble)
                while True:
                    try:
                        with anyio.fail_after(keepalive_sec):
                            chunk = await recv.receive()
                    except TimeoutError:
                        # Keepalive must still detect a gone client. Swallowing every
                        # write failure here left ChatManager / Session running after
                        # SPA Stop, so the early-committed user message stayed in
                        # history and the next send saw both the aborted question and
                        # the edited one (the model reasoned over both messages
                        # together).
                        try:
                            await write(b": keepalive\n\n")
                        except Exception as e:
                            logger.info(f"Chat SSE client gone during keepalive for session {session_id!r}: {e!r}")
                            raise
                        logger.debug(f"Chat SSE keepalive for session {session_id!r}")
                        continue
                    except anyio.EndOfStream:
                        break
                    data = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                    if on_chunk is not None:
                        on_chunk(chunk)
                    await write(data.encode())
                    logger.debug(f"Chat SSE chunk: {data[:1000]}")
    except BaseException:
        # The child-task exception was already caught; outside the group re-raise
        # it as-is, keeping the ChannelError type and message unchanged.
        # Non-pump exceptions (such as the client dropping the stream) still
        # propagate as they were (ExceptionGroup), so the caller's handling of
        # those is unchanged.
        if pump_error is not None:
            raise pump_error from None
        raise


async def _handle_openapi(request: web.Request) -> web.Response:
    """Report only the paths this process actually registered — each
    ``register_*_routes`` raises its own flag."""
    body = render_openapi(desktop=bool(request.app.get("openapi_desktop")))
    return web.Response(text=body, content_type="application/json")


def _json(data: object, status: int = 200) -> web.Response:
    return web.Response(
        text=json.dumps(data, ensure_ascii=False),
        content_type="application/json",
        status=status,
    )


def _error(message: str, status: int) -> web.Response:
    return _json({"error": message}, status=status)


async def _read_json(request: web.Request) -> dict[str, Any] | None:
    """Read a JSON request body; return ``None`` on invalid or non-object input so
    the caller can answer 400.

    ``/auth/*`` uses this rather than ``await request.json()`` directly: the auth
    endpoints face SPA forms, so invalid JSON should be a clean 400 instead of
    being caught by an except and turned into a 500.

    The only caller lives in ``desktop/_routes.py`` (``/auth/*`` moved into the
    product package along with its assembly function). It stays in the skeleton
    because it only knows "how to parse an HTTP request body", not anything about
    login — same category as ``_json`` / ``_error``, and any further product
    surface would need it just the same.
    """
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _ai_data(info: AiInfo, sentinel: str = "") -> dict[str, Any]:
    """Shape an ``AiInfo`` for the wire: **configuration status, never the key**.

    Sending ``asdict(info)`` directly would ship ``api_key`` in plaintext to
    every ``/ais`` caller -- a field the OpenAPI ``AiInfo`` schema never declared, so the
    documented contract and the actual response disagreed. Shaping here is what makes
    them agree, and it is the same reason ``_session_data`` exists: ``asdict`` serialises
    whatever the dataclass happens to carry, which is the wrong default for a response.

    Three derived fields replace it, because spa-v2 genuinely consumed the key and
    deleting it outright would have changed visible behaviour rather than just removing a
    field:

    * ``api_key_configured`` -- whether a key is set at all.
    * ``api_key_kind`` -- ``none`` / ``free`` / ``own``. The free-model sentinel is a
      contract value shared with the SPA, not a credential, so classifying server-side is
      safe and less error-prone than shipping plaintext for the client to compare.
    * ``api_key_tail`` -- the last 4 characters, and only for an own key. The SPA already
      displayed exactly this much (``maskApiKeyTip`` never showed more); doing the
      truncation here means the full key no longer crosses the wire at all.

    *sentinel* is the surface's free-model placeholder, passed in rather than imported:
    this module is kernel and must not name a product (``kernel-literal`` in
    ``scripts/check_repo_boundaries.py``). Defaulting to ``""`` means a surface that
    configures no free model classifies every non-empty key as ``own``, which is correct
    for it.
    """
    data = asdict(info)
    # Runtime-only, and a URL: it never goes out (the fingerprint is the only thing built from it).
    data.pop("effective_base_url", None)
    key = str(data.pop("api_key", "")).strip()
    if not key:
        kind, tail = "none", ""
    elif is_sentinel(key, sentinel):
        kind, tail = "free", ""
    else:
        kind, tail = "own", key[-4:]
    # ``free`` counts as configured: the sentinel *is* a configured value, it just is
    # not the caller's own key. Only ``none`` means "nothing set".
    data["api_key_configured"] = kind != "none"
    data["api_key_kind"] = kind
    data["api_key_tail"] = tail
    return data


def _session_data(info: SessionInfo) -> dict[str, Any]:
    data = asdict(info)
    if data.get("backend_type") == "ai":
        data["ai_id"] = data["backend_id"]
    # ``scheduler`` is a property derived from active_schedules, so asdict omits
    # it — add it back explicitly; the REST / SPA contract is unchanged.
    data["active_schedules"] = list(info.active_schedules)
    data["deactive_schedules"] = list(info.deactive_schedules)
    data["scheduler"] = info.scheduler
    return data


async def create_core_app(
    aim: AIManager,
    sm: SessionManager,
    tm: TitleManager,
    rm: RouterManager | None = None,
    *,
    default_agent: str = "",
    default_workspace: str = "",
    language: str = DEFAULT_LANGUAGE,
    appdata: str = "",
    scheduler_ai_id: str = "",
    schedm: SchedulerManager | None = None,
    sum_m: SummaryManager | None = None,
    free_sentinel: str = "",
    secrets: SecretStore | None = None,
) -> web.Application:
    """The skeleton shared by every product surface: core managers + the routes
    every surface needs.

    This **only knows about** the ``runtime`` managers: no tray, no Windows drive
    letters, no login. Product-specific pieces are attached on top by the caller —

    .. code-block:: python

        app = await create_core_app(aim, sm, tm, rm=rm)
        await register_desktop_routes(app, favicon_path=..., authm=...)

    Each ``register_*`` lives in its own product package — for the desktop surface
    that is ``desktop/_routes.py`` — and the caller takes it from there (the only
    call site is ``gateway/__init__.py``). Living in this file would make the
    skeleton depend backwards on product symbols just to prepare their inputs,
    leaving "the skeleton does not know about product surfaces" as discipline
    only, with no structure behind it. The direction is one-way: product packages
    depend on the skeleton, the skeleton never touches product packages. For the
    check command see "dependency direction" in ``gateway/AGENTS.md``; this file
    should not contain even one import line from a product package, which is why
    the example above deliberately shows only the calls and no import statements
    (an import would be caught as a violation by the check's grep).

    One function taking every surface's parameters would build each surface's
    managers in every container (the Windows drive-letter enumerator included).
    """
    app = web.Application(client_max_size=100 * 1024 * 1024)
    app["aim"] = aim
    app["rm"] = rm
    app["sm"] = sm
    app["tm"] = tm
    app["sum_m"] = sum_m if sum_m is not None else SummaryManager()
    # Owns the scheduler Sessions: one per workspace, created on demand, hidden
    # from SPA / state. Gateway.run passes its own instance (also needed by
    # startup restore); standalone tests may omit it.
    app["schedm"] = schedm or SchedulerManager(_sm=sm, _ai_id=scheduler_ai_id)
    app["cm"] = ChatManager()
    app["hm"] = HistoryManager()
    app["todom"] = TodoManager()
    app["default_agent"] = default_agent
    app["default_workspace"] = default_workspace
    app["language"] = normalize_language(language)
    app["appdata"] = appdata
    # The surface's free-model placeholder, injected rather than imported: ``_ai_data``
    # has to tell that sentinel apart from a real key to classify it as ``free``, and
    # the skeleton may not name a product to do so. Empty = this surface has no free
    # model, so every non-empty key is the caller's own.
    app["free_sentinel"] = free_sentinel
    # Where provider keys are stored (``None`` in tests and REST-only callers that keep
    # keys in memory). Deleting an AI removes its stored key from here.
    app["secrets"] = secrets
    # ``GET /openapi.json`` reports only the paths this process actually
    # registered — each register_* raises its own flag (see the switches in
    # ``_openapi.build_openapi_spec``).
    app["openapi_desktop"] = False

    app.router.add_get("/openapi.json", _handle_openapi)
    app.router.add_post("/ais", _create_ai)
    app.router.add_delete("/ais/{ai_id}", _delete_ai)
    app.router.add_get("/ais", _list_ais)
    app.router.add_post("/routers", _create_router)
    app.router.add_delete("/routers/{router_id}", _delete_router)
    app.router.add_get("/routers", _list_routers)
    app.router.add_post("/sessions", _create_session)
    app.router.add_delete("/sessions/{session_id}", _delete_session)
    app.router.add_post("/sessions/{session_id}/relocate", _relocate_session)
    app.router.add_get("/sessions", _list_sessions)
    app.router.add_get("/titles", _list_titles)
    app.router.add_post("/titles", _set_title)
    app.router.add_post("/titles/generate", _generate_title)
    app.router.add_get("/summaries", _list_summaries)
    app.router.add_post("/summaries", _set_summary)
    app.router.add_post("/summaries/generate", _generate_summary)
    app.router.add_get("/defaults", _get_defaults)
    app.router.add_get("/sessions/{session_id}/history", _get_history)
    app.router.add_get("/sessions/{session_id}/recipients", _get_recipients)
    app.router.add_get("/sessions/{session_id}/todos", _get_todos)
    app.router.add_get("/sessions/{session_id}/todo-segments", _list_todo_segments)
    app.router.add_get("/sessions/{session_id}/todo-segments/{segment_id}", _get_todo_segment)
    app.router.add_post("/sessions/{session_id}/todo-segments/{segment_id}", _set_todo_segment_label)
    app.router.add_post("/sessions/{session_id}/chat", _handle_chat)
    app.router.add_post("/sessions/{session_id}/approvals/{request_id}", _answer_approval)
    return app


async def _create_ai(request: web.Request) -> web.Response:
    aim: AIManager = request.app["aim"]
    try:
        body = await request.json()
        # ``clone_from``: create under a new id reusing an existing AI's key, **without
        # the key crossing the wire**. The SPA needs this to rebind a Session whose
        # bound AI is gone (``bootstrapAi.ensureSessionAi``): it cannot re-POST
        # ``current.api_key``, because ``GET /ais`` does not return it, and an empty
        # ``api_key`` cannot mean "reuse the existing one" -- it is
        # indistinguishable from "no key configured".
        source_id = str(body.get("clone_from", "")).strip()
        if source_id:
            source = next((i for i in await aim.list_all() if i.id == source_id), None)
            if source is None:
                return _error(f"AI {source_id!r} not found", status=404)
            # The reused key stays with the host it was given for: a different
            # ``base_url`` would send the stored key to a host the caller chose.
            base_url = body.get("base_url", source.base_url)
            if base_url != source.base_url:
                return _error("clone_from keeps the source AI's base_url; send api_key to change it", status=400)
            api_key, provider = source.api_key, body.get("provider", source.provider)
            model = body.get("model", source.model)
        else:
            api_key = body["api_key"]
            provider, model, base_url = body["provider"], body["model"], body["base_url"]
        info = await aim.create(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            id=body.get("id", ""),
            max_context_tokens=int(body.get("max_context_tokens", -1)),
        )
        return _json(_ai_data(info, request.app["free_sentinel"]), status=201)
    except (TypeError, ValueError, KeyError) as e:
        return _error(str(e), status=400)
    except Exception as e:
        logger.error(f"Unexpected error creating AI: {e!r}")
        return _error(str(e), status=500)


async def _delete_ai(request: web.Request) -> web.Response:
    aim: AIManager = request.app["aim"]
    ai_id = request.match_info["ai_id"]
    try:
        await aim.delete(ai_id)
        secrets: SecretStore | None = request.app.get("secrets")
        if secrets is not None:
            # A deleted model must not leave its provider key behind in the keychain
            # or the plaintext fallback file.
            await secrets.delete_secret(ai_key_ref(ai_id))
        return _json({"id": ai_id, "status": "stopped"})
    except LookupError as e:
        return _error(str(e), status=404)
    except Exception as e:
        logger.error(f"Unexpected error deleting AI {ai_id!r}: {e!r}")
        return _error(str(e), status=500)


async def _list_ais(request: web.Request) -> web.Response:
    aim: AIManager = request.app["aim"]
    sentinel: str = request.app["free_sentinel"]
    return _json([_ai_data(i, sentinel) for i in await aim.list_all()])


async def _create_router(request: web.Request) -> web.Response:
    rm: RouterManager | None = request.app["rm"]
    if rm is None:
        return _error("Router manager is not configured", status=503)
    try:
        body = await request.json()
        info = await rm.create(
            name=body["name"],
            mode=body["mode"],
            router_ai_id=body["router_ai_id"],
            upstreams=[
                RouterUpstreamInfo(
                    backend_type=item["backend_type"],
                    backend_id=item["backend_id"],
                    description=item["description"],
                )
                for item in body["upstreams"]
            ],
            router_timeout=body.get("router_timeout"),
            target_timeout=body.get("target_timeout"),
            max_context_chars=body.get("max_context_chars", 12_000),
            id=body.get("id", ""),
        )
        return _json(asdict(info), status=201)
    except (TypeError, ValueError, KeyError) as e:
        return _error(str(e), status=400)
    except LookupError as e:
        return _error(str(e), status=404)
    except Exception as e:
        logger.error(f"Unexpected error creating Router: {e!r}")
        return _error(str(e), status=500)


async def _delete_router(request: web.Request) -> web.Response:
    rm: RouterManager | None = request.app["rm"]
    if rm is None:
        return _error("Router manager is not configured", status=503)
    router_id = request.match_info["router_id"]
    try:
        await rm.delete(router_id)
        return _json({"id": router_id, "status": "stopped"})
    except RouterDependencyError as e:
        return _error(str(e), status=409)
    except LookupError as e:
        return _error(str(e), status=404)
    except Exception as e:
        logger.error(f"Unexpected error deleting Router {router_id!r}: {e!r}")
        return _error(str(e), status=500)


async def _list_routers(request: web.Request) -> web.Response:
    rm: RouterManager | None = request.app["rm"]
    return _json([] if rm is None else [asdict(info) for info in await rm.list_all()])


async def _create_session(request: web.Request) -> web.Response:
    """POST /sessions — accepts optional ``agent`` (else Gateway default)."""
    sm: SessionManager = request.app["sm"]
    schedm: SchedulerManager = request.app["schedm"]
    try:
        body = await request.json()
        backend_type = body.get("backend_type", "ai")
        backend_id = body.get("backend_id", body.get("ai_id", ""))
        info = await sm.create(
            backend_type=backend_type,
            backend_id=backend_id,
            id=body.get("id", ""),
            workspace=body.get("workspace", ""),
            agent=body.get("agent", ""),
        )
        # This workspace's schedules are owned by its dedicated scheduler
        # Session, not fired by this session.
        await schedm.ensure(info.workspace, ai_id=info.backend_id, agent=info.agent)
        return _json(_session_data(info), status=201)
    except (TypeError, ValueError, KeyError) as e:
        return _error(str(e), status=400)
    except LookupError as e:
        return _error(str(e), status=404)
    except Exception as e:
        logger.error(f"Unexpected error creating session: {e!r}")
        return _error(str(e), status=500)


async def _delete_session(request: web.Request) -> web.Response:
    sm: SessionManager = request.app["sm"]
    hm: HistoryManager = request.app["hm"]
    tm: TitleManager = request.app["tm"]
    sum_m: SummaryManager = request.app["sum_m"]
    session_id = request.match_info["session_id"]
    try:
        workspace = sm.get_workspace(session_id)
        await sm.delete(session_id)
        appdata = str(request.app.get("appdata") or "")
        await hm.delete(workspace, session_id, appdata=appdata)
        await delete_session_todo_files(session_id, appdata=appdata)
        await tm.delete(session_id)
        await sum_m.delete(session_id)
        return _json({"id": session_id, "status": "stopped"})
    except LookupError as e:
        return _error(str(e), status=404)
    except Exception as e:
        logger.error(f"Unexpected error deleting session {session_id!r}: {e!r}")
        return _error(str(e), status=500)


async def _relocate_session(request: web.Request) -> web.Response:
    """POST /sessions/{id}/relocate — copy to new workspace/agent, then delete old.

    Deliberate: do not hot-patch a live Session's roots. Tools and the agent package
    are bound at create time; equivalent rebind = new Session + artifact copy +
    delete. Disk deliverables under the old workspace are not moved.
    """
    sm: SessionManager = request.app["sm"]
    schedm: SchedulerManager = request.app["schedm"]
    hm: HistoryManager = request.app["hm"]
    tm: TitleManager = request.app["tm"]
    sum_m: SummaryManager = request.app["sum_m"]
    old_id = request.match_info["session_id"]
    appdata = str(request.app.get("appdata") or "")
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return _error("body must be a JSON object", status=400)
        workspace = str(body.get("workspace") or "").strip()
        if not workspace:
            return _error("workspace is required", status=400)
        agent_raw = body.get("agent")
        agent = str(agent_raw).strip() if isinstance(agent_raw, str) else ""

        old = sm.get_info(old_id)
        if old.scheduler:
            return _error("cannot relocate a scheduler session", status=400)

        new_agent = agent if agent else old.agent
        new_info = await sm.create(
            backend_type=old.backend_type,
            backend_id=old.backend_id,
            workspace=workspace,
            agent=new_agent,
        )
        await copy_session_artifacts(
            old_session_id=old_id,
            new_session_id=new_info.id,
            old_workspace=old.workspace,
            appdata=appdata,
        )
        # The approval follows the history (same backend, same receivers), copied under the
        # per-session lock so a concurrent rewrite is never copied half-done.
        await hm.copy_approval(old_id, new_info.id, appdata=appdata, alive=lambda: sm.has(new_info.id))
        titles = tm.get_all()
        if old_id in titles:
            await tm.set(new_info.id, titles[old_id])
        summaries = sum_m.get_all()
        if old_id in summaries:
            await sum_m.set(new_info.id, summaries[old_id])

        await sm.delete(old_id)
        await hm.delete(old.workspace, old_id, appdata=appdata)
        await delete_session_todo_files(old_id, appdata=appdata)
        await tm.delete(old_id)
        await sum_m.delete(old_id)

        await schedm.ensure(new_info.workspace, ai_id=new_info.backend_id, agent=new_info.agent)
        payload = _session_data(new_info)
        payload["relocated_from"] = old_id
        return _json(payload, status=201)
    except LookupError as e:
        return _error(str(e), status=404)
    except (TypeError, ValueError, KeyError) as e:
        return _error(str(e), status=400)
    except Exception as e:
        logger.error(f"Unexpected error relocating session {old_id!r}: {e!r}")
        return _error(str(e), status=500)


async def _list_sessions(request: web.Request) -> web.Response:
    sm: SessionManager = request.app["sm"]
    return _json([_session_data(info) for info in await sm.list_all()])


async def _list_titles(request: web.Request) -> web.Response:
    tm: TitleManager = request.app["tm"]
    return _json(tm.get_all())


async def _set_title(request: web.Request) -> web.Response:
    tm: TitleManager = request.app["tm"]
    try:
        body = await request.json()
        sid = body["id"]
        await tm.set(sid, body["title"])
        return _json({"id": sid, "title": body["title"]})
    except (KeyError, TypeError) as e:
        return _error(str(e), status=400)
    except Exception as e:
        logger.error(f"Unexpected error setting title: {e!r}")
        return _error(str(e), status=500)


async def _session_ai_socket(request: web.Request, sid: str) -> str:
    """Resolve the AI socket used for title/summary generation for *sid*."""
    aim: AIManager = request.app["aim"]
    sm: SessionManager = request.app["sm"]
    sessions = await sm.list_all()
    sess = next((s for s in sessions if s.id == sid), None)
    if not sess:
        raise LookupError("Session not found")
    if sess.backend_type == "ai":
        return aim.get_socket(sess.backend_id)
    rm: RouterManager | None = request.app["rm"]
    if rm is None:
        raise LookupError("Router manager is not configured")
    info = rm.get(sess.backend_id)
    if info.mode == "fallback":
        return rm.get_socket(sess.backend_id)
    if info.router_ai_id is None:
        raise LookupError("Router control AI is not configured")
    return aim.get_socket(info.router_ai_id)


async def _generate_title(request: web.Request) -> web.Response:
    tm: TitleManager = request.app["tm"]
    try:
        body = await request.json()
        sid = body["id"]
        user_text = body.get("user_text", "")
        assistant_text = body.get("assistant_text", "")
        expected = str(body.get("expected_recipients") or "")
    except (KeyError, TypeError) as e:
        return _error(str(e), status=400)

    try:
        ai_socket = await _session_ai_socket(request, sid)
    except LookupError as e:
        return _error(str(e), status=404)
    # Same guard as chat: title text is built from the conversation and goes to the
    # session's backend, so it may only go where the user approved.
    refused = await _check_recipients(request, sid, expected=expected)
    if refused is not None:
        return refused

    title = await tm.generate(sid, ai_socket, user_text, assistant_text)
    if title:
        return _json({"id": sid, "title": title})
    logger.warning(f"Title generation returned no result for session {sid!r}")
    return _error("Failed to generate title", status=500)


async def _list_summaries(request: web.Request) -> web.Response:
    sum_m: SummaryManager = request.app["sum_m"]
    return _json(sum_m.get_all())


async def _set_summary(request: web.Request) -> web.Response:
    sum_m: SummaryManager = request.app["sum_m"]
    try:
        body = await request.json()
        sid = body["id"]
        await sum_m.set(sid, body["summary"])
        return _json({"id": sid, "summary": body["summary"]})
    except (KeyError, TypeError) as e:
        return _error(str(e), status=400)
    except Exception as e:
        logger.error(f"Unexpected error setting summary: {e!r}")
        return _error(str(e), status=500)


async def _generate_summary(request: web.Request) -> web.Response:
    sum_m: SummaryManager = request.app["sum_m"]
    try:
        body = await request.json()
        sid = body["id"]
        user_text = body.get("user_text", "")
        assistant_text = body.get("assistant_text", "")
        expected = str(body.get("expected_recipients") or "")
    except (KeyError, TypeError) as e:
        return _error(str(e), status=400)

    try:
        ai_socket = await _session_ai_socket(request, sid)
    except LookupError as e:
        return _error(str(e), status=404)
    refused = await _check_recipients(request, sid, expected=expected)
    if refused is not None:
        return refused

    summary = await sum_m.generate(sid, ai_socket, user_text, assistant_text)
    if summary:
        return _json({"id": sid, "summary": summary})
    logger.warning(f"Summary generation returned no result for session {sid!r}")
    return _error("Failed to generate summary", status=500)


async def _get_defaults(request: web.Request) -> web.Response:
    """GET /defaults — shared path defaults for Session creators + AppData announce.

    Returns ``{agent, workspace, appdata}``. ``appdata`` is the root that holds
    history, Gateway state and todos. Clients may omit ``agent`` on POST /sessions;
    SessionManager still applies the same default.
    """
    agent = request.app.get("default_agent") or await resolve_default_agent()
    workspace = request.app.get("default_workspace") or await resolve_default_workspace()
    appdata = request.app.get("appdata") or await resolve_appdata_root()
    prefs = request.app.get("uiprefs")
    saved = await prefs.language() if prefs is not None else ""
    language = normalize_language(saved or request.app.get("language") or DEFAULT_LANGUAGE)
    return _json({"agent": agent, "workspace": workspace, "appdata": appdata, "language": language})


async def _get_history(request: web.Request) -> web.Response:
    sm: SessionManager = request.app["sm"]
    hm: HistoryManager = request.app["hm"]
    session_id = request.match_info["session_id"]
    try:
        workspace = sm.get_workspace(session_id)
    except LookupError:
        return _error(f"Session '{session_id}' not found", status=404)
    messages = await hm.get(workspace, session_id, appdata=str(request.app.get("appdata") or ""))
    return _json(messages)


def _destination_fingerprint(ai: AiInfo | None) -> str:
    """Opaque fingerprint of where a request really goes: scheme, host, port, path, provider, model.

    The public receiver row shows only the hostname, so two AIs on the same host but a
    different port or path look identical to the user. The revision must tell them apart,
    so it is bound to this instead. It is hashed and **never** sent out: no URL, userinfo,
    query, fragment or key can be read back from it. Host case and a trailing slash do not
    count as a different destination.
    """
    if ai is None:
        return ""
    # What the AI actually started with; the configured string is only the fallback for a
    # record that was never spawned (an empty configured URL is resolved from the environment
    # when the AI starts, so the configured value alone does not say where requests go).
    url = (ai.effective_base_url or ai.base_url).strip()
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        scheme, host, port = "", "", None
        parts = urlsplit("")
    canon = json.dumps(
        [scheme, host, port, parts.path.rstrip("/"), ai.provider, ai.model],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _recipient(role: str, label: str, ai: AiInfo | None, fallback_label: str) -> dict[str, str]:
    """One recipient row. Only the host of ``base_url`` goes out: no path, query, userinfo or key.

    An AI that no longer exists is still listed (empty provider/model/host) rather than
    dropped: the user should see that a slot exists, not a shorter list than reality.

    The row carries a private ``_dest`` (see ``_destination_fingerprint``) used only to
    compute the revision. ``_public_recipients`` strips it before anything leaves the process.
    """
    host = ""
    if ai is not None:
        try:
            host = urlsplit(ai.effective_base_url or ai.base_url).hostname or ""
        except ValueError:
            host = ""
    return {
        "role": role,
        "label": label or (ai.model if ai is not None else "") or fallback_label,
        "provider": ai.provider if ai is not None else "",
        "model": ai.model if ai is not None else "",
        "host": host,
        "_dest": _destination_fingerprint(ai),
    }


def _public_recipients(recipients: list[dict[str, str]]) -> list[dict[str, str]]:
    """The rows as the user is shown them: hostname-only, no private fingerprint."""
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in recipients]


def _expand_recipients(
    backend_type: str,
    backend_id: str,
    ais: dict[str, AiInfo],
    rm: RouterManager | None,
    seen_routers: frozenset[str],
) -> list[dict[str, str]]:
    """Everyone who receives the conversation when a request goes to this backend.

    routing: selector + every candidate; aggregation: every candidate + aggregator;
    fallback: every candidate in upstream order (any of them may be the one that ends
    up answering, so all are listed). A nested Router is expanded in place.
    """
    if backend_type == "ai":
        return [_recipient("direct", "", ais.get(backend_id), backend_id)]
    if rm is None or backend_id in seen_routers or not rm.has(backend_id):
        return []
    info = rm.get(backend_id)
    seen = seen_routers | {backend_id}
    control: list[dict[str, str]] = []
    if info.router_ai_id is not None:
        role = "selector" if info.mode == "routing" else "aggregator"
        control = [_recipient(role, "", ais.get(info.router_ai_id), info.router_ai_id)]
    candidate_role = "fallback" if info.mode == "fallback" else "candidate"
    candidates: list[dict[str, str]] = []
    for up in info.upstreams:
        if up.backend_type == "router":
            candidates.extend(_expand_recipients("router", up.backend_id, ais, rm, seen))
        else:
            candidates.append(_recipient(candidate_role, up.description, ais.get(up.backend_id), up.backend_id))
    return control + candidates if info.mode == "routing" else candidates + control


def _recipients_revision(recipients: list[dict[str, str]]) -> str:
    """Revision of an ordered receiver list.

    Order matters (fallback order is part of the destination). It covers every shown field
    **and** the private destination fingerprint, so a replacement on the same host but a
    different port, path or scheme is a different revision even though the user-visible row
    is unchanged. The hash cannot be reversed into a URL or a key.
    """
    canon = json.dumps(
        [[r["role"], r["provider"], r["model"], r["host"], r["label"], r.get("_dest", "")] for r in recipients],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]


@dataclass
class _RecipientsView:
    recipients: list[dict[str, str]]
    revision: str
    history_rows: int
    backend_type: str
    backend_id: str
    exists: bool
    approved: dict[str, Any] | None


async def _recipients_view(request: web.Request, session_id: str, info: SessionInfo) -> _RecipientsView:
    """What the Gateway would forward to *right now*, plus what the user approved for it."""
    aim: AIManager = request.app["aim"]
    rm: RouterManager | None = request.app["rm"]
    hm: HistoryManager = request.app["hm"]
    appdata = str(request.app.get("appdata") or "")
    ais = {a.id: a for a in await aim.list_all()}
    exists = info.backend_id in ais if info.backend_type == "ai" else rm is not None and rm.has(info.backend_id)
    full = _expand_recipients(info.backend_type, info.backend_id, ais, rm, frozenset())
    return _RecipientsView(
        recipients=_public_recipients(full),
        revision=_recipients_revision(full),
        history_rows=await hm.count_rows(info.workspace, session_id, appdata=appdata),
        backend_type=info.backend_type,
        backend_id=info.backend_id,
        exists=exists,
        approved=await hm.read_approval(session_id, appdata=appdata),
    )


def _recipients_changed(view: _RecipientsView) -> web.Response:
    """409 for a send that would reach receivers the user has not approved."""
    return _json(
        {
            "error": "The receivers of this conversation changed since you last approved them.",
            "code": "recipients_changed",
            "revision": view.revision,
            "recipients": view.recipients,
            "history_messages": view.history_rows,
            "backend": {"type": view.backend_type, "id": view.backend_id, "exists": view.exists},
        },
        status=409,
    )


async def _check_recipients(
    request: web.Request,
    session_id: str,
    *,
    expected: str = "",
    approve: str = "",
) -> web.Response | None:
    """The guard. ``None`` = go ahead; otherwise the 409 to return before anything is forwarded.

    The check and the forwarding happen in the same request, so there is no window between
    "the user approved" and "it was sent". Rules:

    - no history rows: nothing to reuse; the current set is approved on the spot (first turn);
    - ``expected`` given and not the current revision: refuse (the caller looked at a
      different destination than the one that is live now);
    - ``approve`` given: it is stored only if it **is** the current revision, so a stale retry
      can never approve a destination the user was not shown;
    - otherwise the stored approval must equal the current revision. A missing, unreadable or
      different approval on a session with history counts as "differs".
    """
    hm: HistoryManager = request.app["hm"]
    sm: SessionManager = request.app["sm"]
    appdata = str(request.app.get("appdata") or "")
    try:
        info = sm.get_info(session_id)
    except LookupError:
        return None  # the route's own 404 handling reports the missing session
    view = await _recipients_view(request, session_id, info)

    def still_there() -> bool:
        return sm.has(session_id)

    if not view.exists:
        # Bound AI / Router is gone: the turn would fail or re-bind elsewhere; never "approved".
        return _recipients_changed(view)
    approved_rev = view.approved["revision"] if view.approved else ""
    if expected and expected != view.revision:
        logger.info(f"Refusing send for session {session_id!r}: expected revision is stale")
        return _recipients_changed(view)
    if approve:
        if approve != view.revision:
            logger.info(f"Refusing approval for session {session_id!r}: not the live revision")
            return _recipients_changed(view)
        await hm.write_approval(session_id, view.revision, view.recipients, appdata=appdata, alive=still_there)
        return None
    if view.history_rows == 0:
        await hm.write_approval(session_id, view.revision, view.recipients, appdata=appdata, alive=still_there)
        return None
    if approved_rev != view.revision:
        logger.info(f"Refusing send for session {session_id!r}: receivers not approved (rev {view.revision})")
        return _recipients_changed(view)
    return None


async def _get_recipients(request: web.Request) -> web.Response:
    """GET /sessions/{id}/recipients: who a turn on this session sends the conversation to.

    Read-only view of registry state. ``history_messages`` is the row count of the
    session's JSONL, i.e. what a model switch would carry over. Never returns a key or a
    full base_url (see ``_recipient``).

    Optional ``?backend_type=ai|router&backend_id=<id>`` answers a **what-if**: the list
    that would apply if the session were bound to that typed backend, so a client can
    show (and later verify) the exact destination before it changes anything. Both
    parameters or neither (400 otherwise); an unknown backend is 404. The response's
    ``backend`` says which typed backend was evaluated and whether it still exists.
    """
    sm: SessionManager = request.app["sm"]
    aim: AIManager = request.app["aim"]
    rm: RouterManager | None = request.app["rm"]
    hm: HistoryManager = request.app["hm"]
    session_id = request.match_info["session_id"]
    try:
        info = sm.get_info(session_id)
    except LookupError:
        return _error(f"Session '{session_id}' not found", status=404)
    backend_type = request.query.get("backend_type", "").strip()
    backend_id = request.query.get("backend_id", "").strip()
    if bool(backend_type) != bool(backend_id):
        return _error("backend_type and backend_id must be given together", status=400)
    ais = {a.id: a for a in await aim.list_all()}
    if not backend_type:
        backend_type, backend_id = info.backend_type, info.backend_id
        explicit = False
    else:
        if backend_type not in ("ai", "router"):
            return _error("backend_type must be either 'ai' or 'router'", status=400)
        explicit = True
    exists = backend_id in ais if backend_type == "ai" else rm is not None and rm.has(backend_id)
    if explicit and not exists:
        return _error(f"{backend_type} '{backend_id}' not found", status=404)
    full = _expand_recipients(backend_type, backend_id, ais, rm, frozenset())
    recipients = _public_recipients(full)
    rows = await hm.count_rows(info.workspace, session_id, appdata=str(request.app.get("appdata") or ""))
    logger.debug(
        f"Recipients for session {session_id!r} via {backend_type} {backend_id!r}: "
        f"{len(recipients)} recipient(s), {rows} history row(s)"
    )
    # ``backend`` names what was evaluated and whether it still exists: a session whose bound
    # AI was deleted is **pending a re-bind** (its next turn moves the history to another
    # model), which the recipients rows alone cannot express.
    return _json(
        {
            "recipients": recipients,
            "history_messages": rows,
            "backend": {"type": backend_type, "id": backend_id, "exists": exists},
            "revision": _recipients_revision(full),
            "approved": await hm.read_approval(session_id, appdata=str(request.app.get("appdata") or "")),
        }
    )


async def _answer_approval(request: web.Request) -> web.Response:
    """Forward ``{"approve": bool}`` to the Session waiting on a tool approval request."""
    sm: SessionManager = request.app["sm"]
    try:
        socket = sm.get_socket(request.match_info["session_id"])
    except LookupError:
        return _error(f"Session '{request.match_info['session_id']}' not found", status=404)
    body = await _read_json(request)
    if body is None or not isinstance(body.get("approve"), bool):
        return _error('Body must be {"approve": true|false}', status=400)
    async with ChannelCore(socket) as core:
        answered = await core.answer_approval(request.match_info["request_id"], body["approve"])
    if not answered:
        return _error("No pending approval with this id", status=404)
    return _json({"ok": True})


async def _get_todos(request: web.Request) -> web.Response:
    """Read session todos (AppData preferred; legacy workspace path dual-read)."""
    sm: SessionManager = request.app["sm"]
    todom: TodoManager = request.app["todom"]
    session_id = request.match_info["session_id"]
    try:
        workspace = sm.get_workspace(session_id)
    except LookupError:
        return _error(f"Session '{session_id}' not found", status=404)
    appdata = str(request.app.get("appdata") or "")
    return _json(await todom.get(workspace, session_id, appdata=appdata))


async def _list_todo_segments(request: web.Request) -> web.Response:
    """List todo sub-task segments for a session (newest first)."""
    sm: SessionManager = request.app["sm"]
    todom: TodoManager = request.app["todom"]
    session_id = request.match_info["session_id"]
    if not sm.has(session_id):
        return _error(f"Session '{session_id}' not found", status=404)
    appdata = str(request.app.get("appdata") or "")
    return _json(await todom.list_segments(session_id, appdata=appdata))


async def _get_todo_segment(request: web.Request) -> web.Response:
    """Get one todo segment including todos[]."""
    sm: SessionManager = request.app["sm"]
    todom: TodoManager = request.app["todom"]
    session_id = request.match_info["session_id"]
    segment_id = request.match_info["segment_id"]
    if not sm.has(session_id):
        return _error(f"Session '{session_id}' not found", status=404)
    appdata = str(request.app.get("appdata") or "")
    seg = await todom.get_segment(session_id, segment_id, appdata=appdata)
    if seg is None:
        return _error(f"Todo segment '{segment_id}' not found", status=404)
    return _json(seg)


async def _set_todo_segment_label(request: web.Request) -> web.Response:
    """Patch a segment label (e.g. from the turn summary). Body: {label}."""
    sm: SessionManager = request.app["sm"]
    todom: TodoManager = request.app["todom"]
    session_id = request.match_info["session_id"]
    segment_id = request.match_info["segment_id"]
    if not sm.has(session_id):
        return _error(f"Session '{session_id}' not found", status=404)
    try:
        body = await request.json()
    except (ValueError, TypeError) as e:
        return _error(f"Invalid request: {e}", status=400)
    if not isinstance(body, dict):
        return _error("Request body must be a JSON object", status=400)
    label = body.get("label")
    if not isinstance(label, str) or not label.strip():
        return _error("label is required", status=400)
    appdata = str(request.app.get("appdata") or "")
    seg = await todom.set_segment_label(session_id, segment_id, label, appdata=appdata)
    if seg is None:
        return _error(f"Todo segment '{segment_id}' not found", status=404)
    return _json(seg)


async def _handle_chat(request: web.Request) -> web.StreamResponse:
    """Bare ``POST /sessions/{id}/chat`` — **performs no identity check at all**;
    see the in-module notes on ``_serve_chat_sse``."""
    outcome = await _serve_chat_sse(request, request.match_info["session_id"])
    return outcome.response


@lru_cache(maxsize=8)
def _client_block_re(open_tag: str, close_tag: str) -> re.Pattern[str]:
    """Matcher for one client-context block shape (cached per tag pair)."""
    return re.compile(rf"{re.escape(open_tag)}[\s\S]*?{re.escape(close_tag)}\s*")


def _with_trusted_prefix(chunks: object, prefix: str) -> list[Any]:
    """Strip any client-context block the client supplied, then prepend the
    trusted block to the first text chunk.

    **The order is part of the evidence**: strip first, add second, so any block
    left in the body necessarily sits **after** the trusted one — the Session side
    only honours the block at the very start
    (``runtime_context.surface_of_message``), and the user cannot change it.
    Stripping without pinning the position would leave a convention as flimsy as
    "whoever's block comes first wins".

    When there is no text chunk (attachments only) one is added — the surface and
    identity hold for this turn just the same, and should not be lost merely
    because the user typed nothing.
    """
    spec = client_context_spec()
    block_re = _client_block_re(spec.open_tag, spec.close_tag)
    cleaned: list[Any] = []
    for chunk in chunks if isinstance(chunks, list) else []:
        # Bind the text to a local variable before type-checking it — the original
        # form passed `isinstance(chunk.get("text"), str)` and then indexed
        # `chunk["text"]`, but ty does not carry the narrowing from the former
        # statement over to the later subscript: all it sees is that
        # `__getitem__`'s key type is `Never`, so the third argument of `re.sub`
        # is not a `str`, and one cause reports two errors. Binding to a local
        # makes the `isinstance` narrowing apply to the value actually used.
        chunk_text = chunk.get("text") if isinstance(chunk, dict) else None
        if isinstance(chunk, dict) and chunk.get("type") == "text" and isinstance(chunk_text, str):
            cleaned.append({**chunk, "text": block_re.sub("", chunk_text)})
        else:
            cleaned.append(chunk)
    for chunk in cleaned:
        if isinstance(chunk, dict) and chunk.get("type") == "text":
            chunk["text"] = prefix + str(chunk.get("text") or "")
            return cleaned
    return [{"type": "text", "text": prefix}, *cleaned]


async def _serve_chat_sse(
    request: web.Request,
    session_id: str,
    *,
    trusted_prefix: str = "",
    command_runner: _CommandRunner | None = None,
    suppress_silent_reply: bool = False,
    turn_id: str = "",
) -> ChatStreamOutcome:
    """Run one chat request as an SSE stream. **Authentication is the caller's job;
    this function does none of it.**

    It was extracted so that an authenticated route and this bare one share a
    single implementation: with a copied function body, details like multipart
    parsing, keepalives and the ``[DONE]`` tail would inevitably go stale in one
    copy — and the stale copy is the path that **can drive the agent to run
    tools**.

    ``session_id`` is passed as a parameter rather than read from ``match_info``:
    both routes happen to name the parameter ``session_id``, but having this
    function recognise some route's placeholder name would write the caller's route
    shape into the core.

    ``trusted_prefix`` is passed in by an **already-authenticated** caller (the web
    application route: surface + the authenticated identity). It (1) strips **all**
    client-context blocks the client put in the body, and (2) prepends itself
    as the trusted block at the very front of this turn's message. Both have to
    happen together — without the stripping, a user can impersonate someone else
    just by typing a block; without the prepending, the tool side gets no
    surface/identity (see the notes on ``session.runtime_context.get_surface``).
    The bare route passes nothing and its behaviour is unchanged byte for byte.

    When ``turn_id`` is non-empty, the stream's first frame is
    ``{"type": "turn", "turn_id": ...}``: the frontend uses it to send one ack after
    receiving the whole stream, which is the only definite evidence of "did this
    turn actually arrive". The bare route passes nothing and no extra frame appears
    in the stream.

    The return value is :class:`ChatStreamOutcome` — it lets the caller truthfully
    know **how much body was written, whether it ran to normal completion, and
    whether the client had already gone**. The response itself is in
    ``outcome.response``.

    The skeleton's route not authenticating is intentional — it serves the local
    machine (channel, toolchain) over loopback, any public exposure is decided
    by a reverse proxy allowlist in front of it, and no
    half-true check gets added here.

    ``command_runner`` is injected by the caller and intercepts commands **before
    the model** (currently only the web application's ``/clear``): it receives the
    plain-text view of this turn's message, returns ``None`` to mean "not a
    command, go to the model as usual", and returning a string makes that sentence
    the body of this turn (protocol unchanged: one text frame + ``[DONE]``). The
    bare route passes nothing — its behaviour is unchanged byte for byte.

    ``suppress_silent_reply`` is likewise opened by the caller as needed (see
    ``_suppress_silent_reply``): ``NO_REPLY`` is an internal sentinel and should
    never show up in any interface. Off by default, because it fixes a gap on the
    **web application** entry point, and turning it on for the bare route would
    incidentally change that route's behaviour too.
    """
    sm: SessionManager = request.app["sm"]
    cm: ChatManager = request.app["cm"]
    try:
        channel_socket = sm.get_socket(session_id)
    except LookupError:
        return ChatStreamOutcome(response=_error(f"Session '{session_id}' not found", status=404))

    if await sm.refresh_agent_missing(session_id):
        recorded = sm.get_info(session_id).agent
        logger.warning(f"Chat refused for session {session_id!r}: capability pack missing at {recorded!r}")
        return ChatStreamOutcome(
            response=_error(
                "The capability pack recorded for this session is gone "
                f"({recorded}). It was not replaced with the default pack. "
                "Put the pack back at that path, or start a new session and choose a pack. "
                "This turn was not sent to the model.",
                status=409,
            )
        )

    guard_fields: dict[str, str] = {}
    try:
        if request.content_type and "multipart" in request.content_type:
            data = await request.post()
            raw = data.get("chunks")
            raw_chunks = json.loads(str(raw)) if raw else []
            if not isinstance(raw_chunks, list):
                return ChatStreamOutcome(response=_error("chunks must be a JSON array", status=400))
            body: dict[str, Any] = {"chunks": raw_chunks}
            guard_fields = {
                "expected_recipients": str(data.get("expected_recipients") or ""),
                "approve_recipients": str(data.get("approve_recipients") or ""),
            }
            if str(data.get("approvals") or "") == "true":
                body["approvals"] = True
            for file_field in data.getall("file", []):
                fname = getattr(file_field, "filename", None)
                if fname:
                    content = await anyio.to_thread.run_sync(file_field.file.read)  # ty: ignore
                    data_b64 = b64encode(content).decode()
                    body["chunks"].append({"type": "blob", "name": fname, "data": data_b64})
        else:
            body = await request.json()
            if not isinstance(body, dict):
                return ChatStreamOutcome(response=_error("Request body must be a JSON object", status=400))
    except (ValueError, TypeError) as e:
        return ChatStreamOutcome(response=_error(f"Invalid request: {e}", status=400))

    # Receiver guard: refuse **before** anything is forwarded or any command runs. It sits
    # in this one shared function so the bare route and any authenticated route get it.
    # ``expected_recipients`` / ``approve_recipients`` ride beside ``chunks`` (multipart
    # fields or JSON keys) and are not part of the turn.
    expected = (
        str(guard_fields.get("expected_recipients") or "")
        if guard_fields
        else str(body.pop("expected_recipients", "") or "")
    )
    approve = (
        str(guard_fields.get("approve_recipients") or "")
        if guard_fields
        else str(body.pop("approve_recipients", "") or "")
    )
    refused = await _check_recipients(request, session_id, expected=expected, approve=approve)
    if refused is not None:
        return ChatStreamOutcome(response=refused)

    # Command detection reads the **user's original text**, and must run before the
    # trusted block is prepended — after prepending, the body starts with
    # the client-context block and a ``/clear`` is no longer "the whole message is the
    # command".
    command_reply: str | None = None
    if command_runner is not None:
        command_reply = await command_runner(_chat_text_only(body))

    if trusted_prefix:
        body["chunks"] = _with_trusted_prefix(body.get("chunks"), trusted_prefix)

    resp = web.StreamResponse(
        status=200,
        reason="OK",
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    outcome = ChatStreamOutcome(response=resp)
    try:
        await resp.prepare(request)
    except Exception:
        logger.warning(f"Failed to prepare SSE response for session {session_id!r}, client likely disconnected")
        return outcome

    preamble = (
        f"data: {json.dumps({'type': 'turn', 'turn_id': turn_id}, ensure_ascii=False)}\n\n".encode()
        if turn_id
        else None
    )

    def absorb(chunk: dict[str, Any]) -> None:
        """Accumulate the **final body**: reasoning / tool / blob are process and do
        not count as "this turn's result"."""
        piece = chunk.get("text")
        if chunk.get("type") == "text" and isinstance(piece, str):
            outcome.text += piece

    def note_write_error(error: BaseException) -> None:
        outcome.write_failed = True
        logger.info(f"Chat SSE client gone for session {session_id!r}: {error!r}")

    if command_reply is not None:
        # Commands do not reach the model: the receipt still goes out as an SSE text
        # frame, and the frontend need not know "this one never asked the model".
        logger.info(f"Chat command handled without a model turn for session {session_id!r}")
        source: AsyncGenerator[dict[str, Any]] = _single_text_stream(command_reply)
    else:
        source = cm.handle(
            channel_socket,
            body,
            session_id=session_id,
            appdata_root=str(request.app.get("appdata") or ""),
        )
        if suppress_silent_reply:
            source = _suppress_silent_reply(source)

    try:
        # Long tool / first-token waits yield nothing for minutes; keep the browser
        # fetch alive with SSE comments (ignored by readSSE) without cancelling
        # the upstream ChatManager generator — see `_write_chat_sse_with_keepalive`.
        await _write_chat_sse_with_keepalive(
            resp,
            source,
            session_id=session_id,
            preamble=preamble,
            on_chunk=absorb,
            on_write_error=note_write_error,
        )
        outcome.completed = True
    except Exception as e:
        logger.warning(f"Chat error for session {session_id!r}: {e!r}")
        with suppress(Exception):
            await resp.write(f"data: {json.dumps({'type': 'error', 'error': str(e)}, ensure_ascii=False)}\n\n".encode())
    finally:
        with suppress(Exception):
            await resp.write(b"data: [DONE]\n\n")
    return outcome


def _chat_text_only(body: dict[str, Any]) -> str:
    """The **plain-text** view of this turn's message; returns an empty string as
    soon as there is a single non-text chunk.

    Command detection uses it: a turn carrying attachments must not throw the
    user's files away just because the body happens to contain a command. An empty
    string can never be recognised as a command (commands all start with ``/``), so
    "return the empty string" is exactly equivalent to "do not treat this as a
    command".
    """
    raw = body.get("chunks")
    if not isinstance(raw, list) or not raw:
        return ""
    texts: list[str] = []
    for chunk in raw:
        if not isinstance(chunk, dict) or chunk.get("type") != "text":
            return ""
        text = chunk.get("text")
        if isinstance(text, str):
            texts.append(text)
    return "\n".join(texts)
