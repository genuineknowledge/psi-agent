"""Connection and transport-layer behavior.

Separate from ``test_auth_manager.py``, which tests how cloud responses become the frontend
contract; this file tests how connections are built, reused and retried.

Replace methods with ``monkeypatch.setattr``: assigning ``m._call = fake`` has an incompatible
signature and ``ty`` rejects it (the type checker here is ``ty``, so ``# type: ignore`` does not work).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

from psi_agent.gateway.desktop._auth_manager import (
    _DNS_CACHE_SECONDS,
    _KEEPALIVE_SECONDS,
    AuthManager,
)


@pytest.mark.anyio
async def test_session_connector_keeps_connection_across_sms_wait(tmp_path: Path) -> None:
    """Pool keepalive must outlast the wait for an SMS, or every step re-handshakes."""
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    try:
        session = m._ensure_session()
        connector = session.connector
        # Narrow to TCPConnector: the fields read below exist only there, and the isinstance
        # assertion lets ty see that without a type-ignore comment.
        assert isinstance(connector, aiohttp.TCPConnector)
        # Waiting for an SMS takes up to about 90s; keepalive must be longer or the connection is recycled.
        assert _KEEPALIVE_SECONDS > 90.0
        assert connector._keepalive_timeout == _KEEPALIVE_SECONDS
        # The cloud address is stable; no need to re-resolve DNS every 10s.
        assert _DNS_CACHE_SECONDS >= 600
        assert connector._use_dns_cache is True
        # ttl lives in a cache object inside the connector (``_cached_hosts._ttl`` in aiohttp 3.14).
        # It is private, so this fails first on an aiohttp upgrade, which is the signal we want:
        # a value that silently stops applying is harder to notice.
        assert connector._cached_hosts._ttl == _DNS_CACHE_SECONDS
        # One session reuses one connector; it must not be rebuilt per call.
        assert m._ensure_session().connector is connector
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_idempotent_get_retries_once_on_stale_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When the peer closes a pooled connection, GET retries once and succeeds without the user seeing a failure."""
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    m._token = "tok"
    calls: list[str] = []

    async def fake_attempt(
        method: str, path: str, payload: dict[str, Any] | None = None, *, auth: bool = False
    ) -> tuple[int, dict[str, Any]]:
        calls.append(path)
        if len(calls) == 1:
            raise aiohttp.ServerDisconnectedError
        return 200, {"ok": True}

    monkeypatch.setattr(m, "_attempt", fake_attempt)
    try:
        status, body = await m.me()
        assert status == 200
        assert body == {"ok": True}
        assert len(calls) == 2  # first attempt hits a dead connection, second gets a new one
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_unreachable_server_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real connectivity failure is not retried: a retry only waits out another timeout.

    Only ``ServerDisconnectedError`` is caught, not ``ClientOSError`` / ``ClientConnectionError``:
    ``ClientConnectorError`` (DNS failure, refused) subclasses them and would be retried too.
    """
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    m._token = "tok"
    calls: list[str] = []

    async def fake_attempt(
        method: str, path: str, payload: dict[str, Any] | None = None, *, auth: bool = False
    ) -> tuple[int, dict[str, Any]]:
        calls.append(path)
        # Build a real ConnectionKey: None passes at runtime but ty rejects it, and type-ignore is not allowed.
        key = ConnectionKey(
            host="example.invalid",
            port=443,
            is_ssl=True,
            ssl=True,
            proxy=None,
            proxy_auth=None,
            proxy_headers_hash=None,
            server_hostname=None,
        )
        raise aiohttp.ClientConnectorError(connection_key=key, os_error=OSError("refused"))

    monkeypatch.setattr(m, "_attempt", fake_attempt)
    try:
        status, body = await m.me()
        assert status == 0
        assert body["error"] == "upstream_unreachable"
        assert len(calls) == 1
    finally:
        await m.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("op", ["send_code", "verify", "complete", "bind"])
async def test_business_post_never_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str) -> None:
    """Business POSTs are never retried.

    If a verification code is consumed twice, the frontend says "incorrect code" although the code was
    right, and the user retypes it in vain. A performance optimization would become a correctness bug.
    """
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    m._token = "tok"
    m._pending_temp_token = "tmp"  # precondition of complete(); else it returns 400 before _call
    calls: list[str] = []

    async def fake_attempt(
        method: str, path: str, payload: dict[str, Any] | None = None, *, auth: bool = False
    ) -> tuple[int, dict[str, Any]]:
        calls.append(path)
        raise aiohttp.ServerDisconnectedError

    monkeypatch.setattr(m, "_attempt", fake_attempt)
    ops: dict[str, Callable[[], Awaitable[tuple[int, dict[str, Any]]]]] = {
        "send_code": lambda: m.send_code(phone="13800000000"),
        "verify": lambda: m.verify(code="123456", phone="13800000000"),
        "complete": lambda: m.complete(display_name="x"),
        "bind": lambda: m.bind(code="123456", phone="13800000000"),
    }
    try:
        status, body = await ops[op]()
        assert status == 0
        assert body["error"] == "upstream_unreachable"
        assert len(calls) == 1  # sent once, never retried
    finally:
        await m.aclose()


class _FakeTaskGroup:
    """Record only how many times ``start_soon`` was called; enough to test warm-up scheduling and throttling."""

    def __init__(self) -> None:
        self.started = 0

    def start_soon(self, func: object, *args: object) -> None:  # signature follows anyio.TaskGroup
        # Only counts and does not call func: calling it creates a never-awaited coroutine
        # (RuntimeWarning).
        self.started += 1


@pytest.mark.anyio
async def test_warm_401_does_not_clear_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Warm-up must bypass _on_response, or every warm-up logs the signed-in user out."""
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    m._token = "real-user-token"

    async def fake_call(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        auth: bool = False,
        retry: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        assert auth is False  # warm-up carries no token
        return 401, {"error": "unauthorized"}

    monkeypatch.setattr(m, "_call", fake_call)
    try:
        await m._warm()
        assert m._token == "real-user-token"  # not cleared
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_warm_swallows_errors_and_resets_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed warm-up must swallow its own error.

    An exception escaping start_soon tears down the whole task group and kills the Gateway.
    _warming must also be reset after a failure, or one failure blocks all later warm-ups.
    """
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))

    async def boom(*args: object, **kwargs: object) -> tuple[int, dict[str, Any]]:
        raise RuntimeError("network down")

    monkeypatch.setattr(m, "_call", boom)
    try:
        await m._warm()  # does not raise
        assert m._warming is False
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_nudge_warm_throttles_consecutive_calls(tmp_path: Path) -> None:
    """The SPA may fire several /auth/status calls on mounting the login panel; throttling warms once."""
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    tg = _FakeTaskGroup()
    m._tg = tg
    try:
        await m.nudge_warm()
        # Reset _warming by hand: the fake task group never runs _warm, so the flag never clears.
        # Otherwise this tests the _warming gate instead of the throttle; both gates need coverage.
        m._warming = False
        await m.nudge_warm()
        m._warming = False
        await m.nudge_warm()
        assert tg.started == 1  # repeated calls inside the throttle window warm only once
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_nudge_warm_without_task_group_is_silent(tmp_path: Path) -> None:
    """Without an injected task group, skip silently: warm-up is an optimization, not required."""
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    try:
        await m.nudge_warm()  # does not raise
        assert m._warming is False
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_create_accepts_task_group(tmp_path: Path) -> None:
    """create(tg=...) stores the task group; without it, behavior is unchanged (still creates, never warms up)."""
    tg = _FakeTaskGroup()
    m = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path), tg=tg)
    try:
        assert m._tg is tg
    finally:
        await m.aclose()

    plain = await AuthManager.create("https://example.invalid", appdata_root=str(tmp_path))
    try:
        assert plain._tg is None
    finally:
        await plain.aclose()
