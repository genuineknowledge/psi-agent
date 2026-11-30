"""Caller identity for management endpoints.

Contract: a management endpoint reachable beyond trusted local clients must define the caller's
identity and handle unexpected Host/Origin explicitly. ``--listen 0.0.0.0`` is that reachability hole,
so identity means the local user: loopback peer address plus loopback Host, and an ``Origin``, when
present, that is this Gateway itself (see ``_is_local_caller``).

Tests start a real server on a real socket rather than a fake request, because the property is a
transport-level fact (the peer address). A non-loopback source cannot be produced on one machine,
so that side tests the pure function ``_is_local_caller``, where the criterion lives.
"""

from __future__ import annotations

import socket
from typing import Any
from unittest.mock import Mock

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from psi_agent.gateway.desktop._routes import _is_local_caller, register_desktop_routes
from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._title_manager import TitleManager

#: One representative per kind: login state, UI prefs, local directory, AI pool, sessions,
#: history, chat and tool approvals.
_MANAGEMENT_PATHS = (
    "/auth/status",
    "/ui/prefs/language",
    "/workspace/places",
    "/ais",
    "/sessions",
    "/sessions/s1/history",
    "/titles",
    "/defaults",
    "/openapi.json",
)
_MANAGEMENT_POSTS = ("/sessions", "/sessions/s1/chat", "/sessions/s1/approvals/r1")


def _fake_request(peer: Any, host: str | None) -> web.Request:
    """A minimal request stand-in with only the peer address and Host, fed to ``_is_local_caller``.

    A fake is fine here: the function under test takes exactly these two values.
    """
    req = Mock(spec=web.Request)
    req.transport = Mock()
    req.transport.get_extra_info = lambda name: peer if name == "peername" else None
    req.headers = {} if host is None else {"Host": host}
    return req


@pytest.mark.parametrize(
    ("peer", "host"),
    [
        (("127.0.0.1", 54321), "127.0.0.1:8080"),
        (("127.0.0.1", 54321), "localhost:8080"),
        (("127.0.0.1", 54321), "LocalHost:8080"),
        (("127.0.0.1", 54321), "127.0.0.1"),
        (("::1", 54321, 0, 0), "[::1]:8080"),
        # IPv4-mapped IPv6: a loopback connection on a dual-stack listener looks like this; rejecting it would
        # refuse the local machine.
        (("::ffff:127.0.0.1", 54321), "localhost:8080"),
    ],
)
def test_local_caller_is_accepted(peer: Any, host: str) -> None:
    assert _is_local_caller(_fake_request(peer, host)) is True


@pytest.mark.parametrize(
    ("peer", "host", "why"),
    [
        (("192.168.1.50", 54321), "127.0.0.1:8080", "非回环对端: --listen 0.0.0.0 下的远程调用方"),
        (("10.0.0.7", 54321), "10.0.0.7:8080", "同上, Host 也诚实填了远程地址"),
        # Loopback peer plus an unknown Host is DNS rebinding: a page elsewhere resolves its domain to
        # 127.0.0.1; the browser is local, the instruction is not.
        (("127.0.0.1", 54321), "untrusted.example.invalid", "DNS rebinding"),
        (("127.0.0.1", 54321), "untrusted.example.invalid:8080", "DNS rebinding 带端口"),
        # Look-alikes such as 127.0.0.1.evil.tld or 127.0.0.1x must not pass via startswith.
        (("127.0.0.1", 54321), "127.0.0.1.evil.tld", "回环地址只是域名前缀"),
        (("127.0.0.1", 54321), "", "HTTP/1.1 要求 Host, 空的是手搓请求"),
        (None, "127.0.0.1:8080", "拿不到对端地址 → 没有判据, 只能拒"),
    ],
)
def test_non_local_caller_is_refused(peer: Any, host: str, why: str) -> None:
    assert _is_local_caller(_fake_request(peer, host)) is False, why


def test_missing_host_header_is_refused() -> None:
    """A missing Host (not an empty string) is also rejected: with no value to check it cannot count as local."""
    assert _is_local_caller(_fake_request(("127.0.0.1", 54321), None)) is False


async def _serve(app: web.Application) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    await web.SockSite(runner, sock).start()
    return f"http://127.0.0.1:{port}", runner


async def _desktop_app(tg: Any) -> web.Application:
    aim = AIManager(_prefix="mgmt-gate-test", _tg=tg)
    sm = SessionManager(_aim=aim, _prefix="mgmt-gate-test", _tg=tg)
    return await register_desktop_routes(await create_core_app(aim, sm, TitleManager()))


@pytest.mark.anyio
async def test_unexpected_host_is_refused_on_every_management_endpoint() -> None:
    """With ``Host: untrusted.example.invalid``, every management endpoint must return 403.

    Iterate over all of them: a missing entry means that endpoint has no identity definition, and
    omissions are only found by enumeration.
    """
    async with anyio.create_task_group() as tg:
        base_url, runner = await _serve(await _desktop_app(tg))
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                headers = {"Host": "untrusted.example.invalid"}
                for method, path in [
                    *(("GET", p) for p in _MANAGEMENT_PATHS),
                    *(("POST", p) for p in _MANAGEMENT_POSTS),
                ]:
                    async with session.request(method, f"{base_url}{path}", headers=headers) as resp:
                        assert resp.status == 403, f"{method} {path} → {resp.status}"
                        body = await resp.text()
                        assert "local clients only" in body, f"{path} should say why it was refused"
                for path in ("/health", "/spa-v2/index.html"):
                    async with session.get(f"{base_url}{path}", headers=headers) as resp:
                        assert resp.status != 403, f"{path} is public"
        finally:
            await runner.cleanup()
            tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_local_requests_still_work() -> None:
    """The gate must not lock out the local user, the desktop's only normal use.

    Asserts "not 403" rather than a specific status: ``/auth/status`` returns something else without an
    AuthManager, and pinning it would test something else.
    """
    async with anyio.create_task_group() as tg:
        base_url, runner = await _serve(await _desktop_app(tg))
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                for path in ("/ui/prefs/language", "/workspace/places", "/ais"):
                    async with session.get(f"{base_url}{path}") as resp:
                        # 2xx, not just "not 403": a 404 would mean the list names a route that does not exist.
                        assert 200 <= resp.status < 300, f"{path} → {resp.status}"
        finally:
            await runner.cleanup()
            tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_content_routes_are_not_gated() -> None:
    """Static assets and health checks are not management endpoints: the gate only blocks "changing local state".

    Guards the other direction: if the list spreads to content routes, deployments behind a reverse proxy break
    silently.
    """
    async with anyio.create_task_group() as tg:
        base_url, runner = await _serve(await _desktop_app(tg))
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                headers = {"Host": "untrusted.example.invalid"}
                async with session.get(f"{base_url}/health", headers=headers) as resp:
                    assert resp.status != 403, "/health 不该被闸门拦"
        finally:
            await runner.cleanup()
            tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_cross_site_origin_is_refused_even_from_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page on another site can make the local browser POST to the loopback port.

    The peer and Host are then both loopback, and a ``text/plain`` body needs no CORS preflight, so
    the request reaches the handler unless ``Origin`` is checked. The gate must refuse it on every
    management route, and still serve the same request from the Gateway's own origin or with no
    ``Origin`` (clients that are not browsers).
    """
    # The accepted language POST sets HAITUN_LANG for this process; keep it inside the test.
    monkeypatch.setenv("HAITUN_LANG", "zh-CN")
    async with anyio.create_task_group() as tg:
        base_url, runner = await _serve(await _desktop_app(tg))
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                hostile = {"Origin": "https://untrusted.example.invalid", "Content-Type": "text/plain"}
                for method, path in [
                    *(("GET", p) for p in _MANAGEMENT_PATHS),
                    *(("POST", p) for p in (*_MANAGEMENT_POSTS, "/ui/prefs/language")),
                ]:
                    async with session.request(method, f"{base_url}{path}", headers=hostile, data="{}") as resp:
                        assert resp.status == 403, f"{method} {path} → {resp.status}"
                for origin in ("null", base_url.replace("127.0.0.1", "localhost")):
                    async with session.post(
                        f"{base_url}/ui/prefs/language", headers={"Origin": origin}, data="{}"
                    ) as resp:
                        assert resp.status == 403, f"Origin {origin!r} → {resp.status}"
                for headers in ({"Origin": base_url}, {}):
                    async with session.post(
                        f"{base_url}/ui/prefs/language", headers=headers, json={"language": "en-US"}
                    ) as resp:
                        assert resp.status != 403, f"{headers} was refused"
                        assert resp.status < 500
        finally:
            await runner.cleanup()
            tg.cancel_scope.cancel()
