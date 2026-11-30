"""Scripted harness around ``run_method`` for the shipped ``approval_gate.method`` example.

Only the step-agent completion and the pack tool discovery are replaced; the Method source
and the Program are the files under ``agents/desktop/skills/method/examples/``, copied
unchanged. The scripted step agent answers the Human preparation step with a fixed question
and, for the Program step, calls the real ``execute_program`` / ``submit_program_result``.

Importable from tests (in-process) and runnable as a module so a test can start a run in one
process and resume it in another (``python -m tests.agents.desktop.approval_gate_harness``).
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import anyio
from loguru import logger

from psi_agent.session.runtime_context import runtime_scope
from psi_agent.tools import ToolRegistry

REPO = Path(__file__).parents[3]
AGENT = REPO / "agents" / "desktop"
EXAMPLES = anyio.Path(AGENT / "skills" / "method" / "examples")
EFFECT_FILE = "approval-effect.txt"

# The tool lives on the pack's tools/ path, not in an installed package. conftest adds it for
# pytest; the subprocess entry below has no conftest, so add it before the lazy import.
if str(AGENT / "tools") not in sys.path:
    sys.path.insert(0, str(AGENT / "tools"))

rm: Any = importlib.import_module("run_method")


async def prepare_workspace(root: Path) -> None:
    """Lay the example out the way a workspace has it: Program under skills/, Method under methods/."""
    base = anyio.Path(root)
    await (base / "skills" / "method" / "examples").mkdir(parents=True)
    await (base / "methods").mkdir()
    for name in ("approval_gate.method", "approval_effect.py"):
        await (base / "skills" / "method" / "examples" / name).write_bytes(await (EXAMPLES / name).read_bytes())
    await (base / "methods" / "approval_gate.method").write_bytes(
        await (EXAMPLES / "approval_gate.method").read_bytes()
    )
    await (base / "marker.txt").write_text("synthetic marker\n", encoding="utf-8")


class Script:
    """What the scripted step agent did, and an optional hang before the protected Program."""

    def __init__(self, *, hang_before_program: bool = False) -> None:
        self.hang_before_program = hang_before_program
        self.program_calls = 0
        self.program_results: list[dict[str, Any]] = []
        self.reached_program = anyio.Event()

    async def complete(self, agent: Any, conversation: Any, message: Any, **kwargs: Any) -> str:
        execute = agent._tool_registry.get("execute_program")
        if execute is None:
            return json.dumps(
                {
                    "question": "Apply the protected effect?",
                    "options": ["approve", "reject"],
                    "recommended": 1,
                    "default": "",
                }
            )
        if self.hang_before_program:
            self.reached_program.set()
            await anyio.sleep_forever()
        self.program_calls += 1
        result = json.loads(await execute(runtime=sys.executable))
        self.program_results.append({k: result.get(k) for k in ("exit_code", "stdout", "stderr")})
        submit = agent._tool_registry.get("submit_program_result")
        if submit is not None and result.get("exit_code") == 0:
            await submit()
        return ""


@contextmanager
def scripted(root: Path, script: Script) -> Iterator[None]:
    """Bind *root* as the workspace and swap in the scripted step agent."""

    async def empty_tools(*_args: Any, **_kwargs: Any) -> ToolRegistry:
        return ToolRegistry()

    with (
        runtime_scope(session_id="a1", workspace=str(root), agent=str(AGENT)),
        patch.object(rm, "current_tool_ai_socket", return_value="unused-scripted-adapter"),
        patch.object(rm, "_load_step_tools", empty_tools),
        patch.object(rm, "_complete_step_agent", script.complete),
    ):
        yield


async def start(root: Path, script: Script) -> dict[str, Any]:
    """``run_method`` on the example; returns the decoded result (a ``$method/control`` envelope)."""
    with scripted(root, script):
        raw = await rm.run_method("methods/approval_gate.method", inputs_json=json.dumps({"marker": "marker.txt"}))
    decoded = json.loads(raw)
    assert isinstance(decoded, dict)
    return decoded


async def resume(root: Path, script: Script, control: dict[str, Any], response: str) -> str:
    """``run_method_resume`` answering the request carried by *control*."""
    with scripted(root, script):
        return await rm.run_method_resume(control["run_id"], control["request"]["request_id"], response)


def _main() -> None:
    """Subprocess entry: ``start ROOT`` or ``resume ROOT RUN_ID REQUEST_ID RESPONSE``; prints one JSON line."""
    logger.remove()
    mode, root = sys.argv[1], Path(sys.argv[2])

    async def go() -> object:
        script = Script()
        with anyio.fail_after(60):
            if mode == "start":
                return await start(root, script)
            control = {"run_id": sys.argv[3], "request": {"request_id": sys.argv[4]}}
            return json.loads(await resume(root, script, control, sys.argv[5]))

    out = anyio.run(go)
    sys.stdout.write("RESULT " + json.dumps({"pid": os.getpid(), "value": out}) + "\n")


if __name__ == "__main__":
    _main()
