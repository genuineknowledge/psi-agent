"""``Agent`` and ``tool``: run psi-agent from Python without a YAML file or a separate process."""

from __future__ import annotations

import inspect
import os
import socket
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, overload, runtime_checkable

import anyio
from aiohttp import web

from psi_agent.protocol import DEFAULT_MAX_CONTEXT_TOKENS
from psi_agent.session._compaction import compact_history
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.mcp import McpConnections, McpServer
from psi_agent.session.protocol import AgentChunk
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_permissions import ToolPermissions
from psi_agent.session.tool_registry import ToolFunction, ToolRegistry

ToolCallable = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class Tool:
    """An async function plus the schema the model sees. Build one with ``@tool``."""

    func: ToolCallable
    definition: ToolFunction

    @property
    def name(self) -> str:
        return self.definition.name

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return await self.func(*args, **kwargs)


@overload
def tool(func: ToolCallable, /) -> Tool: ...
@overload
def tool(*, name: str | None = None, description: str | None = None) -> Callable[[ToolCallable], Tool]: ...
def tool(
    func: ToolCallable | None = None, /, *, name: str | None = None, description: str | None = None
) -> Tool | Callable[[ToolCallable], Tool]:
    """Turn an async function into a tool; the schema is built and checked here, not at first call.

    Parameters, types and the Google-style ``Args:`` docstring follow the same rules as a
    file in ``tools/``. An unsupported annotation or a non-async function raises ``TypeError``.
    """

    def wrap(fn: ToolCallable) -> Tool:
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"@tool needs an async function, got {fn!r}")
        definition = ToolFunction.from_callable(fn)
        if name is not None:
            definition = ToolFunction(name=name, description=definition.description, parameters=definition.parameters)
        if description is not None:
            definition = ToolFunction(name=definition.name, description=description, parameters=definition.parameters)
        return Tool(func=fn, definition=definition)

    return wrap(func) if func is not None else wrap


@runtime_checkable
class Hooks(Protocol):
    """Optional turn hooks. Every method that is defined must be ``async``.

    The same names work as module-level functions in a capability pack's ``systems/system.py``.
    """

    async def system_before_turn(self, user_message: dict[str, Any]) -> dict[str, Any]: ...
    async def system_after_turn(self, user_message: dict[str, Any], assistant_message: dict[str, Any]) -> None: ...
    async def turn_context_builder(self) -> str: ...


_HOOK_NAMES = ("system_before_turn", "system_after_turn", "turn_context_builder")


def _hook(hooks: object, hook_name: str) -> Callable[..., Any] | None:
    func = getattr(hooks, hook_name, None)
    if func is None:
        return None
    if not inspect.iscoroutinefunction(func):
        raise TypeError(f"hook {hook_name!r} must be async")
    return func


@dataclass
class Model:
    """Upstream model settings. Empty fields fall back to ``PSI_AI_PROVIDER`` / ``PSI_AI_MODEL`` /
    ``PSI_AI_API_KEY`` / ``PSI_AI_BASE_URL``, as for ``psi-agent ai``."""

    model: str = ""
    provider: str = ""
    api_key: str = ""
    base_url: str = ""

    def resolved(self) -> Model:
        return Model(
            model=self.model or os.environ.get("PSI_AI_MODEL", ""),
            provider=self.provider or os.environ.get("PSI_AI_PROVIDER", "") or "openai",
            api_key=self.api_key or os.environ.get("PSI_AI_API_KEY", ""),
            base_url=self.base_url or os.environ.get("PSI_AI_BASE_URL", ""),
        )


@dataclass
class RunResult:
    """What ``Agent.run`` returns: the final answer and the reasoning shown along the way."""

    output: str
    reasoning: str = ""
    chunks: list[AgentChunk] = field(default_factory=list)


class Agent:
    """One conversation with a model and a set of tools, driven from Python.

    The model forwarder runs inside this process on a private loopback port, so the turn
    loop, tool calling, history and compaction are the same code the socket deployment runs.

    ``permissions`` gates tool calls; an ``ask`` rule needs an ``approver`` there, since
    an in-process agent has no channel to ask through.

    Long conversations are summarized once the prompt passes ``max_context_tokens``; 0 turns
    that off.

    >>> agent = Agent(model="gpt-4o-mini", tools=[get_weather], system_prompt="Be brief.")
    >>> async with agent:
    ...     result = await agent.run("Weather in Hefei?")
    """

    def __init__(
        self,
        model: str | Model = "",
        *,
        tools: Sequence[Tool | ToolCallable] = (),
        system_prompt: str | Callable[[], Awaitable[str]] = "",
        hooks: object | None = None,
        workspace: str | Path | None = None,
        history_path: str | Path | None = None,
        max_tool_rounds: int | None = None,
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
        permissions: ToolPermissions | None = None,
        mcp_servers: Sequence[McpServer] = (),
    ) -> None:
        self._model = (model if isinstance(model, Model) else Model(model=model)).resolved()
        self._tools = [t if isinstance(t, Tool) else tool(t) for t in tools]
        names = [t.name for t in self._tools]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate tool names: {sorted({n for n in names if names.count(n) > 1})}")
        self._system_prompt = system_prompt
        self._hooks = {n: _hook(hooks, n) for n in _HOOK_NAMES} if hooks is not None else {}
        self._workspace = Path(workspace) if workspace is not None else None
        self._history_path = Path(history_path) if history_path is not None else None
        self._max_tool_rounds = max_tool_rounds
        self._max_context_tokens = max_context_tokens
        self._permissions = permissions
        self._mcp_servers = list(mcp_servers)
        self._registry = ToolRegistry()
        self._registry.add_virtual(
            "python", {t.name: t.definition for t in self._tools}, {t.name: t.func for t in self._tools}
        )
        self._stack: AsyncExitStack | None = None
        self._session: SessionAgent | None = None

    async def __aenter__(self) -> Agent:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Start the in-process model forwarder. ``run`` calls this on first use."""
        if self._stack is not None:
            return
        # any-llm takes about 0.7 s to import; keep it off the `import psi_agent` path.
        from psi_agent.ai import build_ai_app, close_ai_app  # noqa: PLC0415

        stack = AsyncExitStack()
        m = self._model
        app = build_ai_app(
            provider=m.provider,
            model=m.model,
            api_key=m.api_key,
            base_url=m.base_url,
            max_context_tokens=self._max_context_tokens,
        )
        stack.push_async_callback(close_ai_app, app)
        runner = web.AppRunner(app)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        await web.SockSite(runner, sock).start()
        ai_address = f"http://127.0.0.1:{port}"
        self._stack = stack
        if self._mcp_servers:
            # Open and closed in this task: close() must run in the task that called start().
            connections = McpConnections(self._mcp_servers)
            tg = await stack.enter_async_context(anyio.create_task_group())
            stack.callback(connections.close)
            await tg.start(connections.run, self._registry)
        if self._session is not None:
            self._session._ai_client = AiClient(ai_address)
            return
        prompt = self._system_prompt

        async def builder() -> str:
            return prompt if isinstance(prompt, str) else await prompt()

        system = SystemPrompt(
            builder=builder,
            compaction_fn=compact_history if self._max_context_tokens > 0 else None,
            before_turn=self._hooks.get("system_before_turn"),
            after_turn=self._hooks.get("system_after_turn"),
            turn_context_fn=self._hooks.get("turn_context_builder"),
        )
        conversation = Conversation(path=self._history_path)
        kwargs: dict[str, Any] = {}
        if self._max_tool_rounds is not None:
            kwargs["max_tool_rounds"] = self._max_tool_rounds
        self._session = SessionAgent(
            ai_client=AiClient(ai_address),
            conversation=conversation,
            tool_registry=self._registry,
            system_prompt=system,
            workspace_path=self._workspace,
            max_context_tokens=self._max_context_tokens,
            permissions=self._permissions,
            **kwargs,
        )

    async def close(self) -> None:
        """Stop the forwarder. The agent can be started again; history is kept."""
        stack, self._stack = self._stack, None
        if stack is not None:
            await stack.aclose()

    @property
    def messages(self) -> list[dict[str, Any]]:
        """The conversation so far, in OpenAI chat format."""
        return list(self._session._conversation.messages) if self._session is not None else []

    async def run_stream(self, message: str) -> AsyncGenerator[AgentChunk]:
        """Run one turn and yield chunks as the model and tools produce them."""
        if self._stack is None:
            await self.start()
        assert self._session is not None
        async with self._session.turn_lock(), aclosing(self._session.run({"role": "user", "content": message})) as run:
            async for chunk in run:
                yield chunk

    async def run(self, message: str) -> RunResult:
        """Run one turn and return the final answer."""
        chunks: list[AgentChunk] = []
        async with aclosing(self.run_stream(message)) as stream:
            async for chunk in stream:
                chunks.append(chunk)
        output = "".join(c.content for c in chunks if c.content)
        reasoning = "".join(c.reasoning for c in chunks if c.reasoning)
        return RunResult(output=output, reasoning=reasoning, chunks=chunks)
