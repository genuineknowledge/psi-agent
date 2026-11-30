"""AuthManager response reshaping.

Tests only how the gateway reshapes cloud responses, without calling a real cloud: ``_call`` is
replaced via ``monkeypatch`` and the body handed to the page is asserted.

Replace with ``monkeypatch.setattr``, not ``m._call = fake``: the latter has an incompatible
signature and the type checker (``ty``, where ``# type: ignore`` does not work) rejects it.
The fixture also restores it after each case.
"""

from __future__ import annotations

import socket
import ssl
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

from psi_agent.gateway.desktop._auth_manager import AuthManager, classify_failure


async def _manager(tmp_path: Path) -> AuthManager:
    return await AuthManager.create("https://auth.invalid", appdata_root=str(tmp_path))


def _stub_call(
    monkeypatch: pytest.MonkeyPatch,
    manager: AuthManager,
    body: dict[str, Any],
    status: int = 200,
) -> None:
    """Make ``manager._call`` always return *(status, body)* without a real request."""

    async def fake(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        auth: bool = False,
        retry: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        return status, body

    monkeypatch.setattr(manager, "_call", fake)


@pytest.mark.anyio
async def test_verify_new_user_swaps_temp_token_for_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The registration credential is not passed on, but a new-user signal without it must remain.

    Regression: with ``tempToken`` removed and no replacement signal, the page cannot tell it should
    show the create-account screen and bounces the new user back as a failed login.
    """
    m = await _manager(tmp_path)
    try:
        _stub_call(monkeypatch, m, {"tempToken": "tt-secret", "isNewUser": True})
        status, body = await m.verify(code="123456", phone="13900000000")

        assert status == 200
        assert body["registrationRequired"] is True
        assert "tempToken" not in body, "注册凭证不得下发到页面"
        assert m._pending_temp_token == "tt-secret", "凭证应留在本进程"
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_verify_existing_user_has_no_registration_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await _manager(tmp_path)
    try:
        _stub_call(monkeypatch, m, {"token": "tok-1", "user": {"id": "u1"}})
        _, body = await m.verify(code="123456", phone="13900000000")

        assert "registrationRequired" not in body, "老用户不该被送进建号屏"
    finally:
        await m.aclose()


@pytest.mark.anyio
async def test_list_devices_survives_bare_array(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cloud ``GET /sessions`` returns a bare array and must not be dropped as a bad response.

    Regression: ``_call`` treated any non-dict as bad_response and swallowed the device list,
    so "Manage login devices" always showed (0).
    """
    m = await _manager(tmp_path)
    try:
        # Simulates how _call wraps a bare array in an envelope.
        _stub_call(monkeypatch, m, {"items": [{"id": "s1", "platform": "windows", "current": True}]})
        status, body = await m.list_devices()

        assert status == 200
        assert [d["id"] for d in body["devices"]] == ["s1"]
    finally:
        await m.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw",
    [
        {"devices": [{"id": "s1"}]},
        {"sessions": [{"id": "s1"}]},
        {"items": [{"id": "s1"}]},
    ],
)
async def test_list_devices_normalizes_three_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: dict[str, Any]
) -> None:
    m = await _manager(tmp_path)
    try:
        _stub_call(monkeypatch, m, raw)
        _, body = await m.list_devices()
        assert [d["id"] for d in body["devices"]] == ["s1"]
    finally:
        await m.aclose()


def _connection_key() -> ConnectionKey:
    """Build a ``ConnectionKey``, which aiohttp connection errors require.

    ``ssl`` accepts ``SSLContext | bool | Fingerprint``, not ``None``. ``True`` matches the
    ``ssl=True`` in real certificate-failure logs.
    """
    return ConnectionKey(
        host="auth.invalid",
        port=443,
        is_ssl=True,
        ssl=True,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
    )


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        (
            lambda ck: aiohttp.ClientConnectorCertificateError(
                ck, ssl.SSLCertVerificationError("unable to get local issuer certificate")
            ),
            "tls-certificate",
        ),
        (lambda ck: aiohttp.ClientConnectorSSLError(ck, OSError(1, "handshake")), "tls-handshake"),
        (lambda ck: aiohttp.ClientProxyConnectionError(ck, OSError(1, "refused")), "proxy"),
        (lambda ck: aiohttp.ClientConnectorDNSError(ck, socket.gaierror("nodename")), "dns"),
        (lambda ck: aiohttp.ClientConnectorError(ck, OSError(1, "refused")), "connect"),
        (lambda _ck: aiohttp.ServerTimeoutError("slow"), "timeout"),
        (lambda _ck: TimeoutError(), "timeout"),
        (lambda _ck: ValueError("something else"), "unknown"),
    ],
)
def test_classify_failure_separates_causes(build: Any, expected: str) -> None:
    """The four "cannot connect" cases must map to different category words.

    Certificate and proxy errors subclass ``ClientConnectorError``; if the generic class is checked
    first, everything collapses to ``connect`` and logs cannot tell a CA bundle problem from a proxy
    problem. This pins the order. Real aiohttp exceptions are used, not stubs, because the subject
    is the class hierarchy of the installed aiohttp.
    """
    assert classify_failure(build(_connection_key())) == expected


def test_classify_failure_handles_none() -> None:
    assert classify_failure(None) == "unknown"


@pytest.mark.anyio
async def test_session_honours_proxy_env(tmp_path: Path) -> None:
    """The session must honor ``HTTPS_PROXY``, or machines behind a proxy cannot log in.

    Regression: ``aiohttp.ClientSession`` defaults ``trust_env`` to ``False`` and ignores proxy
    environment variables, while the AI layer (httpx) defaults to ``True``. Chat then works but login
    fails with only "cannot reach auth service". Asserts ``trust_env`` rather than starting a real proxy,
    which would be a flaky network test.
    """
    m = await _manager(tmp_path)
    try:
        session = m._ensure_session()
        assert session.trust_env is True, "trust_env 为假时 HTTPS_PROXY 被忽略"
    finally:
        await m.aclose()
