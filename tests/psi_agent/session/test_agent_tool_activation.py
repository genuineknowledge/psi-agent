"""Activation where it is billed: the ``tools`` array of the *next* request.

``test_tool_activation.py`` pins the rules; this file runs a real ``SessionAgent``
turn against a mock upstream and asserts on the request bodies it actually sent.
If the hook in ``agent.py`` were removed, the pure functions would still be
correct and still green — only this file goes red.

The tool pack is synthetic on purpose. A real ``tool_describe`` reads the
desktop pack's static index and would need that whole directory on ``sys.path``
(a known source of cross-pack shadowing in this suite); what the agent loop
depends on is the reply's contract — ``Tool: <name>\\n...`` — and that contract
is pinned separately against the real file in
``tests/agents/test_tool_discovery_coverage.py``.
"""

from __future__ import annotations

import json
import socket as _s
from pathlib import Path

import pytest
from aiohttp import web

import psi_agent.metrics as metrics
from psi_agent.session.agent import SessionAgent
from psi_agent.session.ai_client import AiClient
from psi_agent.session.conversation import Conversation
from psi_agent.session.tool_activation import ACTIVATION_ENV
from psi_agent.session.tool_exposure import EXPOSURE_TIER_ENV, MANIFEST_NAME
from psi_agent.session.tool_registry import ToolRegistry

# A set, not a list: the base array's discovery names are appended in
# ``DISCOVERY_TOOLS`` iteration order, which is a ``frozenset`` and therefore
# varies between processes. What this feature promises is that activated names
# come *after* whatever the base is, not that the base itself is stable across
# restarts.
_BASE_NAMES = frozenset({"declared_tool", "tool_search", "tool_describe"})


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _call(name: str, arguments: dict, index: int = 0) -> dict:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": f"c{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def _calls(*pairs: tuple[str, dict]) -> dict:
    """Several tool calls in one round (the model describing a batch at once)."""
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": f"c{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(pairs)
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def _stop(content: str = "ok") -> dict:
    return {
        "id": "mock",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
    }


class _ScriptedAI:
    """One scripted SSE response per request; the last script repeats."""

    def __init__(self, scripts: list[dict]) -> None:
        self._scripts = scripts
        self.requests: list[dict] = []
        self._runner: web.AppRunner | None = None

    async def start(self) -> str:
        async def handler(request: web.Request) -> web.StreamResponse:
            self.requests.append(await request.json())
            index = min(len(self.requests) - 1, len(self._scripts) - 1)
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(_sse(self._scripts[index]))
            await response.write(b"data: [DONE]\n\n")
            return response

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        await web.SockSite(self._runner, sock).start()
        return f"http://127.0.0.1:{port}"

    async def cleanup(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def _write_pack(tools_dir: Path, *, describe_known: tuple[str, ...]) -> None:
    """A narrowed pack: one declared tool, hidden ones, and a contract-faithful describe.

    ``describe_known`` is what the stub's static index finds. It can include a
    name with no tool file behind it — the ghost case.
    """
    tools_dir.mkdir(parents=True, exist_ok=True)
    for name in ("declared_tool", "hidden_tool", "other_hidden", "tool_search"):
        (tools_dir / f"{name}.py").write_text(
            f'\nasync def {name}() -> str:\n    """Tool {name}."""\n    return "{name}"\n',
            encoding="utf-8",
        )
    (tools_dir / "tool_describe.py").write_text(
        "async def tool_describe(name: str) -> str:\n"
        '    """Describe one tool."""\n'
        f"    known = {sorted(describe_known)!r}\n"
        "    if name in known:\n"
        '        return f"Tool: {name}\\nFile: {name}.py\\nSignature: async def {name}()\\n\\nTool {name}."\n'
        '    return f"(no tool named {name!r}; use tool_search to list available tools)"\n',
        encoding="utf-8",
    )
    (tools_dir / MANIFEST_NAME).write_text("declared_tool\n", encoding="utf-8")


def _names(request: dict) -> list[str]:
    return [entry["function"]["name"] for entry in request["tools"]]


async def _turn(tools_dir: Path, server: _ScriptedAI, base: str, session: Path) -> SessionAgent:
    registry = await ToolRegistry.load(tools_dir)
    agent = SessionAgent(
        ai_client=AiClient(base),
        conversation=Conversation(path=session),
        tool_registry=registry,
    )
    _ = [chunk async for chunk in agent.run({"role": "user", "content": "hi"})]
    return agent


@pytest.fixture(autouse=True)
def _narrowed_gear(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default tier is the one this feature exists for; pin it per test."""
    monkeypatch.delenv(EXPOSURE_TIER_ENV, raising=False)
    monkeypatch.delenv(ACTIVATION_ENV, raising=False)


async def test_describe_adds_the_schema_to_the_next_request(tmp_path: Path) -> None:
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool", "other_hidden"))
    server = _ScriptedAI([_call("tool_describe", {"name": "hidden_tool"}), _stop()])
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert len(server.requests) == 2
    first, second = (_names(r) for r in server.requests)
    assert set(first) == _BASE_NAMES
    assert second[:-1] == first, "base 的顺序不能被激活改动"
    assert second[-1] == "hidden_tool", "激活项应追加在冻结 base 之后"


async def test_activation_survives_into_the_next_turn_without_duplicating(tmp_path: Path) -> None:
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool"))
    server = _ScriptedAI([_call("tool_describe", {"name": "hidden_tool"}), _stop()])
    base = await server.start()
    try:
        registry = await ToolRegistry.load(pack)
        agent = SessionAgent(
            ai_client=AiClient(base),
            conversation=Conversation(path=tmp_path / "s.jsonl"),
            tool_registry=registry,
        )
        for _ in range(2):
            _ = [chunk async for chunk in agent.run({"role": "user", "content": "hi"})]
    finally:
        await server.cleanup()

    assert len(server.requests) == 3
    assert _names(server.requests[2]) == _names(server.requests[1])
    assert set(_names(server.requests[2])) == _BASE_NAMES | {"hidden_tool"}


async def test_a_tool_described_twice_is_added_once(tmp_path: Path) -> None:
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool"))
    server = _ScriptedAI(
        [
            _call("tool_describe", {"name": "hidden_tool"}),
            _call("tool_describe", {"name": "hidden_tool"}),
            _stop(),
        ]
    )
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert [_names(r).count("hidden_tool") for r in server.requests] == [0, 1, 1]


async def test_describing_an_exposed_tool_changes_nothing(tmp_path: Path) -> None:
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool"))
    server = _ScriptedAI([_call("tool_describe", {"name": "declared_tool"}), _stop()])
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert _names(server.requests[1]) == _names(server.requests[0])


async def test_an_unknown_name_is_not_activated(tmp_path: Path) -> None:
    """A miss returns suggestions; none of those names may be activated."""
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool", "other_hidden"))
    server = _ScriptedAI([_call("tool_describe", {"name": "hidden"}), _stop()])
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert _names(server.requests[1]) == _names(server.requests[0])


async def test_a_ghost_in_the_index_is_not_activated(tmp_path: Path) -> None:
    """The static index can know a name the registry does not; the model would
    get a schema every call fails."""
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "ghost_tool"))
    server = _ScriptedAI([_call("tool_describe", {"name": "ghost_tool"}), _stop()])
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert _names(server.requests[1]) == _names(server.requests[0])


async def test_a_batch_of_describes_is_appended_in_name_order(tmp_path: Path) -> None:
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool", "other_hidden"))
    server = _ScriptedAI(
        [
            _calls(("tool_describe", {"name": "other_hidden"}), ("tool_describe", {"name": "hidden_tool"})),
            _stop(),
        ]
    )
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    base_len = len(_BASE_NAMES)
    assert _names(server.requests[1])[:base_len] == _names(server.requests[0])
    assert _names(server.requests[1])[base_len:] == ["hidden_tool", "other_hidden"]


async def test_the_switch_turns_activation_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ACTIVATION_ENV, "off")
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool"))
    server = _ScriptedAI([_call("tool_describe", {"name": "hidden_tool"}), _stop()])
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert _names(server.requests[1]) == _names(server.requests[0])


async def test_the_activated_tool_can_be_called_in_the_same_turn(tmp_path: Path) -> None:
    """The point of the bridge: describe, then call — no user follow-up."""
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool"))
    server = _ScriptedAI(
        [
            _call("tool_describe", {"name": "hidden_tool"}),
            _call("hidden_tool", {}),
            _stop(),
        ]
    )
    base = await server.start()
    try:
        agent = await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()

    assert len(server.requests) == 3
    executed = [
        m["content"] for m in agent._conversation.messages if m.get("role") == "tool" and m.get("name") == "hidden_tool"
    ]
    assert executed == ["hidden_tool"], "激活后模型必须能直接调用刚 describe 的工具"


async def test_metrics_keep_exposed_as_the_base_and_report_activated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tools_exposed`` must keep reading as the narrowing's 22, not 22+N."""
    rows: list[dict[str, object]] = []

    async def sink(payload: dict[str, object]) -> None:
        rows.append(payload)

    default = metrics._jsonl_sink
    metrics.set_sink(sink)
    monkeypatch.delenv("PSI_METRICS", raising=False)
    pack = tmp_path / "tools"
    _write_pack(pack, describe_known=("declared_tool", "hidden_tool"))
    server = _ScriptedAI([_call("tool_describe", {"name": "hidden_tool"}), _stop()])
    base = await server.start()
    try:
        await _turn(pack, server, base, tmp_path / "s.jsonl")
    finally:
        await server.cleanup()
        metrics.set_sink(default)

    row = next(r for r in rows if r.get("event") == "turn")
    exposed, activated = row["tools_exposed"], row["tools_activated"]
    assert isinstance(exposed, int) and isinstance(activated, int)
    assert exposed == len(_BASE_NAMES)
    assert activated == 1
    assert len(server.requests[1]["tools"]) == exposed + activated
