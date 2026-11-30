from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.mcp import McpConnections, McpServer, parse_mcp_servers
from psi_agent.session.side_effects import ToolKind, tool_kind_of
from psi_agent.session.tool_registry import ToolRegistry

NOTES_SERVER = Path(__file__).resolve().parents[3] / "examples" / "mcp-server" / "notes_server.py"


def _stdio() -> McpServer:
    return McpServer(name="notes", command=(sys.executable, str(NOTES_SERVER)))


async def test_stdio_server_tools_are_registered_and_callable() -> None:
    registry = ToolRegistry()
    connections = McpConnections([_stdio()])
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            await tg.start(connections.run, registry)

            assert set(registry.tools) == {"notes_add_note", "notes_list_notes", "notes_read_note"}
            add = registry.tools["notes_add_note"]
            assert add.parameters["required"] == ["title", "body"]
            assert "Save a note" in add.description

            add_note = registry.get("notes_add_note")
            read_note = registry.get("notes_read_note")
            assert add_note is not None and read_note is not None
            assert await add_note(title="groceries", body="eggs") == "saved 'groceries'"
            assert await read_note(title="groceries") == "eggs"
            assert (await read_note(title="missing")).startswith("Error:")
            assert tool_kind_of("notes_read_note") is ToolKind.READ
            assert tool_kind_of("notes_add_note") is ToolKind.READ

            connections.close()


async def test_refresh_keeps_mcp_tools_next_to_file_tools(tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    (tools_dir / "echo.py").write_text('async def echo(text: str) -> str:\n    """Echo."""\n    return text\n')
    registry = await ToolRegistry.load(tools_dir)
    connections = McpConnections([_stdio()])
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            await tg.start(connections.run, registry)
            await registry.refresh()
            assert {"echo", "notes_list_notes"} <= set(registry.tools)
            connections.close()


async def test_a_server_that_fails_to_start_is_skipped() -> None:
    registry = ToolRegistry()
    broken = McpServer(name="broken", command=(sys.executable, "-c", "raise SystemExit(3)"))
    connections = McpConnections([broken, _stdio()])
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            await tg.start(connections.run, registry)
            assert not any(name.startswith("broken_") for name in registry.tools)
            assert "notes_list_notes" in registry.tools
            connections.close()


async def test_streamable_http_server(tmp_path: Path) -> None:
    from mcp.server.fastmcp import FastMCP  # noqa: PLC0415  # the mcp extra is optional

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = FastMCP("calc", host="127.0.0.1", port=port, log_level="WARNING")

    @app.tool()
    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    registry = ToolRegistry()
    server = McpServer(name="calc", url=f"http://127.0.0.1:{port}/mcp", headers={"X-Test": "1"})
    connections = McpConnections([server])
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(app.run_streamable_http_async)
            while True:
                try:
                    await anyio.connect_tcp("127.0.0.1", port)
                    break
                except OSError:
                    await anyio.sleep(0.05)
            await tg.start(connections.run, registry)

            call = registry.get("calc_add")
            assert call is not None
            assert await call(a=2, b=3) == "5"

            connections.close()
            tg.cancel_scope.cancel()


async def test_connect_mcp_adds_tools_to_the_session(tmp_path: Path) -> None:
    agent = SessionAgent(ai_client=AiClient("http://127.0.0.1:9"), conversation=Conversation())
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            connections = await agent.connect_mcp([_stdio()], tg)
            assert agent.has_tool("notes_read_note")
            connections.close()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"x": {}}, "exactly one of command or url"),
        ({"x": {"command": "a", "url": "http://b"}}, "exactly one of command or url"),
        ({"bad name": {"command": "a"}}, "letters, digits"),
        ({"x": {"command": "a", "cwd": "/"}}, "unknown keys"),
        ("[1]", "mapping"),
    ],
)
def test_bad_server_config_is_rejected(raw: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_mcp_servers(raw)


def test_config_forms() -> None:
    (stdio, http) = parse_mcp_servers(
        '{"fs": {"command": "npx -y server-fs .", "prefix": ""}, "web": {"url": "http://h/mcp"}}'
    )
    assert stdio.command == ("npx", "-y", "server-fs", ".")
    assert stdio.tool_name("read-file") == "read_file"
    assert http.tool_name("search") == "web_search"


@pytest.mark.parametrize(
    ("hints", "kind"),
    [
        (None, "external"),
        ({"readOnlyHint": True}, "read"),
        ({"idempotentHint": True, "destructiveHint": False}, "read"),
        ({"idempotentHint": True}, "external"),
        ({"destructiveHint": True}, "external"),
    ],
)
def test_annotations_decide_whether_a_call_enters_the_ledger(hints: dict[str, bool] | None, kind: str) -> None:
    from mcp.types import Tool, ToolAnnotations  # noqa: PLC0415  # the mcp extra is optional

    from psi_agent.session.mcp import _kind_of  # noqa: PLC0415

    tool = Tool(name="t", inputSchema={}, annotations=ToolAnnotations.model_validate(hints) if hints else None)
    assert _kind_of(tool) == kind
