"""Where a user's image goes: cloud route by default, the user's own MiniMax host under BYOK.

Every endpoint here is a local recording server on 127.0.0.1. The "cloud" account
service and the "MiniMax" host are two separate recorders, so a request that lands on the
wrong one is visible. Keys, tokens and the image are synthetic; nothing reaches a real
cloud or supplier endpoint.

An autouse guard makes the suite fail closed: any connection to an address that is not a
recorder started by this file raises and is recorded in ``GUARD.blocked``, so a stray request
(a wrong default host, an extra upload, a followed redirect to somewhere new) fails the test
even if the tool swallows the error.

The exact-address check sits at boundaries that every platform goes through: aiohttp's
``TCPConnector._wrap_create_connection`` (it sees the resolved address, including a numeric
IP literal that never touches a resolver) and the event loop's ``sock_connect`` /
``create_connection`` / ``getaddrinfo``. ``sock_connect`` is patched on both the selector and
the Proactor loop classes: on Windows the Proactor loop connects through ``ConnectEx`` and never
calls ``socket.socket.connect``. ``socket.connect`` / ``connect_ex`` are checked against the same
exact recorder addresses, so a direct connect to an unregistered loopback port is refused too. The one
exemption is a connect made while ``socket.socketpair`` is running: on Windows that function is the
pure-Python ``_fallback_socketpair`` (the event loop calls it to build its self-pipe), which connects a
client socket to its own loopback listener on an ephemeral port that cannot be known in advance.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import ipaddress
import json
import socket
import struct
import zlib
from asyncio import base_events, proactor_events, selector_events
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import pypdfium2 as pdfium
import pytest
from aiohttp import web

from psi_agent.gateway.desktop._cloud_tools import bind_cloud_tools
from psi_agent.session.tool_registry import ToolFunction
from tests.agents.desktop.test_cloud_forwarding import load_tool

AGENT = Path(__file__).resolve().parents[3] / "agents" / "desktop"
LOGIN_TOKEN = "synthetic-login-token"
USER_KEY = "synthetic-byok-key"

#: Env that could redirect or re-key a request. Cleared per test so the host machine's
#: own configuration cannot change which recorder receives the request.
_ROUTING_ENV = (
    "VISION_MODE",
    "VISION_API_KEY",
    "VISION_BASE_URL",
    "VISION_API_HOST",
    "VISION_MODEL",
    "VISION_API_MODEL",
    "IMAGE_GEN_API_KEY",
    "IMAGE_GEN_BASE_URL",
    "IMAGE_GEN_API_HOST",
    "MINIMAX_API_KEY",
    "MINIMAX_API_HOST",
    "MINIMAX_BASE_URL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class OutboundBlockedError(OSError):
    """Raised by the guard for any connection that is not one of this file's recorders."""


@dataclass
class OutboundGuard:
    allowed: set[tuple[str, int]] = field(default_factory=set)
    blocked: list[str] = field(default_factory=list)

    def assert_clean(self) -> None:
        assert not self.blocked, f"unexpected outbound connection attempts: {self.blocked}"


GUARD = OutboundGuard()
_LOOPBACK_HOST = "127.0.0.1"
#: The pure-Python socketpair that Windows uses. Private, so it is fetched by name (and the typing stubs lack it).
_FALLBACK_SOCKETPAIR_NAME = "_fallback_socketpair"
#: Non-zero only while ``socket.socketpair`` / ``socket._fallback_socketpair`` is running in this context.
_IN_SOCKETPAIR: contextvars.ContextVar[int] = contextvars.ContextVar("in_socketpair", default=0)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _is_loopback(host: Any) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[OutboundGuard]:
    """Fail closed: only recorders started by this file may be connected to or resolved."""
    GUARD.allowed.clear()
    GUARD.blocked.clear()

    def refuse(entry: str, message: str) -> None:
        GUARD.blocked.append(entry)
        raise OutboundBlockedError(message)

    def check_exact(host: Any, port: Any, layer: str) -> None:
        if (host, port) not in GUARD.allowed:
            refuse(f"connect {host}:{port}", f"outbound connection to {host}:{port} ({layer}) is not a recorder")

    def check_resolve(host: Any) -> None:
        if host not in (_LOOPBACK_HOST, b"127.0.0.1"):
            refuse(f"resolve {host!r}", f"name resolution for {host!r} is not allowed")

    # --- socket level: the same exact check for an ordinary connect. Unix-domain sockets (str / bytes
    # addresses) cannot leave the machine. The only exemption is a connect made inside socketpair setup.
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    real_socketpair = socket.socketpair
    real_fallback_socketpair = getattr(socket, _FALLBACK_SOCKETPAIR_NAME)

    def check_socket_address(address: Any) -> None:
        if not (isinstance(address, tuple) and len(address) >= 2):
            return
        if _IN_SOCKETPAIR.get() and _is_loopback(address[0]):
            return
        check_exact(address[0], address[1], "socket.connect")

    def socketpair_scope(real: Any) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            token = _IN_SOCKETPAIR.set(_IN_SOCKETPAIR.get() + 1)
            try:
                return real(*args, **kwargs)
            finally:
                _IN_SOCKETPAIR.reset(token)

        return wrapper

    def connect(self: socket.socket, address: Any) -> None:
        check_socket_address(address)
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        check_socket_address(address)
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        check_resolve(host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "socketpair", socketpair_scope(real_socketpair))
    monkeypatch.setattr(socket, _FALLBACK_SOCKETPAIR_NAME, socketpair_scope(real_fallback_socketpair))

    # --- event loop level: exact addresses. Windows' Proactor loop connects through ConnectEx, never
    # through socket.socket.connect, so sock_connect must be guarded on that class too.
    real_loop_getaddrinfo = base_events.BaseEventLoop.getaddrinfo
    real_create_connection = base_events.BaseEventLoop.create_connection

    async def loop_getaddrinfo(self: Any, host: Any, port: Any, **kwargs: Any) -> Any:
        check_resolve(host)
        return await real_loop_getaddrinfo(self, host, port, **kwargs)

    async def create_connection(
        self: Any, protocol_factory: Any, host: Any = None, port: Any = None, **kwargs: Any
    ) -> Any:
        if kwargs.get("sock") is None and host is not None:  # with sock= the socket was connected (and checked) earlier
            check_exact(host, port, "loop.create_connection")
        return await real_create_connection(self, protocol_factory, host, port, **kwargs)

    def guarded_sock_connect(real: Any) -> Any:
        async def sock_connect(self: Any, sock: Any, address: Any) -> Any:
            if isinstance(address, tuple) and len(address) >= 2:
                check_exact(address[0], address[1], "loop.sock_connect")
            return await real(self, sock, address)

        return sock_connect

    monkeypatch.setattr(base_events.BaseEventLoop, "getaddrinfo", loop_getaddrinfo)
    monkeypatch.setattr(base_events.BaseEventLoop, "create_connection", create_connection)
    for loop_class in (selector_events.BaseSelectorEventLoop, proactor_events.BaseProactorEventLoop):
        monkeypatch.setattr(loop_class, "sock_connect", guarded_sock_connect(loop_class.sock_connect))

    # --- aiohttp level: it sees the resolved addresses, including a numeric IP literal that skips the resolver.
    real_wrap = aiohttp.connector.TCPConnector._wrap_create_connection

    async def wrap_create_connection(self: Any, *args: Any, addr_infos: Any, **kwargs: Any) -> Any:
        for info in addr_infos:
            check_exact(info[4][0], info[4][1], "aiohttp connector")
        return await real_wrap(self, *args, addr_infos=addr_infos, **kwargs)

    monkeypatch.setattr(aiohttp.connector.TCPConnector, "_wrap_create_connection", wrap_create_connection)

    yield GUARD
    GUARD.assert_clean()  # safety net for a test that forgot to assert


@pytest.fixture(autouse=True)
def _clean_routing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ROUTING_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _png_1x1() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixel = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixel) + chunk(b"IEND", b"")


PNG = _png_1x1()


@dataclass
class Recorded:
    path: str
    authorization: str
    raw: bytes

    def text(self) -> str:
        return self.raw.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.raw)


@dataclass
class Recorder:
    url: str
    reply: dict[str, Any]
    redirect_to: str = ""
    requests: list[Recorded] = field(default_factory=list)


@asynccontextmanager
async def recorder(reply: dict[str, Any], *, redirect_to: str = "") -> AsyncIterator[Recorder]:
    """A local recording endpoint. With ``redirect_to`` it answers 307 to that other recorder."""
    rec = Recorder(url="", reply=reply, redirect_to=redirect_to)

    async def handle(request: web.Request) -> web.Response:
        rec.requests.append(Recorded(request.path, request.headers.get("Authorization", ""), await request.read()))
        if rec.redirect_to:
            raise web.HTTPTemporaryRedirect(location=rec.redirect_to + request.path)
        return web.json_response(rec.reply)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        GUARD.allowed.add((_LOOPBACK_HOST, port))
        rec.url = f"http://{_LOOPBACK_HOST}:{port}"
        yield rec
    finally:
        await runner.cleanup()


VISION_REPLY = {"choices": [{"message": {"content": "one red pixel"}}]}
IMAGE_REPLY = {"base_resp": {"status_code": 0}, "data": {"image_base64": [base64.b64encode(PNG).decode()]}}


def _carries_png(rec: Recorded) -> bool:
    """True when the request body holds the synthetic image as a base64 data URL."""
    return base64.b64encode(PNG).decode() in rec.text()


@pytest.fixture
def png_file(tmp_path: Path) -> Path:
    path = tmp_path / "pixel.png"
    path.write_bytes(PNG)
    return path


@pytest.fixture
def write_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Write ``.env.multimodal``. The loader assigns ``os.environ`` directly, so register the names
    with monkeypatch first (empty counts as unset to the loader) and they are restored afterwards."""

    def write(**values: str) -> None:
        for name in values:
            monkeypatch.setenv(name, "")
        (tmp_path / ".env.multimodal").write_text(
            "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8"
        )

    return write


@pytest.fixture
def scan_pdf(tmp_path: Path) -> Path:
    """A one-page PDF with no text layer, so ``read_pdf`` renders and OCRs the page."""
    document = pdfium.PdfDocument.new()
    document.new_page(50, 50)
    path = tmp_path / "scan.pdf"
    document.save(str(path))
    document.close()
    return path


@asynccontextmanager
async def bound_cloud(cloud: Recorder) -> AsyncIterator[None]:
    client = bind_cloud_tools(agent=str(AGENT), endpoint=cloud.url, token_of=lambda: LOGIN_TOKEN)
    try:
        yield
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_default_mode_sends_image_to_cloud_route_without_user_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    module = load_tool("_vision", monkeypatch)
    # A user key and a MiniMax host are configured, and VISION_MODE is unset (the default).
    async with recorder(VISION_REPLY) as cloud, recorder(VISION_REPLY) as minimax, bound_cloud(cloud):
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", minimax.url)
        result = await module.describe_image_impl(
            image_path=str(png_file), question="What is shown?", workspace_raw=str(tmp_path)
        )

    assert result.ok, result.message
    assert len(cloud.requests) == 1
    assert minimax.requests == []
    sent = cloud.requests[0]
    assert sent.path == "/llm/v1/chat/completions"
    assert _carries_png(sent)
    assert sent.authorization == f"Bearer {LOGIN_TOKEN}"
    assert USER_KEY not in sent.authorization
    assert USER_KEY not in sent.text()


@pytest.mark.anyio
async def test_byok_mode_sends_image_to_the_configured_minimax_host_not_the_cloud_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as cloud, recorder(VISION_REPLY) as minimax, bound_cloud(cloud):
        monkeypatch.setenv("VISION_MODE", "byok")
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", minimax.url)
        result = await module.describe_image_impl(
            image_path=str(png_file), question="What is shown?", workspace_raw=str(tmp_path)
        )

    assert result.ok, result.message
    assert cloud.requests == []
    assert len(minimax.requests) == 1
    sent = minimax.requests[0]
    assert sent.path == "/v1/chat/completions"
    assert _carries_png(sent)
    assert sent.authorization == f"Bearer {USER_KEY}"
    assert LOGIN_TOKEN not in sent.authorization
    assert LOGIN_TOKEN not in sent.text()


@pytest.mark.anyio
async def test_byok_mode_without_a_key_sends_nothing_anywhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as cloud, recorder(VISION_REPLY) as minimax, bound_cloud(cloud):
        monkeypatch.setenv("VISION_MODE", "byok")
        monkeypatch.setenv("MINIMAX_API_HOST", minimax.url)
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert not result.ok
    assert cloud.requests == []
    assert minimax.requests == []


@pytest.mark.anyio
async def test_pdf_ocr_page_images_follow_the_user_minimax_config_not_the_cloud_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scan_pdf: Path
) -> None:
    """``read_pdf`` OCR ignores VISION_MODE: page images go to MINIMAX_API_HOST, never to the cloud route."""
    module = load_tool("_pdf_ocr", monkeypatch)
    pdf = scan_pdf

    async with recorder(VISION_REPLY) as cloud, recorder(VISION_REPLY) as minimax, bound_cloud(cloud):
        # VISION_MODE is unset, so describe_image would take the cloud route here.
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", minimax.url)
        result = await module.read_pdf_impl(
            pdf_path=str(pdf), pages="", max_pages=1, force_ocr=False, workspace_raw=str(tmp_path)
        )

    assert result.ok, result.message
    assert cloud.requests == []
    assert len(minimax.requests) == 1
    sent = minimax.requests[0]
    assert sent.path == "/v1/chat/completions"
    assert sent.authorization == f"Bearer {USER_KEY}"
    body = sent.json()
    url = body["messages"][0]["content"][0]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]).startswith(b"\x89PNG")


@pytest.mark.anyio
async def test_pdf_ocr_without_a_key_does_not_fall_back_to_the_cloud_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scan_pdf: Path
) -> None:
    module = load_tool("_pdf_ocr", monkeypatch)
    pdf = scan_pdf

    async with recorder(VISION_REPLY) as cloud, recorder(VISION_REPLY) as minimax, bound_cloud(cloud):
        monkeypatch.setenv("MINIMAX_API_HOST", minimax.url)
        result = await module.read_pdf_impl(
            pdf_path=str(pdf), pages="", max_pages=1, force_ocr=False, workspace_raw=str(tmp_path)
        )

    assert not result.ok
    assert cloud.requests == []
    assert minimax.requests == []


@pytest.mark.anyio
async def test_reference_image_for_generation_goes_to_the_user_minimax_host_not_the_cloud_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    """``generate_image`` is BYOK-only: a reference image is uploaded to MINIMAX_API_HOST, not the cloud route."""
    module = load_tool("_image_gen", monkeypatch)
    reference = png_file
    async with recorder(VISION_REPLY) as cloud, recorder(IMAGE_REPLY) as minimax, bound_cloud(cloud):
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", minimax.url)
        result = await module.generate_image_impl(
            description="a red pixel",
            reference_images_raw=json.dumps([str(reference)]),
            output_path=str(tmp_path / "out.png"),
            workspace_raw=str(tmp_path),
        )

    assert result.ok, result.message
    assert cloud.requests == []
    assert len(minimax.requests) == 1
    sent = minimax.requests[0]
    assert sent.path == "/v1/image_generation"
    assert sent.authorization == f"Bearer {USER_KEY}"
    assert _carries_png(sent)


@pytest.mark.anyio
async def test_alternate_vision_settings_choose_the_byok_destination_and_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    """VISION_BASE_URL / VISION_API_KEY are accepted in place of MINIMAX_API_HOST / MINIMAX_API_KEY."""
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as cloud, recorder(VISION_REPLY) as alternate, bound_cloud(cloud):
        monkeypatch.setenv("VISION_MODE", "byok")
        monkeypatch.setenv("VISION_API_KEY", USER_KEY)
        monkeypatch.setenv("VISION_BASE_URL", alternate.url)
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert result.ok, result.message
    assert cloud.requests == []
    assert len(alternate.requests) == 1
    assert alternate.requests[0].authorization == f"Bearer {USER_KEY}"


@pytest.mark.anyio
async def test_minimax_settings_win_over_the_per_feature_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    """When both are set, MINIMAX_API_HOST / MINIMAX_API_KEY are used, not VISION_BASE_URL / VISION_API_KEY."""
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as preferred, recorder(VISION_REPLY) as ignored:
        monkeypatch.setenv("VISION_MODE", "byok")
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", preferred.url)
        monkeypatch.setenv("VISION_API_KEY", "per-feature-key")
        monkeypatch.setenv("VISION_BASE_URL", ignored.url)
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert result.ok, result.message
    assert ignored.requests == []
    assert len(preferred.requests) == 1
    assert preferred.requests[0].authorization == f"Bearer {USER_KEY}"


@pytest.mark.anyio
async def test_process_environment_wins_over_the_workspace_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path, write_env_file: Any
) -> None:
    """A non-placeholder process setting is kept; ``.env.multimodal`` only fills what is unset."""
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as from_env, recorder(VISION_REPLY) as from_file:
        write_env_file(VISION_MODE="byok", MINIMAX_API_KEY="file-key", MINIMAX_API_HOST=from_file.url)
        monkeypatch.setenv("VISION_MODE", "byok")
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", from_env.url)
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert result.ok, result.message
    assert from_file.requests == []
    assert len(from_env.requests) == 1
    assert from_env.requests[0].authorization == f"Bearer {USER_KEY}"


@pytest.mark.anyio
async def test_workspace_env_file_fills_in_settings_that_the_process_did_not_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path, write_env_file: Any
) -> None:
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as from_file:
        write_env_file(VISION_MODE="byok", MINIMAX_API_KEY=USER_KEY, MINIMAX_API_HOST=from_file.url)
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert result.ok, result.message
    assert len(from_file.requests) == 1
    assert from_file.requests[0].authorization == f"Bearer {USER_KEY}"


def test_env_file_drops_per_feature_settings_it_does_not_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write_env_file: Any
) -> None:
    """When ``.env.multimodal`` exists, VISION_BASE_URL / VISION_API_KEY set in the process but not listed
    in the file are removed, so the configuration falls back to the file and the default host."""
    module = load_tool("_vision", monkeypatch)
    monkeypatch.setenv("VISION_BASE_URL", "http://process-alternate.invalid")
    monkeypatch.setenv("VISION_API_KEY", "process-alternate-key")
    write_env_file(MINIMAX_API_KEY=USER_KEY)
    module._env.apply_workspace_env_file(str(tmp_path))
    config = module._env.read_vision_api_config()
    assert config.api_host == "https://api.minimaxi.com"  # default; the process alternate was dropped
    assert config.api_key == USER_KEY


def test_removing_a_key_from_the_env_file_does_not_stop_a_running_client_until_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write_env_file: Any
) -> None:
    """The file is copied into ``os.environ`` once per workspace and never re-read, so clearing the key in
    the file only takes effect after a restart (a fresh process starts with an empty ``os.environ``)."""
    module = load_tool("_vision", monkeypatch)
    write_env_file(MINIMAX_API_KEY=USER_KEY)
    module._env.apply_workspace_env_file(str(tmp_path))
    assert module._env.read_vision_api_config().api_key == USER_KEY

    (tmp_path / ".env.multimodal").write_text("# key removed\n", encoding="utf-8")
    module._env.apply_workspace_env_file(str(tmp_path))
    assert module._env.read_vision_api_config().api_key == USER_KEY  # still used by the running client

    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)  # what a restart does to the process environment
    module._env._WORKSPACE_ENV_LOADED.discard(str(tmp_path.resolve()))
    module._env.apply_workspace_env_file(str(tmp_path))
    assert module._env.read_vision_api_config().api_key == ""


def test_per_feature_settings_are_kept_when_there_is_no_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("_vision", monkeypatch)
    monkeypatch.setenv("VISION_BASE_URL", "http://process-alternate.invalid")
    monkeypatch.setenv("VISION_API_KEY", "process-alternate-key")
    module._env.apply_workspace_env_file(str(tmp_path))
    config = module._env.read_vision_api_config()
    assert config.api_host == "http://process-alternate.invalid"
    assert config.api_key == "process-alternate-key"


@pytest.mark.anyio
async def test_cloud_vision_does_not_follow_a_redirect_from_the_cloud_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    module = load_tool("_vision", monkeypatch)
    async with (
        recorder(VISION_REPLY) as elsewhere,
        recorder(VISION_REPLY, redirect_to=elsewhere.url) as cloud,
        bound_cloud(cloud),
    ):
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert not result.ok
    assert len(cloud.requests) == 1
    assert elsewhere.requests == []


@pytest.mark.anyio
async def test_byok_vision_does_not_follow_a_redirect_from_the_configured_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    module = load_tool("_vision", monkeypatch)
    async with recorder(VISION_REPLY) as elsewhere, recorder(VISION_REPLY, redirect_to=elsewhere.url) as configured:
        monkeypatch.setenv("VISION_MODE", "byok")
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", configured.url)
        result = await module.describe_image_impl(image_path=str(png_file), question="x", workspace_raw=str(tmp_path))

    assert not result.ok
    assert len(configured.requests) == 1
    assert elsewhere.requests == []


@pytest.mark.anyio
async def test_pdf_ocr_follows_a_redirect_from_the_configured_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scan_pdf: Path
) -> None:
    """Documents current behaviour: the page image is re-sent to wherever the configured host redirects."""
    module = load_tool("_pdf_ocr", monkeypatch)
    async with recorder(VISION_REPLY) as elsewhere, recorder(VISION_REPLY, redirect_to=elsewhere.url) as configured:
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", configured.url)
        result = await module.read_pdf_impl(
            pdf_path=str(scan_pdf), pages="", max_pages=1, force_ocr=False, workspace_raw=str(tmp_path)
        )

    assert result.ok, result.message
    assert len(configured.requests) == 1
    assert len(elsewhere.requests) == 1
    assert b"image_url" in elsewhere.requests[0].raw


@pytest.mark.anyio
async def test_generate_image_follows_a_redirect_from_the_configured_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png_file: Path
) -> None:
    module = load_tool("_image_gen", monkeypatch)
    async with recorder(IMAGE_REPLY) as elsewhere, recorder(IMAGE_REPLY, redirect_to=elsewhere.url) as configured:
        monkeypatch.setenv("MINIMAX_API_KEY", USER_KEY)
        monkeypatch.setenv("MINIMAX_API_HOST", configured.url)
        result = await module.generate_image_impl(
            description="a red pixel",
            reference_images_raw=json.dumps([str(png_file)]),
            output_path=str(tmp_path / "out.png"),
            workspace_raw=str(tmp_path),
        )

    assert result.ok, result.message
    assert len(configured.requests) == 1
    assert len(elsewhere.requests) == 1
    assert _carries_png(elsewhere.requests[0])


@pytest.mark.anyio
async def test_guard_blocks_a_connection_to_a_host_that_is_not_a_recorder(guard: OutboundGuard) -> None:
    """The guard itself: a request to any other address raises and is recorded as a violation."""
    async with recorder(VISION_REPLY) as known:
        port = int(known.url.rsplit(":", 1)[1])
        stray_port = port + 1 if port < 65535 else port - 1
        async with aiohttp.ClientSession() as session:
            with pytest.raises((aiohttp.ClientError, OutboundBlockedError)):
                await session.post(f"http://127.0.0.1:{stray_port}/stray", data=b"x")
            with pytest.raises((aiohttp.ClientError, OutboundBlockedError)):
                await session.post("http://external.invalid/stray", data=b"x")
    assert any(f"connect 127.0.0.1:{stray_port}" in entry for entry in guard.blocked)
    assert any("external.invalid" in entry for entry in guard.blocked)
    guard.blocked.clear()  # expected violations; the autouse teardown must not fail this test


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_guard_refuses_a_direct_socket_connect_to_an_unregistered_loopback_port(
    guard: OutboundGuard, method: str
) -> None:
    """A real listener exists on that port, so only the guard (not the OS) can be why the connect fails."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind((_LOOPBACK_HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert (_LOOPBACK_HOST, port) not in guard.allowed
        with pytest.raises(OutboundBlockedError):
            getattr(client, method)((_LOOPBACK_HOST, port))
        assert guard.blocked == [f"connect {_LOOPBACK_HOST}:{port}"]
        guard.blocked.clear()
        guard.allowed.add((_LOOPBACK_HOST, port))  # once registered, the same connect goes through
        assert getattr(client, method)((_LOOPBACK_HOST, port)) in (None, 0)
    finally:
        client.close()
        listener.close()
    assert guard.blocked == []


def test_guard_allows_the_loopback_connect_inside_socketpair_and_nothing_outside_it(guard: OutboundGuard) -> None:
    """The pure-Python fallback (what Windows uses) connects to its own ephemeral loopback listener."""
    first, second = getattr(socket, _FALLBACK_SOCKETPAIR_NAME)()
    try:
        first.sendall(b"ping")
        assert second.recv(4) == b"ping"
    finally:
        first.close()
        second.close()
    assert guard.blocked == []

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind((_LOOPBACK_HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(OutboundBlockedError):  # the exemption did not leak out of the socketpair call
            client.connect((_LOOPBACK_HOST, port))
    finally:
        client.close()
        listener.close()
    assert guard.blocked == [f"connect {_LOOPBACK_HOST}:{port}"]
    guard.blocked.clear()


def test_guard_exemption_ends_when_socketpair_raises(guard: OutboundGuard) -> None:
    """The flag is reset in ``finally``: a failing socketpair must not leave loopback open."""
    assert _IN_SOCKETPAIR.get() == 0
    with pytest.raises(ValueError, match="Only AF_INET and AF_INET6"):
        getattr(socket, _FALLBACK_SOCKETPAIR_NAME)(family=12345)  # an unsupported family makes the fallback raise
    assert _IN_SOCKETPAIR.get() == 0


@pytest.mark.anyio
async def test_guard_blocks_a_request_to_a_numeric_address(guard: OutboundGuard) -> None:
    """An IP literal skips the resolver, so only the connect boundary can see it (203.0.113.1 is TEST-NET-3)."""
    async with aiohttp.ClientSession() as session:
        with pytest.raises((aiohttp.ClientError, OutboundBlockedError)):
            await session.post("http://203.0.113.1/stray", data=b"x")
    assert guard.blocked == ["connect 203.0.113.1:80"]
    guard.blocked.clear()


@pytest.mark.anyio
async def test_guard_blocks_a_numeric_address_at_the_event_loop_even_if_socket_connect_is_bypassed(
    monkeypatch: pytest.MonkeyPatch, guard: OutboundGuard
) -> None:
    """The Proactor loop never calls socket.connect, so the loop methods must refuse on their own."""
    reached: list[Any] = []

    def sentinel(self: socket.socket, address: Any) -> Any:
        reached.append(address)
        raise AssertionError("the socket-level connect was reached")

    monkeypatch.setattr(socket.socket, "connect", sentinel)
    monkeypatch.setattr(socket.socket, "connect_ex", sentinel)
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        with pytest.raises(OutboundBlockedError):
            await loop.sock_connect(sock, ("203.0.113.1", 80))
        with pytest.raises(OutboundBlockedError):
            await loop.create_connection(asyncio.Protocol, "203.0.113.1", 80)
    finally:
        sock.close()
    assert reached == []
    assert guard.blocked == ["connect 203.0.113.1:80", "connect 203.0.113.1:80"]
    guard.blocked.clear()


@pytest.mark.anyio
async def test_guard_also_covers_the_proactor_loop_class_on_every_platform(guard: OutboundGuard) -> None:
    """The class exists everywhere; calling its patched method directly proves the guard is installed on it."""
    fake_loop: Any = object()
    fake_sock: Any = object()
    with pytest.raises(OutboundBlockedError):
        await proactor_events.BaseProactorEventLoop.sock_connect(fake_loop, fake_sock, ("203.0.113.1", 80))
    assert guard.blocked == ["connect 203.0.113.1:80"]
    guard.blocked.clear()


def _schema_description(name: str, monkeypatch: pytest.MonkeyPatch) -> str:
    module = load_tool(name, monkeypatch)
    return ToolFunction.from_callable(getattr(module, name)).description


def test_describe_image_schema_names_both_destinations(monkeypatch: pytest.MonkeyPatch) -> None:
    description = _schema_description("describe_image", monkeypatch)
    assert "VISION_MODE" in description
    assert "cloud" in description  # default destination
    assert "byok" in description  # opt-in destination
    assert "MINIMAX_API_HOST" in description  # where a byok image is sent
    assert "VISION_BASE_URL" in description  # alternate host setting
    assert "initial destination" in description
    assert "precedence" in description  # process environment over .env.multimodal
    assert "neither route follows redirects" in description.lower()
    assert "process environment" in description


def test_read_pdf_schema_says_ocr_does_not_follow_vision_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    description = _schema_description("read_pdf", monkeypatch)
    assert "MINIMAX_API_HOST" in description
    assert "VISION_MODE" in description
    assert "cloud" in description
    assert "VISION_BASE_URL" in description
    assert "initial destination" in description
    assert "precedence" in description
    assert "follows redirects" in description
    # credentials may come from the process environment too; the file is not the only source
    assert "needs credentials in the workspace" not in description
    assert "process environment" in description


def test_generate_image_schema_says_reference_images_are_uploaded(monkeypatch: pytest.MonkeyPatch) -> None:
    description = _schema_description("generate_image", monkeypatch).lower()
    assert "minimax_api_host" in description
    assert "upload" in description
    assert "cloud" in description
    assert "image_gen_base_url" in description
    assert "initial destination" in description
    assert "precedence" in description
    assert "follows redirects" in description
