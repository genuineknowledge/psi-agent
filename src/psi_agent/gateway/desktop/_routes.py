"""Desktop route assembly — ``register_desktop_routes()`` and its own handlers.

This function does not live in ``gateway/server.py``: there the skeleton layer
would have to import symbols from this package backwards just to prepare its
inputs (`AttentionHub` / `AuthManager` / `is_cloud_free_model` /
`inject_app_name` / `UIPrefs` / `WorkspaceManager`). While the assembly function
sits in the skeleton, the skeleton **has to** know about each product surface,
so the boundary is a question of which file owns the code, not of discipline.
With it in the product package the dependency direction is single: product
package → skeleton, and the skeleton knows nothing about this package (for the
check see "dependency direction" in ``gateway/AGENTS.md``).

``_json`` / ``_error`` are still imported from the skeleton: they are used over a
hundred times by the core handlers and belong to the skeleton itself, this layer
merely reuses them — the direction is product → skeleton, which is the allowed one.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import anyio
from aiohttp import web
from loguru import logger

from psi_agent.appdata import (
    is_upload_path,
    legacy_upload_disposition,
    upload_record_for_path,
    uploads_root_dir,
    verify_upload_bytes,
)
from psi_agent.gateway.desktop._attention import AttentionHub
from psi_agent.gateway.desktop._auth_manager import AuthManager
from psi_agent.gateway.desktop._free_model import is_cloud_free_model
from psi_agent.gateway.desktop._spa_assets import (
    SpaAssets,
    app_version,
    is_frozen,
    missing_spa_page,
    prepare_spa_v2_assets,
    unbuilt_spa_page,
)
from psi_agent.gateway.desktop._spa_shell import DEFAULT_APP_NAME, inject_app_name
from psi_agent.gateway.desktop._ui_prefs import UIPrefs
from psi_agent.gateway.desktop._workspace_manager import WorkspaceManager
from psi_agent.gateway.server import _error, _json, _read_json
from psi_agent.i18n import normalize_language
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.session.file_serving import MAX_FILE_BYTES

#: Paths any caller may load: the static frontend and the liveness probe. Everything
#: else acts on this machine (sessions, chat, tool approvals, history, the AI pool,
#: login, local files), so a caller that is not the local user is refused.
_PUBLIC_PATHS: frozenset[str] = frozenset({"/", "/health", "/favicon.ico", "/spa", "/spa-v2"})
_PUBLIC_PREFIXES: tuple[str, ...] = ("/spa/", "/spa-v2/")

#: Host header values that denote "this machine". Compared after stripping the port.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _host_without_port(host: str) -> str:
    """Strip the port from a Host header value. IPv6 literals keep their brackets."""
    value = host.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[: end + 1] if end != -1 else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _is_local_caller(request: web.Request) -> bool:
    """Whether this request came from the local user.

    The transport peer address is the decisive signal -- it is the one thing a remote
    caller cannot choose. The Host header is checked **as well**, not instead: a
    loopback peer carrying an unexpected Host is a DNS-rebinding attempt, where a page
    on some other origin resolves a name to 127.0.0.1 so the browser sends requests
    that look local. A present ``Origin`` must name this Gateway, which refuses
    cross-site requests a page sends straight to the loopback address. The browser is
    local; the instructions are not.
    """
    peer = request.transport.get_extra_info("peername") if request.transport else None
    peer_host = str(peer[0]).lower() if isinstance(peer, tuple) and peer else ""
    # Strip an IPv4-mapped IPv6 prefix (``::ffff:127.0.0.1``) before comparing.
    if peer_host.startswith("::ffff:"):
        peer_host = peer_host[len("::ffff:") :]
    if peer_host not in {"127.0.0.1", "::1", "localhost"}:
        return False
    host = request.headers.get("Host", "")
    if not host:
        # HTTP/1.1 requires Host. Absent means a handcrafted request, not a browser.
        return False
    if _host_without_port(host) not in _LOOPBACK_HOSTS:
        return False
    # A browser names the page that sent a request in ``Origin``. A page on another site
    # can still make a loopback peer send a "simple" POST (``text/plain``, no preflight)
    # with a loopback Host, so a present Origin must be this Gateway itself. Clients that
    # are not browsers usually send no Origin, and the SPA sends its own.
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    return origin.lower() in {f"http://{host.lower()}", f"https://{host.lower()}"}


@web.middleware
async def _local_only_management(request: web.Request, handler: Any) -> web.StreamResponse:
    """Refuse every route except the static frontend to anything but the local user.

    The caller identity has to be *defined* once these routes can be reached beyond
    trusted local clients, and an unexpected Host or Origin has to be handled explicitly.
    ``--listen 0.0.0.0`` makes that reachable, so the definition is:
    **the caller is the local user, evidenced by a loopback peer address, a loopback
    Host, and no Origin other than this Gateway.** Anything else is refused with 403 and
    logged, rather than quietly served.

    This is defence in depth, not the primary fix. Provider keys no longer appear in any
    response (see ``server._ai_data``), so a request with an
    untrusted Host header leaks nothing regardless of this check.
    What the check adds is that a remote caller or a DNS-rebinding page cannot change this
    machine's login or model pool, read sessions, start a turn, or answer a tool approval.
    The list is of what is public rather than what is protected, so a new route is
    local-only until someone decides otherwise.

    It lives on the desktop surface deliberately. The skeleton's routes do not
    authenticate on purpose -- it serves the local machine over loopback and leaves any
    exposure decision to a reverse proxy allowlist (see the note in
    ``server.stream_chat``). A desktop client has no reverse proxy in front of it, so
    the surface that knows "there is one local user at a keyboard" is the one that can
    state who the caller must be.
    """
    path = request.path
    public = path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES)
    if not public and not _is_local_caller(request):
        peer = request.transport.get_extra_info("peername") if request.transport else None
        logger.warning(
            f"Rejected a non-local request: {request.method} {path} "
            f"peer={peer!r} Host={request.headers.get('Host', '')!r} "
            f"Origin={request.headers.get('Origin', '')!r}"
        )
        return _error("This Gateway is available to local clients only", status=403)
    return await handler(request)


async def _handle_spa_v2(request: web.Request) -> web.HTTPFound:
    raise web.HTTPFound("/spa-v2/index.html")


async def _handle_spa_legacy(request: web.Request) -> web.HTTPFound:
    """v1's old path → v2. Installed bookmarks, caches, and still-open old tabs
    should not get a bare 404 when refreshed."""
    raise web.HTTPFound("/spa-v2/index.html")


def _gateway_spa_root() -> anyio.Path:
    """Package dir that owns ``spa-v2/`` (tests may monkeypatch).

    The frontend tree moved into ``gateway/desktop/`` along with the rest of the
    desktop surface. The assembly function moved in as well, so this derives the
    path directly from **this module's** ``__file__`` — no more detour through
    importing the ``desktop`` package object (that detour existed only because the
    caller lived in the skeleton). Getting it wrong makes SPA static assets 404
    silently: when ``await spa_dist.exists()`` is false, static is not even
    registered and nothing is reported.
    """
    return anyio.Path(__file__).parent


#: Minimum interval (seconds) between ERROR logs when frontend assets are missing.
#: A refresh storm should not flood the log, but at least one traceable record
#: should be left within any given hour.
_SPA_MISSING_LOG_INTERVAL_SEC = 60.0


def _note_spa_missing(request: web.Request) -> None:
    """Throttled logging of "the process is alive but the frontend files are
    gone", a state that is otherwise hard to diagnose."""
    now = time.monotonic()
    last = float(request.app.get("spa_missing_logged_at") or 0.0)
    if now - last < _SPA_MISSING_LOG_INTERVAL_SEC:
        return
    request.app["spa_missing_logged_at"] = now
    assets: SpaAssets = request.app["spa_v2_assets"]
    logger.error(
        f"SPA v2 index missing at request time: expected={assets.index_path or '(none)'!r} "
        f"source={assets.source} frozen={is_frozen()} — Gateway is alive, but the UI cannot be served"
    )


async def _handle_spa_v2_index(request: web.Request) -> web.Response:
    app_name: str = request.app["app_name"]
    assets: SpaAssets = request.app["spa_v2_assets"]
    template: str | None = None
    if assets.index_path:
        path = anyio.Path(assets.index_path)
        if await path.is_file():
            template = await path.read_text(encoding="utf-8")
    if template is None:
        prefs: UIPrefs = request.app["uiprefs"]
        language = await prefs.effective_language(str(request.app.get("language") or ""))
        if assets.source == "unbuilt":
            page = unbuilt_spa_page(app_name, language)
        else:
            _note_spa_missing(request)
            page = missing_spa_page(app_name, language)
        return web.Response(
            text=page,
            status=503,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )
    body = inject_app_name(template, app_name)
    # index references hashed JS; if the browser caches an old index it keeps
    # hitting the old bundle (you rebuild and still do not see the UI change).
    # no-store is deliberate; the asset files can still be cached long-term by
    # static.
    return web.Response(
        text=body,
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def _handle_health(request: web.Request) -> web.Response:
    """SPA liveness probe. **Reports both** the process state and the frontend
    asset state truthfully; do not collapse the two into a single bool.

    * ``ok`` — the process can answer requests (necessarily true if we got here;
      reserved for future upstream dependency checks).
    * ``spa_v2`` — ``index.html`` really is readable right now. It becomes false
      when the file is deleted at runtime, and the frontend uses that to show "the
      page still works, but refreshing will fail" instead of blindly reconnecting.
    """
    assets: SpaAssets = request.app["spa_v2_assets"]
    spa_ok = bool(assets.index_path) and await anyio.Path(assets.index_path).is_file()
    started = float(request.app.get("gateway_started_at") or 0.0)
    return _json(
        {
            "ok": True,
            "spa_v2": spa_ok,
            "spa_source": assets.source if spa_ok or assets.source == "unbuilt" else "missing",
            "version": assets.version if spa_ok else "",
            "app_version": app_version(),
            "pid": os.getpid(),
            "frozen": is_frozen(),
            "uptime_sec": round(time.monotonic() - started, 1) if started else 0.0,
        }
    )


async def _handle_favicon(request: web.Request) -> web.FileResponse:
    favicon_path: str = request.app["favicon_path"]
    logger.debug(f"Serving favicon from {favicon_path!r}")
    return web.FileResponse(favicon_path)


async def _request_attention(request: web.Request) -> web.Response:
    """SPA pings this when a background chat turn finishes — flash tray/webview."""
    attention: AttentionHub = request.app["attention"]
    # schedule_notify is non-blocking; do not await tray pulse on the request path.
    attention.schedule_notify()
    return _json({"ok": True})


async def _get_survey_pref(request: web.Request) -> web.Response:
    """GET /ui/prefs/survey — has the user already dismissed the survey popup?

    Server-side because the SPA origin's port changes every startup (random port),
    which silently voids any ``localStorage`` flag. See ``_ui_prefs``.
    """
    prefs: UIPrefs = request.app["uiprefs"]
    return _json({"done": await prefs.survey_done()})


async def _set_survey_pref(request: web.Request) -> web.Response:
    """POST /ui/prefs/survey — record that the survey popup was dismissed.

    Body ``{"done": bool}``; missing/non-bool ``done`` is treated as ``true``
    since the only caller is the dismiss action.
    """
    prefs: UIPrefs = request.app["uiprefs"]
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    done = body.get("done") if isinstance(body, dict) else None
    await prefs.set_survey_done(done if isinstance(done, bool) else True)
    return _json({"done": await prefs.survey_done()})


async def _get_language_pref(request: web.Request) -> web.Response:
    """GET /ui/prefs/language — effective app language for the SPA.

    User choice (``ui-prefs.json``) wins over the boot-time default so the
    language switch survives Gateway restarts on a new random port.
    """
    prefs: UIPrefs = request.app["uiprefs"]
    return _json({"language": await prefs.effective_language(str(request.app.get("language") or ""))})


async def _set_language_pref(request: web.Request) -> web.Response:
    """POST /ui/prefs/language — persist the in-app language switch."""
    prefs: UIPrefs = request.app["uiprefs"]
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    raw = body.get("language") if isinstance(body, dict) else ""
    language = normalize_language(str(raw))
    await prefs.set_language(language)
    # New sessions built after the switch should already speak the new language.
    os.environ["HAITUN_LANG"] = language
    # Deliberately does not touch the native tray: its language is fixed at startup and
    # follows this preference after a restart. pystray 0.19.5 has no thread-safe menu
    # update (macOS setMenu_ and the Win32 menu handle are changed on the caller's
    # thread), so a relabel from this request would race the tray's own loop.
    return _json({"language": language})


async def _get_cwd(request: web.Request) -> web.Response:
    wm: WorkspaceManager = request.app["wm"]
    return _json({"cwd": wm.get_cwd()})


async def _list_workspace_places(request: web.Request) -> web.Response:
    wm: WorkspaceManager = request.app["wm"]
    return _json(await wm.list_places())


async def _browse_workspace(request: web.Request) -> web.Response:
    wm: WorkspaceManager = request.app["wm"]
    path = request.query.get("path") or str(anyio.Path.cwd())
    kind = request.query.get("kind") or "directory"
    q = request.query.get("q") or ""
    try:
        return _json(await wm.browse(path, kind=kind, q=q))
    except (OSError, PermissionError, FileNotFoundError, NotADirectoryError) as e:
        return _error(str(e), status=400)


def _norm_fs(path: str) -> str:
    """Case- and separator-normalized path for containment checks."""
    return os.path.normcase(os.path.normpath(path))


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


async def _resolved(raw: str) -> str:
    """Resolve symlinks/``..`` before any containment check."""
    return _norm_fs(str(await anyio.Path(raw).resolve()))


async def _authorized_roots(request: web.Request, session_id: str) -> list[str]:
    """Roots a browser request may read from, all derived **server-side**.

    With a session id, the **only** root is that session's workspace. This is the
    The boundary here: a model-emitted ``[SEND:/home/user/.ssh/id_rsa]`` must not become
    readable merely because home is a place the file picker shows. Inbound uploads
    are a separate case handled by the ledger.

    Omitting ``session_id`` is not a permission. The file-picker places (cwd,
    home, desktop, documents, downloads) stay browse-only. History attachments
    that pass a session id still resolve that session's workspace.
    """
    if not session_id:
        return []
    roots: list[str] = []
    sm = request.app.get("sm")
    if sm is not None:
        try:
            workspace = sm.get_workspace(session_id)
        except (KeyError, LookupError):
            workspace = ""
        if workspace:
            roots.append(await _resolved(workspace))
    return roots


async def _containing_allowed_root(candidate: str, allowed: list[str]) -> str | None:
    """The allowed root that contains *candidate*, or ``None``."""
    resolved = await _resolved(candidate)
    for root in allowed:
        if _within(resolved, root):
            return root
    return None


async def _validated_root_param(candidate: str, allowed: list[str]) -> str | None:
    """Resolve a caller-supplied root, but only if it narrows an allowed root."""
    resolved = await _resolved(candidate)
    if any(_within(resolved, root) for root in allowed):
        return resolved
    return None


async def _read_workspace_file(request: web.Request) -> web.Response:
    """Read one file for preview, **authorized by a server-side record**.

    Two paths, and neither trusts a path string on its own:

    - an inbound upload under ``~/Downloads/.psi``: a matching v2 ledger record
      for this session authorizes it. A path-only legacy line is not an
      identity: the file is opened when it is still inside that directory, and
      a missing or escaped path says the original contents cannot be verified;
    - any other file: the path must sit under that session's workspace. A missing
      ``session_id`` authorizes nothing. A caller-supplied ``root`` is accepted
      only when it narrows the session workspace.
    """
    wm: WorkspaceManager = request.app["wm"]
    path = request.query.get("path") or ""
    root_param = request.query.get("root") or ""
    session_id = request.query.get("session_id") or ""
    appdata = request.app.get("appdata") or ""

    unverified = False
    if is_upload_path(path):
        record = await upload_record_for_path(appdata_root=appdata, session_id=session_id, path=path)
        if record is not None:
            # The ledger digest is what the user attached. Bytes that no longer match
            # it must not be restored as if they were the original.
            if record.size > MAX_FILE_BYTES:
                # Same ceiling as the session's file serving. Judged on the recorded
                # size so an oversized file is neither hashed nor read into memory.
                return _json(
                    {"error": f"upload exceeds {MAX_FILE_BYTES} bytes", "code": "upload_too_large"},
                    status=413,
                )
            verdict = await verify_upload_bytes(record)
            if verdict == "changed":
                return _json(
                    {"error": "upload content no longer matches the recorded digest", "code": "upload_changed"},
                    status=409,
                )
            if verdict == "missing":
                return _json(
                    {"error": "upload file is missing", "code": "upload_missing"},
                    status=404,
                )
        else:
            # A path-only line is not a v2 identity. The file still on disk under
            # the upload root is the located original; a missing file cannot be
            # checked, so the response says so instead of a bare refusal.
            disposition = await legacy_upload_disposition(
                appdata_root=appdata,
                session_id=session_id,
                requested_path=path,
            )
            if disposition == "unverifiable":
                # Same shape as the typed upload errors (``error`` + ``code``): the UI
                # tells "the original cannot be checked" from a plain refusal.
                return _json(
                    {"error": "original contents cannot be verified", "code": "upload_unverifiable"},
                    status=403,
                )
            if disposition != "located":
                return _error("file is not an authorized upload for this session", status=403)
            # Viewable, but the ledger line has no digest: say so in the response so the UI
            # does not present these bytes as the verified original.
            unverified = True
        root = str(uploads_root_dir())
    else:
        allowed = await _authorized_roots(request, session_id)
        if not allowed:
            return _error("this session has no authorized file root", status=403)
        if root_param:
            root = await _validated_root_param(root_param, allowed)
            if root is None:
                return _error("root is not an authorized location", status=403)
        else:
            root = await _containing_allowed_root(path, allowed)
            if root is None:
                return _error("path is outside the authorized locations", status=403)

    try:
        payload: dict[str, object] = dict(await wm.read_file(path, root=root))
    except ValueError as e:
        return _error(str(e), status=400)
    except FileNotFoundError as e:
        return _error(str(e), status=404)
    except PermissionError as e:
        return _error(str(e), status=403)
    except (OSError, IsADirectoryError) as e:
        return _error(str(e), status=400)
    if unverified:
        payload["unverified"] = True
    return _json(payload)


async def _reveal_workspace_path(request: web.Request) -> web.Response:
    """POST /workspace/reveal — open OS file manager at path (select file if possible)."""
    wm: WorkspaceManager = request.app["wm"]
    try:
        body = await request.json()
    except Exception:
        return _error("Invalid JSON body", status=400)
    if not isinstance(body, dict):
        return _error("Body must be a JSON object", status=400)
    path = body.get("path")
    if not isinstance(path, str):
        return _error("path is required", status=400)
    try:
        return _json(await wm.reveal(path))
    except ValueError as e:
        return _error(str(e), status=400)
    except FileNotFoundError as e:
        return _error(str(e), status=404)
    except OSError as e:
        return _error(str(e), status=400)


# ------------------------------------------------------- Authentication (/auth/*)
#
# These routes are registered only when the cloud endpoint is non-empty (see
# register_desktop_routes). When it is empty the whole auth set is not loaded and
# the existing local single-user flow has zero regressions — that is the
# precondition for landing this change safely.
#
# The Gateway side deliberately does only **forwarding + local credential
# management**: it holds no provider secrets (putting a cloud access key or a mail-service key
# in the installer is equivalent to publishing them) and makes no authorization
# decisions (the user is the administrator of their own machine, so client-side
# checks can be bypassed). Code sending and authentication both happen in the
# cloud.


def _auth(request: web.Request) -> AuthManager:
    return request.app["authm"]


def _auth_reply(status: int, body: dict[str, Any]) -> web.Response:
    """Forward the cloud response to the SPA as-is.

    ``status == 0`` means the cloud is unreachable — turn that into a 502, rather
    than passing 0 as an HTTP status code (aiohttp raises) or disguising it as a
    200.
    """
    if status == 0:
        return _json(body, status=502)
    return _json(body, status=status)


async def _auth_status(request: web.Request) -> web.Response:
    """Current login state. The SPA uses it to decide whether to show the login
    prompt or the identity information; contains no token.

    It also warms the connection along the way: the SPA necessarily probes this
    endpoint when mounting the login panel, which makes it the most natural moment
    to pre-warm — so not a single line of the frontend needs to change. The handler
    itself only reads memory and does not call the cloud, and ``nudge_warm`` merely
    drops a task into the task group and returns, so adding the warm-up does not
    make this response any slower.
    """
    authm = _auth(request)
    await authm.nudge_warm()
    return _json(authm.status())


async def _auth_send_code(request: web.Request) -> web.Response:
    """Ask the cloud to send a verification code (phone number or email)."""
    body = await _read_json(request)
    if body is None:
        return _error("invalid_request", status=400)
    status, data = await _auth(request).send_code(
        phone=str(body.get("phone", "")),
        email=str(body.get("email", "")),
    )
    return _auth_reply(status, data)


async def _refresh_free_models(request: web.Request) -> None:
    """The login state changed, so make the free models' sockets fetch a token
    again.

    ** Why this must be explicit **: the key handed to ``Ai`` is fixed when the
    socket is constructed, and what ``AiInfo.api_key`` stores is a sentinel — the
    dedup key cannot see the token change, so no rebuild happens on its own.
    Without this: after logging in as a different account the old token (already
    revoked by the cloud) is still used for requests, giving 401 all the way; and
    worse, the free models keep working after logout.

    Rebuild only, never delete: the model list and the Session bindings are left
    untouched, so the user sees no flicker at all.
    """
    authm: AuthManager = request.app["authm"]
    aim: AIManager = request.app["aim"]
    await aim.refresh_where(lambda info: is_cloud_free_model(info.api_key, info.base_url, authm.endpoint))


async def _auth_verify(request: web.Request) -> web.Response:
    """Verify the code. Existing users log straight in; for new users the manager
    holds the tempToken back and does not hand it out."""
    body = await _read_json(request)
    if body is None:
        return _error("invalid_request", status=400)
    status, data = await _auth(request).verify(
        code=str(body.get("code", "")),
        phone=str(body.get("phone", "")),
        email=str(body.get("email", "")),
    )
    # Existing users already get their real token at this step; new users have to go
    # through /complete, which refreshes there as well.
    if status == 200:
        await _refresh_free_models(request)
    return _auth_reply(status, data)


async def _auth_bind(request: web.Request) -> web.Response:
    """While logged in, bind a phone number / email to the current account. Reuses
    code sending; verification goes through the cloud's /identities/*."""
    body = await _read_json(request)
    if body is None:
        return _error("invalid_request", status=400)
    status, data = await _auth(request).bind(
        code=str(body.get("code", "")),
        phone=str(body.get("phone", "")),
        email=str(body.get("email", "")),
    )
    return _auth_reply(status, data)


async def _auth_unbind(request: web.Request) -> web.Response:
    """Unbind one login method. The cloud intercepts "unbinding the last identity"
    and answers with last_identity."""
    status, data = await _auth(request).unbind(request.match_info.get("provider", ""))
    return _auth_reply(status, data)


async def _auth_complete(request: web.Request) -> web.Response:
    """The second stage of two-stage registration: create the account and exchange
    for a real token. The tempToken is taken from the in-process holding area."""
    body = await _read_json(request)
    if body is None:
        return _error("invalid_request", status=400)
    status, data = await _auth(request).complete(display_name=str(body.get("displayName", "")))
    if status == 200:
        await _refresh_free_models(request)
    return _auth_reply(status, data)


async def _auth_me(request: web.Request) -> web.Response:
    status, data = await _auth(request).me()
    return _auth_reply(status, data)


async def _auth_logout(request: web.Request) -> web.Response:
    status, data = await _auth(request).logout()
    # Refresh unconditionally: even when the cloud is unreachable the local
    # credential has already been cleared (logout_local), so the sockets must
    # follow, otherwise the free models keep working after logout.
    await _refresh_free_models(request)
    return _auth_reply(status, data)


async def _auth_devices(request: web.Request) -> web.Response:
    """List the logged-in devices."""
    status, data = await _auth(request).list_devices()
    return _auth_reply(status, data)


async def _auth_revoke_device(request: web.Request) -> web.Response:
    """Kick one device out; that device gets a 401 on its next request."""
    status, data = await _auth(request).revoke_device(request.match_info.get("device_id", ""))
    return _auth_reply(status, data)


async def register_desktop_routes(
    app: web.Application,
    *,
    favicon_path: str | None = None,
    app_name: str = DEFAULT_APP_NAME,
    attention: AttentionHub | None = None,
    authm: AuthManager | None = None,
) -> web.Application:
    """Desktop: spa-v2 static assets + tray attention + UI preferences + local
    directory browsing + login.

    The ``AttentionHub`` / ``UIPrefs`` / ``WorkspaceManager`` / ``AuthManager``
    behind these all know desktop concepts (tray, Windows drive letters, local
    credentials), and a non-desktop container would use none of them.

    ``appdata`` is no longer taken separately: ``UIPrefs`` is built from the
    ``app["appdata"]`` the skeleton already recorded — prefs is an ordinary file
    with no lifecycle for anyone to own and nothing worth having the caller inject
    or fake.
    """
    # Registered before any route so it covers the kernel's management endpoints
    # (``/ais``) as well as this surface's own. Middlewares apply per application, and
    # this surface shares the kernel's app object, which is what makes that possible.
    if _local_only_management not in app.middlewares:
        app.middlewares.append(_local_only_management)

    app["wm"] = WorkspaceManager()
    app["favicon_path"] = favicon_path
    app["app_name"] = app_name
    app["attention"] = attention if attention is not None else AttentionHub()
    app["uiprefs"] = await UIPrefs.from_appdata(str(app.get("appdata") or ""))
    app["openapi_desktop"] = True
    app["gateway_started_at"] = time.monotonic()

    spa_root = _gateway_spa_root()
    # A frozen build unpacks dist into %TEMP%\...; copy it to a stable AppData
    # directory before serving. With no appdata (tests, REST-only callers) the dist
    # directory is served directly. A source checkout with no dist is ``unbuilt``.
    appdata = str(app.get("appdata") or "")
    spa_assets = await anyio.to_thread.run_sync(  # ty: ignore[unresolved-attribute]
        prepare_spa_v2_assets,
        str(spa_root / "spa-v2"),
        appdata,
    )
    app["spa_v2_assets"] = spa_assets
    logger.info(
        f"SPA v2 assets: source={spa_assets.source} version={spa_assets.version or '-'} "
        f"root={spa_assets.root or '(missing)'!r} frozen={is_frozen()}"
    )
    if spa_assets.source == "missing":
        logger.error(
            "SPA v2 dist is missing at startup — the UI cannot be served. "
            f"expected={str(spa_root / 'spa-v2' / 'dist')!r} frozen={is_frozen()}"
        )
    elif spa_assets.source == "unbuilt":
        logger.warning(
            "SPA v2 dist is not built — the UI page explains how to build it. "
            f"run npm ci && npm run build in {spa_root / 'spa-v2'}"
        )

    # Register directory redirects before add_static: aiohttp matches static
    # ``/spa-v2/`` first when registered earlier, and show_index=False → 403.
    # v1 has been deleted, but a 302 is kept on the old path: bookmarks and old
    # tabs still open across an upgrade get "reload into the new version" rather
    # than aiohttp's bare 404. ``/spa/{tail}`` cannot catch ``/spa-v2/...`` by
    # mistake (the prefix must be followed by '/').
    app.router.add_get("/health", _handle_health)
    app.router.add_get("/spa", _handle_spa_legacy)
    app.router.add_get("/spa/", _handle_spa_legacy)
    app.router.add_get("/spa/{tail:.*}", _handle_spa_legacy)

    # The index route is **always registered**: when dist is missing it returns a
    # readable 503 page (and logs an ERROR) instead of handing the user aiohttp's
    # bare 404 or a JSON blob of unclear meaning.
    app.router.add_get("/spa-v2/index.html", _handle_spa_v2_index)
    app.router.add_get("/", _handle_spa_v2)
    app.router.add_get("/spa-v2", _handle_spa_v2)
    app.router.add_get("/spa-v2/", _handle_spa_v2)
    if spa_assets.ok and spa_assets.root:
        logger.info(f"SPA v2 (default) enabled, serving {spa_assets.root}")
        app.router.add_static("/spa-v2/", spa_assets.root, show_index=False)
    if favicon_path is not None:
        logger.info(f"Favicon enabled, serving {favicon_path!r} at /favicon.ico")
        app.router.add_get("/favicon.ico", _handle_favicon)

    app.router.add_post("/ui/attention", _request_attention)
    app.router.add_get("/ui/prefs/survey", _get_survey_pref)
    app.router.add_post("/ui/prefs/survey", _set_survey_pref)
    app.router.add_get("/ui/prefs/language", _get_language_pref)
    app.router.add_post("/ui/prefs/language", _set_language_pref)
    app.router.add_get("/workspace/cwd", _get_cwd)
    app.router.add_get("/workspace/places", _list_workspace_places)
    app.router.add_get("/workspace/browse", _browse_workspace)
    app.router.add_get("/workspace/file", _read_workspace_file)
    app.router.add_post("/workspace/reveal", _reveal_workspace_path)

    # Auth routes: registered only when a cloud endpoint is configured. When authm
    # is None **not a single one is registered**, and the existing local
    # single-user flow has zero regressions.
    if authm is not None:
        app["authm"] = authm
        app.router.add_get("/auth/status", _auth_status)
        app.router.add_post("/auth/send-code", _auth_send_code)
        app.router.add_post("/auth/verify", _auth_verify)
        app.router.add_post("/auth/complete", _auth_complete)
        app.router.add_post("/auth/bind", _auth_bind)
        app.router.add_delete("/auth/identities/{provider}", _auth_unbind)
        app.router.add_get("/auth/me", _auth_me)
        app.router.add_post("/auth/logout", _auth_logout)
        app.router.add_get("/auth/devices", _auth_devices)
        app.router.add_delete("/auth/devices/{device_id}", _auth_revoke_device)
        logger.info(f"Auth enabled, proxying to {authm.endpoint}{authm.prefix}")
    return app
