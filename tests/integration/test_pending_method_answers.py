"""Pending Method questions survive a Gateway restart and answer exactly once.

Real ``psi-agent gateway-desktop`` processes share one AppData directory. A scripted
model (no real provider) drives the desktop pack's ``run_method`` and
``run_method_resume`` tools through ordinary chat turns, the same path the SPA's
"Needs your input" answer box uses (``[pending-answer] run_id=... request_id=...`` and the answer
inside a fenced block).

Covered: two flows waiting in one workspace, both listed after a restart in creation order
with the Session that started each, answering one with a multiline answer (blank lines
included) leaves the other waiting, the answer is exactly the fenced text and not the
per-turn context the Session appends, replaying the same answer under a different turn
context adds nothing, a conflicting answer is refused, and a Human Step inside ``foreach``
is refused before any run record is created.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web

from tests._agent_trees import require
from tests._socket_dir import socket_in

REPO_ROOT = Path(__file__).parents[2]
DESKTOP_PACK = REPO_ROOT / "agents" / "desktop"
HANDOFF_METHOD = """\
const log_items: Artifact;
const summary: Artifact;
const owner: Artifact;
const extract: Step;
const assign: Step;
const analyst: Agent, Executor;
const reviewer: Human, Executor;
method handoff {
  input_method(handoff) == [log_items];
  consumes(extract) == [log_items];
  produces(extract) == [summary];
  step_executor(extract) == analyst;
  step_name(extract) == "Summarize failed checks";
  step_instruction(extract) == "List the failed check names and their count.";
  consumes(assign) == [summary];
  produces(assign) == [owner];
  step_executor(assign) == reviewer;
  step_name(assign) == "Assign the owner";
  step_instruction(assign) == "Ask the reviewer for the handoff owner.";
  output_method(handoff) == [summary, owner];
}
"""
HUMAN_FOREACH_METHOD = """\
const batch: Method;
const ask_item: Step;
const reviewer: Human, Executor;
const items: Artifact;
const item: Artifact;
const answers: Artifact;

method batch {
  input_method(batch) == [items];
  foreach_item(ask_item, items) == item;
  produces(ask_item) == [answers];
  output_method(batch) == [answers];
  step_executor(ask_item) == reviewer;
  step_name(ask_item) == "Ask per item";
  step_instruction(ask_item) == "Ask the reviewer about the item.";
}
"""
INPUTS = {"log_items": [{"name": "api", "status": "fail"}, {"name": "ui", "status": "pass"}]}
# The model's side of the template contract in ``skills/method/SKILL.md``: the answer is
# only the text inside the fenced block. The Session appends a per-turn context block after
# the whole message (blank line, then date and time), outside the fence.
ANSWER_RE = re.compile(
    r"\[pending-answer\] run_id=(\S+) request_id=(\S+)\n(`{3,})answer\n(.*?)\n\3(?:\n|$)",
    re.S,
)
MULTILINE_ANSWER = "Lin\n\nbackup: Maya\n\n\nreach me on the team channel"


class ScriptedModel:
    """A mock upstream that plays the model's part with fixed rules."""

    def __init__(self) -> None:
        self.asked = 0
        self.tool_results: list[tuple[str, str]] = []

    @staticmethod
    def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call_{name}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        }

    def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        msgs = body["messages"]
        last = msgs[-1]
        content = last.get("content") or ""
        if not isinstance(content, str):
            content = json.dumps(content)
        if "Prepare one request for the person" in content:
            self.asked += 1
            question = {"question": f"Who owns handoff {self.asked}?", "options": [], "recommended": 0, "default": ""}
            return {"content": json.dumps(question)}
        if "Inputs: " in content and "exactly one assigned" in str(msgs[0].get("content")):
            return {"content": json.dumps({"summary": "1 failed: api"})}
        if last.get("role") == "tool":
            self.tool_results.append((str(last.get("name")), content))
            name = last.get("name")
            if name == "run_method":
                try:
                    parsed = json.loads(content)
                except json.JSONDecodeError:
                    parsed = None  # a tool error string: relay it as the reply
                control = parsed.get("$method/control") if isinstance(parsed, dict) else None
                if control:
                    return self._call("clarify", {"question": control["request"]["question"]})
            return {"content": content}
        text = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
        match = ANSWER_RE.search(text if isinstance(text, str) else "")
        if match:
            run_id, request_id, _fence, answer = match.groups()
            return self._call(
                "run_method_resume",
                {"run_id": run_id, "request_id": request_id, "human_response_json": json.dumps(answer)},
            )
        if "start foreach" in str(text):
            return self._call(
                "run_method",
                {"method_path": "methods/batch.method", "inputs_json": json.dumps({"items": ["a", "b"]})},
            )
        if "start" in str(text):
            return self._call(
                "run_method",
                {"method_path": "methods/handoff.method", "inputs_json": json.dumps(INPUTS)},
            )
        return {"content": "ok"}

    async def handler(self, request: web.Request) -> web.StreamResponse:
        delta = self.decide(await request.json())
        finish = "tool_calls" if "tool_calls" in delta else "stop"

        # The Gateway's AI layer validates upstream chunks as OpenAI ``chat.completion.chunk``
        # objects, so a bare ``{"id", "choices"}`` frame is not enough: send the role first,
        # then the payload, then the finish frame, as a real provider does.
        def frame(delta_part: dict[str, Any], finish_reason: str | None) -> str:
            chunk = {
                "id": "scripted",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "scripted",
                "choices": [{"index": 0, "delta": delta_part, "finish_reason": finish_reason}],
            }
            return f"data: {json.dumps(chunk)}\n\n"

        text = frame({"role": "assistant"}, None) + frame(delta, None) + frame({}, finish) + "data: [DONE]\n\n"
        return web.Response(text=text, content_type="text/event-stream")


@asynccontextmanager
async def _scripted_upstream(model: ScriptedModel) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_post("/chat/completions", model.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        await runner.cleanup()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def _gateway(home: Path, appdata: Path, socks: str, workspace: Path) -> AsyncIterator[str]:
    """One real Gateway process; the caller restarts it by entering this twice."""
    port = _free_port()
    env = {
        **os.environ,
        "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
        "PSI_AUTH_ENDPOINT": "",
        "FUSION_MEMORY_ENABLED": "0",
        "HOME": str(home),
    }
    # Start the interpreter itself, not ``uv run``: on Windows ``uv run`` leaves the Gateway as
    # a child of ``uv.exe``, so ``terminate()`` below would kill only the launcher and the
    # Gateway would keep the AppData instance lock, and the restarted Gateway would exit at
    # once with "Another Gateway is already using AppData". On POSIX ``uv`` replaces itself with
    # the child, which is why this only failed on the Windows runner.
    argv = [
        sys.executable, "-m", "psi_agent.cli", "gateway-desktop",
        "--listen", f"http://127.0.0.1:{port}",
        "--appdata", str(appdata),
        "--socket-path", socks,
        "--default-workspace", str(workspace),
        "--default-agent", str(DESKTOP_PACK),
    ]  # fmt: skip
    base = f"http://127.0.0.1:{port}"
    async with await anyio.open_process(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            async with ClientSession(timeout=ClientTimeout(total=5)) as http:
                with anyio.fail_after(60):
                    while True:
                        if proc.returncode is not None:
                            raise RuntimeError(f"Gateway exited before it was ready (exit code {proc.returncode})")
                        try:
                            async with http.get(f"{base}/defaults") as resp:
                                if resp.status == 200:
                                    break
                        except OSError:
                            pass
                        await anyio.sleep(0.3)
            yield base
        finally:
            with anyio.CancelScope(shield=True):
                # A process that already exited has nothing to terminate; do not let that mask
                # the error that is propagating.
                with suppress(ProcessLookupError):
                    proc.terminate()
                with anyio.move_on_after(10):
                    await proc.wait()
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()


async def _chat(base: str, session_id: str, text: str) -> str:
    body = {"chunks": [{"type": "text", "text": text}]}
    out: list[str] = []
    async with (
        ClientSession(timeout=ClientTimeout(total=120)) as http,
        http.post(f"{base}/sessions/{session_id}/chat", json=body) as resp,
    ):
        assert resp.status == 200, await resp.text()
        async for raw in resp.content:
            line = raw.decode().strip()
            if not line.startswith("data:") or line.endswith("[DONE]"):
                continue
            try:
                frame = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict) and frame.get("type") == "text" and isinstance(frame.get("text"), str):
                out.append(frame["text"])
    return "".join(out)


async def _session_info(base: str, session_id: str) -> dict[str, Any]:
    async with ClientSession(timeout=ClientTimeout(total=10)) as http, http.get(f"{base}/sessions") as resp:
        sessions = await resp.json()
    (info,) = [s for s in sessions if s["id"] == session_id]
    return info


async def _attentions(base: str, session_id: str) -> list[dict[str, str]]:
    return (await _session_info(base, session_id))["attentions"]


async def _post_json(base: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    async with (
        ClientSession(timeout=ClientTimeout(total=30)) as http,
        http.post(f"{base}{path}", json=body) as resp,
    ):
        assert resp.status == 201, await resp.text()
        return await resp.json()


async def _run_files(workspace: Path) -> dict[str, dict[str, Any]]:
    runs = anyio.Path(workspace) / ".psi" / "method" / "runs"
    return {p.stem: json.loads(await p.read_text(encoding="utf-8")) async for p in runs.glob("*.json")}


async def _lock_files(workspace: Path) -> list[str]:
    locks = anyio.Path(workspace) / ".psi" / "method" / "runs" / "locks"
    if not await locks.is_dir():
        return []
    return sorted([p.name async for p in locks.glob("*")])


async def _artifact_bytes(workspace: Path) -> dict[str, bytes]:
    """Every artifact file under the workspace's method runs, keyed by relative path."""
    root = anyio.Path(workspace) / "methods"
    found: dict[str, bytes] = {}
    async for p in root.rglob("*"):
        if "artifacts" in p.parts and await p.is_file():
            found[str(p.relative_to(root))] = await p.read_bytes()
    return found


@pytest.mark.anyio
async def test_two_pending_questions_survive_restart_and_answer_once(tmp_path: Path, sock_dir: str) -> None:
    require()
    workspace = tmp_path / "ws"
    methods = anyio.Path(workspace) / "methods"
    await methods.mkdir(parents=True)
    await (methods / "handoff.method").write_text(HANDOFF_METHOD, encoding="utf-8")
    await (methods / "batch.method").write_text(HUMAN_FOREACH_METHOD, encoding="utf-8")
    home, appdata = tmp_path / "home", tmp_path / "appdata"
    await anyio.Path(home).mkdir()
    socks = socket_in(sock_dir, "gw")
    model = ScriptedModel()
    async with _scripted_upstream(model) as upstream:
        async with _gateway(home, appdata, socks, workspace) as base:
            ai = await _post_json(
                base,
                "/ais",
                {"provider": "openai", "model": "scripted", "api_key": "k", "base_url": upstream, "id": "ai-1"},
            )
            session = await _post_json(
                base,
                "/sessions",
                {"backend_type": "ai", "backend_id": ai["id"], "id": "pm", "workspace": str(workspace),
                 "agent": str(DESKTOP_PACK)},
            )  # fmt: skip
            assert session["id"] == "pm"
            # What a tool reads as its agent path is the resolved pack directory; the Gateway
            # reports the same value, so a client can match a run's pack to a session's.
            pm_agent_id = session["agent_id"]
            assert pm_agent_id == str(await anyio.Path(DESKTOP_PACK).resolve())
            # The Gateway asks the live Session whether it has the resume tool loaded.
            assert (await _session_info(base, "pm"))["method_resume"] is True
            await _chat(base, "pm", "start the first handoff")
            await anyio.sleep(0.05)
            await _chat(base, "pm", "start the second handoff")
            first_list = await _attentions(base, "pm")
            # Creation order, taken from the ``created_at`` the pack stamps on each run.
            assert [item["question"] for item in first_list] == ["Who owns handoff 1?", "Who owns handoff 2?"]
            assert all(item["origin_session_id"] == "pm" for item in first_list)
            assert first_list[0]["created_at"] < first_list[1]["created_at"]
            for item in first_list:
                stored = (await _run_files(workspace))[item["run_id"]]
                assert (stored["created_at"], stored["origin_session_id"]) == (item["created_at"], "pm")
                # The pack the tool ran under is the one the Gateway reports for the session.
                assert stored["origin_agent"] == item["origin_agent"] == pm_agent_id

        # Restart: new process, same AppData.
        async with _gateway(home, appdata, socks, workspace) as base:
            restored = await _attentions(base, "pm")
            restored_info = await _session_info(base, "pm")
            # Bound again by the restarted Session, and the live Session still has the tool.
            assert restored_info["agent_id"] == pm_agent_id
            assert restored_info["method_resume"] is True
            assert restored == first_list, "both waiting questions must still be listed after a restart"
            first, second = restored

            def pending_message(item: dict[str, str], text: str) -> str:
                return (
                    f"[pending-answer] run_id={item['run_id']} request_id={item['request_id']}\n```answer\n{text}\n```"
                )

            answer = pending_message(first, MULTILINE_ANSWER)
            reply = await _chat(base, "pm", answer)
            assert "1 failed: api" in reply

            runs = await _run_files(workspace)
            assert runs[first["run_id"]]["status"] == "completed"
            # The stored answer is exactly the fenced text: blank lines kept, and none of the
            # per-turn context the Session appended after the message.
            assert runs[first["run_id"]]["human_responses"] == {first["request_id"]: MULTILINE_ANSWER}
            assert runs[first["run_id"]]["outputs"]["owner"] == MULTILINE_ANSWER
            # Answering rewrote the run file; its recorded start does not move.
            assert runs[first["run_id"]]["created_at"] == first["created_at"]
            assert runs[first["run_id"]]["origin_session_id"] == "pm"
            assert runs[second["run_id"]]["status"] == "waiting_for_human"
            assert [item["run_id"] for item in await _attentions(base, "pm")] == [second["run_id"]]

            artifacts_after_answer = await _artifact_bytes(workspace)
            assert any(b"backup: Maya" in data for data in artifacts_after_answer.values())
            assert any(b"1 failed: api" in data for data in artifacts_after_answer.values())

            # Same answer again, a second later so the per-turn clock block differs: accepted,
            # same outputs, no new artifact files or run state.
            await anyio.sleep(1.1)
            before_runs = json.dumps(await _run_files(workspace), sort_keys=True)
            replay = await _chat(base, "pm", answer)
            assert "backup: Maya" in replay
            assert await _artifact_bytes(workspace) == artifacts_after_answer
            assert json.dumps(await _run_files(workspace), sort_keys=True) == before_runs

            # A different answer to the completed request is refused and changes nothing.
            refused = await _chat(base, "pm", pending_message(first, "Someone else"))
            assert "already has a different response" in refused
            assert await _artifact_bytes(workspace) == artifacts_after_answer
            assert json.dumps(await _run_files(workspace), sort_keys=True) == before_runs

            # A Human Step inside foreach is refused with a clear error before the run is
            # created: no run record, no lock file, nothing listed.
            runs_before_foreach = set(await _run_files(workspace))
            locks_before_foreach = await _lock_files(workspace)
            rejected = await _chat(base, "pm", "start foreach")
            assert "Human executors are not supported for foreach steps" in rejected
            assert "no iteration identity" in rejected
            assert set(await _run_files(workspace)) == runs_before_foreach
            assert await _lock_files(workspace) == locks_before_foreach
            assert [item["run_id"] for item in await _attentions(base, "pm")] == [second["run_id"]]
