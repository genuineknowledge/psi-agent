"""AuthManager -- holder of login state plus client for the cloud auth service.

**This is not a microkernel component.** The top-level packages under
``psi_agent/`` (``ai`` / ``channel`` / ``gateway`` / ``router`` / ``session``)
each have their own ``run()``, their own socket, their own process; auth has
none of that -- no socket, no ``run()``, no independent deployment, and its
lifecycle follows ``Gateway.run()`` exactly. So it is a **Gateway manager**, a
peer of ``TitleManager``, following the same
``_xxx_manager.py`` naming and flat layout.

Responsibility boundary (deliberately narrow):

- Talks HTTP to the cloud auth service only, and **holds no provider secrets** --
  putting an SMS or email provider key in the installer is the same as
  publishing it, so code delivery must be proxied by the cloud.
- Tracks only "who is logged in"; it does not touch the Session layer. User data
  (conversation history / todos / workspace) all stays on the local machine.
  There is no cloud sync, and ``Session`` gains no owner field.
- Phone and email verification codes are **handled entirely in-app, with no
  browser redirect**: OTP is not third-party authorization, and the number and
  the code are already typed into our own UI. Redirects are left to an OAuth flow,
  which this module does not implement.

When ``endpoint`` is empty, ``Gateway`` does not create this manager at all and
does not register ``/auth/*``, so the existing local single-user flow has zero
regression.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import anyio
from loguru import logger

from psi_agent._cloud_endpoints import auth_endpoint
from psi_agent._tls import client_ssl_context
from psi_agent.gateway.desktop._auth_store import AuthStore

# A 401 at the client means the login state is dead: clear local credentials and
# go back to the login screen. There is no silent-renewal logic on the client;
# keeping a session alive while it is used is the service's job.
_UNAUTHORIZED = 401

# Route prefix of the cloud auth service.
#
# The default is ``/auth`` (``/auth/otp``, ``/auth/verify/email``, ...).
#
# An empty string means no prefix. Override with ``PSI_AUTH_PREFIX``
# (``PSI_AUTH_PREFIX=""`` means no prefix).
_DEFAULT_PREFIX = "/auth"


# The cloud auth service address is not hardcoded. For the sources see
# ``psi_agent._cloud_endpoints``: official builds inject
# ``_official_defaults.json``; self-hosted / open-source builds use
# ``PSI_AUTH_ENDPOINT``. All empty = auth is off (Gateway does not mount
# /auth/*), which is fail-closed rather than an error.
def resolve_endpoint(raw: str = "") -> str:
    """Resolve the cloud address. Explicit argument > ``PSI_AUTH_ENDPOINT`` > official build default.

    ``PSI_AUTH_ENDPOINT=""`` (explicitly set to the empty string) means **turn
    auth off**, which is distinct from "never set": never set should take the
    default, while explicitly empty is the user saying no. Conflating the two
    would leave no way to turn it off.
    """
    if raw.strip():
        return raw.strip().rstrip("/")
    return auth_endpoint()


# The cloud narrows ``platform`` to the closed set windows|macos|linux and
# rejects anything outside it. Sending ``sys.platform`` straight through yields
# win32 / darwin, which the server rejects with a 400 and login fails.
# We map to the closed set on the client side.
_PLATFORM_MAP = {
    "win32": "windows",
    "cygwin": "windows",
    "darwin": "macos",
    "linux": "linux",
}


def _resolve_platform(raw: str = "") -> str:
    """Map sys.platform onto the closed set the cloud accepts. Unknown platforms fall back to linux."""
    key = (raw or sys.platform).strip().lower()
    if key in ("windows", "macos", "linux"):
        return key
    return _PLATFORM_MAP.get(key, "linux")


def _resolve_prefix() -> str:
    raw = os.environ.get("PSI_AUTH_PREFIX")
    if raw is None:
        return _DEFAULT_PREFIX
    return raw.rstrip("/")


# Per-request ceiling. Sending a code goes through the cloud and then on to the
# provider, so be generous; but it must be bounded, otherwise a network black
# hole hangs the whole Gateway request.
_TIMEOUT_SECONDS = 30.0

# Connection keepalive duration. aiohttp defaults to 15s, which does not survive
# the gap between any two login steps: typing a phone number takes 5-20s,
# waiting for the SMS 30-90s. At the default, every step is a cold connection
# (TCP 1 RTT + TLS 1 RTT + request 1 RTT), so a high-latency link wastes two
# RTTs per step -- reusing ``self._session`` holds in
# the code, but the network layer never reused a thing.
# The value should stay below the server's idle timeout, otherwise the pool
# accumulates connections the peer has already closed; 120s assumes a server that
# keeps idle connections at least that long. We do not raise it further:
# the largest gap in the whole login flow is about 90s (waiting for the SMS), so
# 120s already covers it, and more would only let idle connections hold
# resources.
_KEEPALIVE_SECONDS = 120.0

# DNS cache. The default is 10s; the cloud address does not change, so there is
# no reason to resolve it over and over.
_DNS_CACHE_SECONDS = 600

# Warm-up throttle. When the SPA mounts the login panel it may fire several
# /auth/status calls in a row, and there is no need to warm up on each one.
_WARM_THROTTLE_SECONDS = 5.0


# Classification of connection failures. The frontend always shows "cannot reach
# the auth service" -- that text is for the user, but diagnosis needs to know
# which of four causes it was, and the fix for each is completely different:
#   certificate -> the CA bundle was not bundled into / cannot be found in the
#                  frozen package (specific to the PyInstaller environment)
#   proxy       -> the proxy config, or the proxy itself, is unreachable
#   DNS         -> the domain cannot be resolved
#   timeout     -> handshake packets were dropped by a device on the path (see
#                  psi_agent._tls)
# Writing just ``repr(exception)`` would also reveal this, but it requires
# whoever reads the log to recognize aiohttp's exception hierarchy; emitting a
# classification word directly makes the diagnosis independent of that
# knowledge.
#
# Order is priority: ClientConnectorCertificateError and
# ClientProxyConnectionError are both subclasses of ClientConnectorError
# (see the aiohttp class hierarchy), so the general class must come last,
# otherwise it swallows every specific cause into "connect".
_FAILURE_KINDS: tuple[tuple[type[BaseException], str], ...] = (
    (aiohttp.ClientConnectorCertificateError, "tls-certificate"),
    (aiohttp.ClientConnectorSSLError, "tls-handshake"),
    (aiohttp.ClientProxyConnectionError, "proxy"),
    (aiohttp.ClientConnectorDNSError, "dns"),
    (aiohttp.ServerTimeoutError, "timeout"),
    (TimeoutError, "timeout"),
    (aiohttp.ClientConnectorError, "connect"),
)


def classify_failure(exc: BaseException | None) -> str:
    """Reduce a connection exception to a readable cause word. Unrecognized ones return ``unknown``."""
    if exc is None:
        return "unknown"
    for exc_type, kind in _FAILURE_KINDS:
        if isinstance(exc, exc_type):
            return kind
    return "unknown"


@dataclass
class AuthManager:
    """Holds the login state and proxies the cloud auth API."""

    endpoint: str = ""
    prefix: str = _DEFAULT_PREFIX
    """Cloud route prefix. Defaults to ``/auth``; pass ``""`` for a root-path deployment."""
    _store: AuthStore | None = None
    _token: str = ""
    _pending_temp_token: str = ""
    """Intermediate state of two-stage registration. Lives in memory only and is
    **never persisted** -- it expires within minutes, so storing it buys nothing
    while putting one more credential on disk."""
    _device_key: str = ""
    _platform: str = ""
    _lock: anyio.Lock = field(default_factory=anyio.Lock)
    _session: aiohttp.ClientSession | None = None
    _tg: Any = None  # anyio.TaskGroup (third-party type ty does not recognize)
    """The Gateway's task group, used only to schedule connection warm-up. If it
    is not injected, warm-up is skipped and functionality is unaffected."""
    _warming: bool = False
    _last_warm: float = 0.0

    @classmethod
    async def create(cls, endpoint: str, appdata_root: str = "", platform: str = "", *, tg: Any = None) -> AuthManager:
        """Build a manager and restore the login state from disk (so login survives a restart).

        ``tg`` is the Gateway's anyio task group, used only for connection
        warm-up; omit it and warm-up is skipped.
        """
        store = await AuthStore.from_appdata(appdata_root)
        token = await store.load_token()
        device_key = await store.device_key()
        mgr = cls(
            endpoint=resolve_endpoint(endpoint),
            prefix=_resolve_prefix(),
            _store=store,
            _token=token,
            _device_key=device_key,
            _platform=_resolve_platform(platform),
            _tg=tg,
        )
        if token:
            logger.info("Restored signed-in state from local credentials (not revalidated; cleared on first 401)")
        return mgr

    async def aclose(self) -> None:
        """Release the HTTP session. Called from the finally block of ``Gateway.run``."""
        if self._session is not None and not self._session.closed:
            with anyio.CancelScope(shield=True):
                await self._session.close()
        self._session = None

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # The connector must be passed explicitly: the default keepalive of
            # 15s does not survive the gap between login steps, see
            # _KEEPALIVE_SECONDS. We do not set enable_cleanup_closed -- under
            # Python 3.14.7 it is already a no-op and raises a
            # DeprecationWarning, and this repository does not allow silencing
            # that warning with a lint-suppression comment.
            # The ssl context must also be passed explicitly: under the default
            # cipher list some networks drop handshake packets, which shows up
            # as "every /auth/* request times out while curl returns
            # instantly". See psi_agent._tls.
            connector = aiohttp.TCPConnector(
                keepalive_timeout=_KEEPALIVE_SECONDS,
                ttl_dns_cache=_DNS_CACHE_SECONDS,
                ssl=client_ssl_context(),
            )
            # trust_env must be set explicitly: aiohttp defaults it to False,
            # i.e. it **ignores** proxy environment variables such as
            # HTTPS_PROXY. Meanwhile the other outbound path in the same product
            # (httpx in the AI layer, see psi_agent.ai._build_http_client)
            # defaults it to True. So on a machine behind a proxy, "chat works
            # but login does not", and the frontend only shows "cannot reach the
            # auth service", giving no hint that the proxy was bypassed -- two
            # outbound paths should not have opposite defaults.
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS),
                trust_env=True,
            )
        return self._session

    async def _attempt(
        self, method: str, path: str, payload: dict[str, Any] | None = None, *, auth: bool = False
    ) -> tuple[int, dict[str, Any]]:
        """Issue one request and reshape the response into the frontend contract.

        Connection exceptions are **not swallowed here**; they propagate to
        ``_call``, which decides whether to retry.
        """
        headers: dict[str, str] = {}
        if auth:
            if not self._token:
                return _UNAUTHORIZED, {"error": "unauthorized"}
            headers["Authorization"] = f"Bearer {self._token}"
        url = f"{self.endpoint}{self.prefix}{path}"
        session = self._ensure_session()
        async with session.request(method, url, json=payload, headers=headers) as resp:
            body: dict[str, Any]
            try:
                body = await resp.json()
            except Exception:
                text = await resp.text()
                body = {"error": "bad_response", "detail": text[:200]}
            if isinstance(body, list):
                # The cloud's ``GET /sessions`` returns a **bare array**. The
                # return type contract here is a dict, but that is no reason to
                # throw the data away -- wrap it in an envelope and pass it on,
                # letting the route layer forward it verbatim.
                # (Falling through to bad_response below would make the device
                # list permanently empty.)
                body = {"items": body}
            elif not isinstance(body, dict):
                body = {"error": "bad_response"}
            # The cloud puts the retry interval in the ``Retry-After``
            # **response header**, not in the body. The SPA's fetch wrapper
            # reads only the body -- so the "try again in 60 seconds" countdown
            # could never obtain the number of seconds and had to either hide it
            # or guess. Copy it into the body here, keeping the frontend
            # contract at "everything is in the body" so that no call site has
            # to reach into headers.
            if "retryAfter" not in body:
                raw_retry = resp.headers.get("Retry-After", "")
                if raw_retry.strip().isdigit():
                    body["retryAfter"] = int(raw_retry.strip())
            return resp.status, body

    async def _call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        auth: bool = False,
        retry: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Issue one cloud request and return ``(status code, response body)``.

        Network exceptions collapse into ``(0, {"error": ...})`` -- the caller
        (the HTTP route) turns that into a 502, rather than letting the
        exception reach aiohttp's middleware and become a 500.

        ``retry`` applies only to idempotent GETs, and must be **enabled
        explicitly at the call site** -- that way, when methods are added for
        new endpoints later, the default lands on the "no retry" side.
        Business POSTs are never retried: once a verification code has been
        consumed twice, the frontend's fallback screen says "the code is
        incorrect" even though the code was right.
        """
        if not self.endpoint:
            return 0, {"error": "auth_endpoint_not_configured"}
        attempts = 2 if (retry and method == "GET") else 1
        last: Exception | None = None
        for i in range(attempts):
            try:
                return await self._attempt(method, path, payload, auth=auth)
            except aiohttp.ServerDisconnectedError as e:
                # Only this one exception counts: with keepalive lengthened, a
                # pooled connection may be closed by the peer between being
                # "taken out" and being "sent on". We must not catch
                # ClientOSError or ClientConnectionError -- both
                # ServerDisconnectedError and ClientConnectorError (DNS
                # failure, connection refused) are subclasses of those, so
                # covering them would also retry genuinely unreachable cases
                # and waste a full timeout cycle.
                last = e
                if i + 1 < attempts:
                    logger.info(f"Connection closed by the peer; retrying once: {method} {path}")
                    continue
            except Exception as e:
                last = e
                break
        kind = classify_failure(last)
        logger.warning(f"Auth service request failed [{kind}] {method} {path}: {last!r}")
        # ``kind`` goes into the body too: the frontend wording does not change
        # (it still takes the upstream_unreachable screen), but when a user
        # reports a problem, a screenshot now carries the cause and nobody has
        # to dig through log files.
        return 0, {"error": "upstream_unreachable", "kind": kind, "detail": repr(last)[:200]}

    async def nudge_warm(self) -> None:
        """Ask for the connection to be warmed up. Does not block the caller --
        it just drops a task into the task group and returns.

        The connection pool only has a reusable connection **after one request
        has been sent**, and the user clicking "get verification code" is the
        first request in this process, so it is necessarily cold. Establishing
        the connection while the user is still looking at the UI lets that
        click land on a warm connection.
        """
        if self._tg is None or self._warming:
            return
        now = anyio.current_time()
        if now - self._last_warm < _WARM_THROTTLE_SECONDS:
            return
        # There is no await between the "check" and the "set", so under
        # cooperative scheduling this cannot be preempted and needs no lock.
        self._warming = True
        self._last_warm = now
        self._tg.start_soon(self._warm)

    async def _warm(self) -> None:
        """Send one side-effect-free ``GET /me`` to establish TCP+TLS.

        **No token is sent** (``auth=False``): the cloud replies 401, and since
        this does not call ``_on_response``, it will not log out a user who is
        already signed in.

        Exceptions must be swallowed here -- escaping ``start_soon`` would tear
        down the whole task group and kill the Gateway with it. ``_call``
        currently collapses exceptions itself, but the cost of being wrong is
        too high to bet on that staying true.
        """
        try:
            await self._call("GET", "/me", retry=True)
        except Exception as e:
            logger.debug(f"Connection warm-up failed; ignoring: {e!r}")
        finally:
            # Must be reset, otherwise a single failure blocks all future
            # warm-ups permanently.
            self._warming = False

    async def _on_response(self, status: int) -> None:
        """A 401 clears local credentials.

        Once the cloud has revoked the device, this machine should stop showing
        as signed in.
        """
        if status == _UNAUTHORIZED and self._token:
            logger.info("Cloud returned 401; clearing the local signed-in state")
            await self.logout_local()

    # ---- send code / verify ----
    async def send_code(self, *, phone: str = "", email: str = "") -> tuple[int, dict[str, Any]]:
        """Ask the cloud to send a verification code. Either a phone number or an email, not both.

        The request carries only the phone number or the email.
        """
        if phone:
            payload: dict[str, Any] = {"phone": phone}
            path = "/sms/send"
        elif email:
            payload = {"email": email}
            path = "/otp"
        else:
            return 400, {"error": "phone_or_email_required"}
        return await self._call("POST", path, payload)

    async def verify(self, *, code: str, phone: str = "", email: str = "") -> tuple[int, dict[str, Any]]:
        """Verify a code.

        Existing users get a token directly; for new users the ``tempToken``
        stays in this process and the page only receives
        ``registrationRequired: true``, after which the page creates the
        account via ``/auth/complete``.
        """
        if not code:
            return 400, {"error": "code_required"}
        if phone:
            payload: dict[str, Any] = {"phone": phone}
            path = "/verify/phone"
        elif email:
            payload = {"email": email}
            path = "/verify/email"
        else:
            return 400, {"error": "phone_or_email_required"}
        payload.update({"code": code, "deviceKey": self._device_key, "platform": self._platform})
        status, body = await self._call("POST", path, payload)
        if status == 200 and body.get("token"):
            await self._adopt_token(str(body["token"]))
        # The tempToken stays in this process and is **not sent down to the
        # page**: it is a credential that can be exchanged for a real token, so
        # handing it to page scripts upgrades an XSS into a credential leak. By
        # the same reasoning the frontend must not hold it in a module-level
        # variable -- that would violate "component modules keep no mutable
        # globals" and still not solve the root problem of a credential
        # reaching the browser.
        if status == 200 and body.get("tempToken"):
            async with self._lock:
                self._pending_temp_token = str(body["tempToken"])
            body = {k: v for k, v in body.items() if k != "tempToken"}
            # After stripping the credential we must add a credential-free
            # signal, otherwise the page has no way to tell "this is a new user,
            # go to the account-creation screen" and would treat it as a login
            # failure and bounce back to the input page.
            body["registrationRequired"] = True
        return status, body

    async def complete(self, *, display_name: str = "") -> tuple[int, dict[str, Any]]:
        """Second stage of two-stage registration: create the account and exchange for a real token.

        The ``tempToken`` is taken from the value stashed by the preceding
        ``verify`` call; it is not passed in by the caller.
        """
        async with self._lock:
            temp_token = self._pending_temp_token
        if not temp_token:
            return 400, {"error": "temp_token_required"}
        payload: dict[str, Any] = {
            "tempToken": temp_token,
            "deviceKey": self._device_key,
            "platform": self._platform,
        }
        if display_name:
            payload["displayName"] = display_name
        status, body = await self._call("POST", "/complete", payload)
        # Discard after use: on success the token makes it unnecessary; on
        # failure (expired / already taken) it should not be kept around for a
        # replay either.
        async with self._lock:
            self._pending_temp_token = ""
        if status == 200 and body.get("token"):
            await self._adopt_token(str(body["token"]))
        return status, body

    async def bind(self, *, code: str, phone: str = "", email: str = "") -> tuple[int, dict[str, Any]]:
        """While signed in, bind a phone number / email to the current account.
        Reuses the same code-sending path; verification goes through
        ``/identities/*`` with a Bearer token and issues no new session.
        Returns the updated UserOut."""
        if not code:
            return 400, {"error": "code_required"}
        if phone:
            payload: dict[str, Any] = {"phone": phone}
            path = "/identities/phone"
        elif email:
            payload = {"email": email}
            path = "/identities/email"
        else:
            return 400, {"error": "phone_or_email_required"}
        payload["code"] = code
        status, body = await self._call("POST", path, payload, auth=True)
        # Consistent with the other signed-in endpoints: a 401 clears local
        # credentials. Omitting this step means that after the cloud revokes
        # this device, the user keeps getting "login expired" on the binding
        # screen while the UI still shows them as signed in, leaving manual
        # logout as the only way out.
        await self._on_response(status)
        return status, body

    async def _adopt_token(self, token: str) -> None:
        async with self._lock:
            self._token = token
        if self._store is not None:
            await self._store.save_token(token)
        logger.info("Sign-in succeeded; credentials written to disk")

    # ---- signed-in endpoints ----
    async def me(self) -> tuple[int, dict[str, Any]]:
        status, body = await self._call("GET", "/me", auth=True, retry=True)
        await self._on_response(status)
        return status, body

    async def list_devices(self) -> tuple[int, dict[str, Any]]:
        """List signed-in devices. Always sent down as ``{"devices": [...]}``.

        The cloud returns a bare array, which ``_call`` wraps in an ``items``
        envelope; here we unwrap it onto the ``devices`` key of the page
        contract so the page no longer has to guess between three shapes.
        """
        status, body = await self._call("GET", "/sessions", auth=True, retry=True)
        await self._on_response(status)
        if status == 200:
            items = body.get("items")
            if items is None:
                items = body.get("devices") or body.get("sessions") or []
            body = {"devices": items if isinstance(items, list) else []}
        return status, body

    async def revoke_device(self, device_id: str) -> tuple[int, dict[str, Any]]:
        # No retry here. DELETE is idempotent by HTTP semantics, but the 404
        # that a retry gets back makes the UI say "device does not exist" --
        # when the first attempt actually deleted it successfully. Avoiding the
        # misleading message matters more than saving one RTT.
        if not device_id:
            return 400, {"error": "device_id_required"}
        status, body = await self._call("DELETE", f"/sessions/{device_id}", auth=True)
        await self._on_response(status)
        return status, body

    async def unbind(self, provider: str) -> tuple[int, dict[str, Any]]:
        """Unbind one login method (phone / email). The cloud blocks unbinding the last remaining identity."""
        if provider not in ("phone", "email"):
            return 400, {"error": "invalid_provider"}
        status, body = await self._call("DELETE", f"/identities/{provider}", auth=True)
        await self._on_response(status)
        return status, body

    async def logout(self) -> tuple[int, dict[str, Any]]:
        """Tell the cloud to revoke this session, then clear local credentials.

        Local credentials are cleared even when the cloud is unreachable --
        otherwise the user clicks log out and is still shown as signed in,
        which is worse than leaving one extra cloud session behind until the
        service expires it.
        """
        status, body = await self._call("POST", "/logout", auth=True)
        await self.logout_local()
        if status == 0:
            logger.warning("Cloud unreachable; cleared only the local signed-in state")
        return (200 if status == 0 else status), (body if status else {"ok": True})

    async def logout_local(self) -> None:
        async with self._lock:
            self._token = ""
            # Also clear any tempToken left over from abandoning registration
            # midway, so no credential that can be exchanged for a token
            # remains.
            self._pending_temp_token = ""
        if self._store is not None:
            await self._store.clear_token()

    def bearer_token(self) -> str:
        """The current token, or the empty string when not signed in.

        **The only in-process accessor**, used by the free model and the
        desktop cloud tools. No lock is taken: reading a str is atomic, and
        what is wanted here is exactly "the value at this instant" -- the
        consequence of reading a stale value is a single 401, whereas the cost
        of taking the lock is waiting on an auth request every time an AI
        socket is created.

        **Do not attach it to any downstream response**: the token does not go
        into snapshots, into ``/ais``, or into ``status()``. To check whether
        someone is signed in, use ``status()["loggedIn"]``.
        """
        return self._token

    # ---- status ----
    def status(self) -> dict[str, Any]:
        """Lets the SPA decide whether to show the login prompt or identity info. Excludes the token itself."""
        return {
            "endpoint": self.endpoint,
            # Expose the prefix: when it does not match, everything 404s, and
            # this is the first place to look
            "prefix": self.prefix,
            "loggedIn": bool(self._token),
            "deviceKey": self._device_key,
            "platform": self._platform,
            # Report honestly when the keychain is unavailable, so the UI can
            # warn "credentials are not encrypted" instead of pretending to be
            # secure
            "credentialEncrypted": bool(self._store.encrypted) if self._store else False,
        }
