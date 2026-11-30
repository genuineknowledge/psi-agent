"""aiohttp server that binds ``agent.handle_request`` to the channel socket."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
from aiohttp import web
from aiohttp.typedefs import Handler
from loguru import logger

from psi_agent._sockets import create_site
from psi_agent.session import live_agent
from psi_agent.session.file_serving import FileServingError, resolve_within_root

if TYPE_CHECKING:
    from psi_agent.session.agent import SessionAgent


def _make_files_handler(agent: SessionAgent) -> Handler:
    """``GET /files?path=…`` — hand out a file inside the workspace as a byte stream.

    Used for sending files outbound when the Channel cannot read this Session's file
    system: it fetches the bytes and uploads them itself (rationale in
    ``session.file_serving``). The read scope is strictly confined to this Session's
    workspace root; going out of bounds is a 403.

    **No authentication, consistent with ``/chat/completions`` on the same port.** Any
    peer that can reach the port can already drive this Session's agent through
    ``POST /chat/completions`` into reading a file and handing it over, which is strictly
    more powerful than this endpoint, so a key on this route alone would not change what is
    exposed. The boundary is the network (who can reach the port) or authentication on
    **all** routes of this port. See the "known gaps" section of ``session/AGENTS.md``.

    This endpoint therefore does the two things it can: confine reads to the workspace root,
    and **never serve bytes from the private space** — the latter being a capability unique
    to this side, since the channel's guard cannot make that determination from the other side
    (see ``file_serving``).
    """

    async def handle_files(request: web.Request) -> web.StreamResponse:
        raw = request.query.get("path") or ""
        try:
            resolved = await resolve_within_root(raw, agent.workspace_path)
        except FileServingError as e:
            logger.warning(f"GET /files rejected ({e.status}): {e}")
            return web.json_response({"error": str(e)}, status=e.status)
        except OSError as e:
            logger.warning(f"GET /files failed for {raw!r}: {e}")
            return web.json_response({"error": str(e)}, status=400)
        logger.info(f"GET /files serving {str(resolved)!r}")
        # FileResponse uses sendfile, so the whole file is never read into this process's
        # memory.
        return web.FileResponse(
            resolved,
            headers={"Content-Disposition": f'attachment; filename="{resolved.name}"'},
        )

    return handle_files


async def serve_session(*, channel_socket: str, agent: SessionAgent) -> None:
    """Create an aiohttp server that routes channel traffic to the agent.

    - ``POST /chat/completions`` → ``agent.handle_request`` (chat SSE)
    - ``POST /events`` → ``agent.handle_event`` (normalized event envelopes)
    - ``POST /clear`` → ``agent.handle_clear`` (drop the conversation context)
    - ``POST /approvals/{id}`` → ``agent.handle_approval`` (answer a tool approval request)
    - ``POST /new`` → ``agent.handle_new`` (busy preflight for a new session; the spawn
      itself happens in the Gateway's ``SessionManager``)
    - ``GET /files`` → workspace-confined bytes (outbound files for a Channel that cannot read this file system)
    """
    logger.info(f"Starting session server on {channel_socket}")

    # Large conversation contexts (long histories, tool outputs) routinely exceed
    # aiohttp's 1 MiB default body limit, which would reject the request with
    # HTTPRequestEntityTooLarge before it reaches the agent. Match the gateway
    # and AI-forwarder apps' 100 MiB ceiling so the same payloads flow through.
    app = web.Application(client_max_size=100 * 1024 * 1024)
    app.router.add_post("/chat/completions", agent.handle_request)
    app.router.add_post("/events", agent.handle_event)
    # Clear the current session's conversation context — the Session-side half of a
    # channel's ``/clear`` command. **Parsing** the command belongs to the Channel (only it sees the
    # user's raw words), while **ownership** of the conversation belongs to the Session, so
    # the reset can only land here; like ``/events``, this is a sibling entry point for a
    # "non-chat turn".
    app.router.add_post("/clear", agent.handle_clear)
    app.router.add_post("/approvals/{request_id}", agent.handle_approval)
    # The busy preflight for ``/new``: only the Session knows whether a turn is running in
    # this conversation. The actual session switch is performed by the Gateway's
    # ``SessionManager`` (it is the one that owns the other Sessions), so this route changes
    # no state and only replies ready / busy. A non-chat entry point alongside ``/clear``;
    # it does not call the model.
    app.router.add_post("/new", agent.handle_new)
    app.router.add_get("/files", _make_files_handler(agent))

    runner = web.AppRunner(app)
    try:
        await runner.setup()
        site = create_site(runner, channel_socket)
        await site.start()
    except Exception as e:
        logger.error(f"Failed to start session server on {channel_socket}: {e}")
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
        raise

    logger.info(f"Session server listening on {channel_socket}")

    try:
        # Reachable for out-of-band resumes only while actually serving: work that
        # outlived its turn (a product-line OAuth grant) needs a turn to finish in, and a
        # registration outliving the server would resume a conversation with no
        # listener. See ``session.live_agent``.
        with live_agent.register(agent.session_id, agent):
            await anyio.sleep_forever()
    finally:
        logger.info(f"Shutting down session server on {channel_socket}")
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
