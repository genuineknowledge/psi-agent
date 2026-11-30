"""MCP servers as Session tools. Each server stays connected for the Session's lifetime.

Needs the ``mcp`` extra (``pip install 'psi-agent[mcp]'``). Spec:
https://modelcontextprotocol.io/specification
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx
from loguru import logger

from psi_agent._extras import require
from psi_agent.session.side_effects import ToolKind, register_tool_kinds
from psi_agent.session.tool_registry import ToolFunction, ToolRegistry

_NAME = re.compile(r"[^A-Za-z0-9_]")


@dataclass(frozen=True)
class McpServer:
    """One MCP server. Set ``command`` for stdio or ``url`` for streamable HTTP, not both.

    Tools are named ``<name>_<tool>`` unless ``prefix`` is given; ``prefix=""`` keeps the
    server's own names.
    """

    name: str
    command: tuple[str, ...] = ()
    url: str = ""
    env: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    prefix: str | None = None

    def __post_init__(self) -> None:
        if not self.name or _NAME.search(self.name):
            raise ValueError(f"MCP server name must be letters, digits or _: {self.name!r}")
        if bool(self.command) == bool(self.url):
            raise ValueError(f"MCP server {self.name!r}: set exactly one of command or url")

    @classmethod
    def from_config(cls, name: str, raw: Mapping[str, Any]) -> McpServer:
        """From ``{"command": [...]|"str", "url", "env", "headers", "prefix"}``, as in YAML."""
        unknown = set(raw) - {"command", "url", "env", "headers", "prefix"}
        if unknown:
            raise ValueError(f"MCP server {name!r}: unknown keys {sorted(unknown)}")
        command = raw.get("command", ())
        if isinstance(command, str):
            command = command.split()
        return cls(
            name=name,
            command=tuple(str(c) for c in command),
            url=str(raw.get("url", "")),
            env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
            headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
            prefix=raw.get("prefix"),
        )

    def tool_name(self, tool: str) -> str:
        prefix = f"{self.name}_" if self.prefix is None else self.prefix
        return _NAME.sub("_", f"{prefix}{tool}")

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Any]:
        """An initialized ``mcp.ClientSession`` for this server."""
        mcp = require("mcp", extra="mcp")
        async with AsyncExitStack() as stack:
            if self.command:
                stdio = require("mcp.client.stdio", extra="mcp")
                params = mcp.StdioServerParameters(
                    command=self.command[0], args=list(self.command[1:]), env=dict(self.env) or None
                )
                read, write = await stack.enter_async_context(stdio.stdio_client(params))
            else:
                http = require("mcp.client.streamable_http", extra="mcp")
                client = await stack.enter_async_context(
                    httpx.AsyncClient(headers=dict(self.headers), timeout=httpx.Timeout(30, read=300))
                )
                read, write, _ = await stack.enter_async_context(
                    http.streamable_http_client(self.url, http_client=client)
                )
            session = await stack.enter_async_context(mcp.ClientSession(read, write))
            await session.initialize()
            yield session


def _kind_of(tool: Any) -> ToolKind:
    """Map the server's MCP tool annotations onto the side-effect ledger.

    The ledger exists to stop a blind retry from repeating an effect. A read-only tool, or an
    idempotent non-destructive one, is safe to repeat, so neither enters it. Any other call
    reached an outside process and is recorded as external.
    """
    hints = tool.annotations
    if hints is not None and (hints.readOnlyHint or (hints.idempotentHint and hints.destructiveHint is False)):
        return ToolKind.READ
    return ToolKind.EXTERNAL


def _result_text(result: Any) -> str:
    texts = [block.text for block in result.content if getattr(block, "type", "") == "text"]
    if not texts and result.structuredContent is not None:
        texts = [json.dumps(result.structuredContent, ensure_ascii=False)]
    body = "\n".join(texts) or "(no text content)"
    return f"Error: {body}" if result.isError else body


class McpConnections:
    """Keeps each server connected and adds its tools to a registry.

    The connection lives in a task of its own, because an MCP client's transport must be
    opened and closed in the same task. Calls from tool tasks go through the open session.
    """

    def __init__(self, servers: list[McpServer]) -> None:
        self._servers = servers
        self._sessions: dict[str, Any] = {}
        self._stop = anyio.Event()

    async def run(self, registry: ToolRegistry, *, task_status: Any = anyio.TASK_STATUS_IGNORED) -> None:
        """Connect every server, register its tools, signal ready, then hold the connections open.

        A missing ``mcp`` extra raises here; only an unreachable server is skipped.
        """
        require("mcp", extra="mcp")
        async with anyio.create_task_group() as tg:
            for server in self._servers:
                await tg.start(self._hold, server, registry)
            task_status.started()
            await self._stop.wait()
            tg.cancel_scope.cancel()

    def close(self) -> None:
        self._stop.set()

    async def _hold(self, server: McpServer, registry: ToolRegistry, *, task_status: Any) -> None:
        try:
            async with server.connect() as session:
                listed = (await session.list_tools()).tools
                self._sessions[server.name] = session
                tools: dict[str, ToolFunction] = {}
                funcs: dict[str, Callable[..., Any]] = {}
                for tool in listed:
                    name = server.tool_name(tool.name)
                    schema = dict(tool.inputSchema or {"type": "object", "properties": {}})
                    tools[name] = ToolFunction(name=name, description=tool.description or "", parameters=schema)
                    funcs[name] = self._caller(server.name, tool.name)
                register_tool_kinds({server.tool_name(t.name): _kind_of(t) for t in listed})
                registry.add_virtual(f"mcp:{server.name}", tools, funcs)
                logger.info(f"MCP server {server.name!r}: {len(tools)} tool(s) loaded")
                task_status.started()
                await anyio.sleep_forever()
        except Exception as e:
            logger.error(f"MCP server {server.name!r} unavailable, its tools are skipped: {e!r}")
            task_status.started()
        finally:
            self._sessions.pop(server.name, None)

    def _caller(self, server: str, tool: str) -> Callable[..., Any]:
        async def call(**args: Any) -> str:
            session = self._sessions.get(server)
            if session is None:
                return f"Error: MCP server {server!r} is not connected"
            return _result_text(await session.call_tool(tool, args))

        return call


def parse_mcp_servers(raw: Mapping[str, Any] | str | None) -> list[McpServer]:
    """From a mapping of name to server config, or the same mapping as JSON text."""
    if not raw:
        return []
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, Mapping):
        raise ValueError("MCP servers must be a mapping of name to server config")
    return [McpServer.from_config(str(name), cfg) for name, cfg in data.items()]
