"""The Method example in docs/examples.md, executed as written.

``docs/examples.md`` section 2 and 3 tell a reader to save a Method under
``methods/registry/<slug>/``, find it by name, call it with ``run_method``, answer a
Human Step in a later turn and resume with ``run_method_resume``. Those are claims
about files and tool calls, so this test makes each of them with the real desktop
tools in a clean workspace:

    save -> find by name -> call -> stop at the Human Step -> resume in a NEW process

The model is a loopback mock: the only model call in this flow is the one that
phrases the Human question, and the mock answers it with a fixed JSON question.
Resuming in a separate interpreter is the point of the last step: the wait state must
live in the workspace, not in anything the first process held in memory.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import textwrap
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web

from psi_agent.session.runtime_context import runtime_scope
from psi_agent.session.tool_ai_socket import tool_ai_socket_scope
from psi_agent.session.tool_registry import ToolRegistry
from tests._agent_trees import REPO_ROOT, require

pytestmark = [pytest.mark.skipif("desktop" not in require(), reason="needs the desktop agent pack")]

AGENT = REPO_ROOT / "agents" / "desktop"
DOC = REPO_ROOT / "docs" / "examples.md"

METHOD_PATH = "methods/registry/weekly-report/weekly-report.method"
QUESTION = "Send the weekly report?"
METHOD_SOURCE = textwrap.dedent(
    """\
    const topic: Artifact;
    const answer: Artifact;

    const ask: Step;
    const reviewer: Human;

    method weekly_report {
      input_method(weekly_report) == [topic];

      consumes(ask) == [topic];
      produces(ask) == [answer];

      output_method(weekly_report) == [answer];

      step_executor(ask) == reviewer;
      step_name(ask) == "Confirm";
      step_instruction(ask) == "Ask whether the weekly report may go out.";
    }
    """
)


class _MockModel:
    """Loopback SSE server: every call is the Human-question phrasing call."""

    def __init__(self) -> None:
        self.calls = 0
        self._runner: web.AppRunner | None = None
        self.url = ""

    async def start(self) -> None:
        async def handler(request: web.Request) -> web.StreamResponse:
            await request.json()
            self.calls += 1
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            content = json.dumps({"question": QUESTION, "options": ["yes", "no"], "recommended": 1, "default": ""})
            chunk = {
                "id": "mock",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "mock",
                "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
            }
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
            await resp.write(b"data: [DONE]\n\n")
            return resp

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        await web.SockSite(self._runner, sock).start()
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"

    async def stop(self) -> None:
        if self._runner is not None:
            with anyio.CancelScope(shield=True):
                await self._runner.cleanup()


async def _call(registry: ToolRegistry, workspace: Path | anyio.Path, url: str, name: str, **kwargs: Any) -> str:
    """Invoke a loaded tool the way a Session turn does: scoped workspace, agent, AI socket."""
    with (
        runtime_scope(session_id="journey", workspace=str(workspace), agent=str(AGENT)),
        tool_ai_socket_scope(url),
    ):
        tool = registry.get(name)
        assert tool is not None, f"tool {name!r} is not registered"
        return await tool(**kwargs)


_RESUME_SCRIPT = """
import json, sys
from pathlib import Path
import anyio
from psi_agent.session.runtime_context import runtime_scope
from psi_agent.session.tool_ai_socket import tool_ai_socket_scope
from psi_agent.session.tool_registry import ToolRegistry

async def main(agent, workspace, url, run_id, request_id, answer):
    registry = await ToolRegistry.load(Path(agent) / "tools")
    with runtime_scope(session_id="journey-new-process", workspace=workspace, agent=agent), tool_ai_socket_scope(url):
        out = await registry.get("run_method_resume")(
            run_id=run_id, request_id=request_id, human_response_json=json.dumps(answer)
        )
    sys.stdout.write("RESULT:" + out)

anyio.run(main, *sys.argv[1:6], json.loads(sys.argv[6]))
"""


@pytest.mark.anyio
async def test_save_find_call_stop_at_human_step_then_resume_in_a_new_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = anyio.Path(tmp_path) / "workspace"
    appdata = anyio.Path(tmp_path) / "appdata"
    await workspace.mkdir()
    monkeypatch.setenv("PSI_APPDATA", str(appdata))

    model = _MockModel()
    await model.start()
    try:
        registry = await ToolRegistry.load(AGENT / "tools")

        # Section 2, "save": the model writes the source at the fixed registry path.
        written = await _call(registry, workspace, model.url, "write", file_path=METHOD_PATH, content=METHOD_SOURCE)
        assert written.startswith("[OK]")
        saved = workspace / METHOD_PATH
        assert await saved.is_file(), "the documented save location is not where the source landed"

        # Section 2, "call": find it by name, then run it with the documented call shape.
        listing = await _call(registry, workspace, model.url, "method_manage", action="list", target="tasks")
        assert "weekly-report" in listing
        out = await _call(
            registry,
            workspace,
            model.url,
            "run_method",
            method_path=METHOD_PATH,
            inputs_json=json.dumps({"topic": "week 47"}),
        )

        # Section 3: the run stops at the Human Step and says so in the documented shape.
        control = json.loads(out)["$method/control"]
        assert control["status"] == "waiting_for_human"
        run_id = control["run_id"]
        request = control["request"]
        assert request["question"] == QUESTION
        assert request["step_id"] == "ask"
        assert model.calls == 1
        # Section 3 file table: private checkpoint under .psi/method/runs/<run id>.json.
        assert await (workspace / ".psi" / "method" / "runs" / f"{run_id}.json").is_file()

        # Section 3, "resume": a NEW interpreter answers; only the workspace carries the state.
        env = {**os.environ, "PSI_APPDATA": str(appdata)}
        result = await anyio.run_process(
            [
                sys.executable,
                "-c",
                _RESUME_SCRIPT,
                str(AGENT),
                str(workspace),
                model.url,
                run_id,
                request["request_id"],
                json.dumps("yes"),
            ],
            env=env,
            check=False,
        )
        stdout = result.stdout.decode()
        assert result.returncode == 0, result.stderr.decode()[-2000:]
        marker = stdout.rfind("RESULT:")
        assert marker != -1, stdout[-1000:]
        assert json.loads(stdout[marker + len("RESULT:") :]) == {"answer": "yes"}

        # Section 2: every run writes its Artifacts under the bundle's runs/<run id>/artifacts/.
        artifacts = workspace / "methods" / "registry" / "weekly-report" / "runs" / run_id / "artifacts"
        assert await (artifacts / "answer.md").is_file()
        assert "yes" in await (artifacts / "answer.md").read_text(encoding="utf-8")
    finally:
        await model.stop()


def test_doc_still_describes_the_flow_this_test_executes() -> None:
    """If docs/examples.md changes its paths or calls, this test must be updated with it."""
    text = DOC.read_text(encoding="utf-8")
    for needle in (
        "methods/registry/weekly-report/weekly-report.method",
        "method_manage",
        'run_method(method_path="methods/registry/weekly-report/weekly-report.method"',
        "<workspace>/.psi/method/runs/<run id>.json",
        "run_method_resume(run_id=",
        "runs/<run id>/artifacts/",
    ):
        assert needle in text, f"docs/examples.md no longer contains {needle!r}"
