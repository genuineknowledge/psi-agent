"""Instructions that reach the model (or an API client) must match what the code does.

Every test here binds a claim to a code branch: either it runs the branch the text
describes, or it checks that a name, value or status the text quotes is the one the
code uses. Sentences are not pinned, so rewording stays free while a claim the code
cannot keep fails.

Claim classes covered: refusal notices, the request-size floor, timeouts with partial
output, schedule/trigger ownership, the generated OpenAPI, the per-turn runtime line,
and Program failure handling in Method.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import os
import re
import shutil
import sys
import types
from pathlib import Path
from typing import Any

import anyio
import pytest
from loguru import logger

from psi_agent.gateway import server as gateway_server
from psi_agent.gateway._openapi import build_openapi_spec
from psi_agent.gateway.desktop import _routes as desktop_routes
from psi_agent.protocol import DEFAULT_MAX_CONTEXT_TOKENS
from psi_agent.session import request_assembly
from psi_agent.session.file_serving import OutboundSendGate
from psi_agent.session.request_assembly import RequestAssembler
from psi_agent.session.runtime_context import path_scope
from psi_agent.session.tool_convergence import (
    CALL_SURFACE_ERROR_LIMIT,
    CALL_SURFACE_NOTICE,
    REFUSAL_PREFIX,
    REPEAT_LIMIT,
    REPEAT_NOTICE,
    UNPRODUCTIVE_LIMIT,
    UNPRODUCTIVE_NOTICE,
    ToolCallConvergence,
    is_refusal_notice,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"

# A refusal may not predict the world. "never"/"forever"-style words are the tell.
_ABSOLUTES = ("不可能", "永远", "never", "forever")
# Statements about what a search/call *would* return, which a refusal cannot know.
_PREDICTS_OUTCOME = re.compile(r"不会(得到|有|再有)|will not (return|produce|give)", re.IGNORECASE)
# Scope: how long the refusal lasts. A statement about when it ends counts too, but says nothing to do.
_SCOPE_THIS_TURN = re.compile(r"本回合|这一回合|当前回合|this turn|下一(条|回合)|next turn", re.IGNORECASE)
# Recovery actions a refusal may truthfully offer: something the model can do while the gate is closed.
# Deliberately a separate pattern with no bare `下一回合`: the words that bound the refusal in time must not
# also count as the thing to do, or `下一回合这个限制会解除` would satisfy both checks with one phrase.
_RECOVERY_ACTIONS = re.compile(
    r"别的(工具|信息来源)|其他(工具|来源)|换一组参数|换一个工具|告诉用户|告知用户|"
    r"已有的返回|上面的(历史|返回)|(留到|等到)下一(条|回合)|下一(条|回合)[^。;,]{0,6}(再|先|重新)(调|试|查|用|发)|"
    r"another (tool|source)|tell the user",
    re.IGNORECASE,
)
# Advice that contradicts a gate that refuses every call this turn: "check, then call again".
_INVITES_RETRY_NOW = re.compile(
    r"(确认|核对|对照)[^。;,]{0,40}(后|之后)再(调|试|发)|then call (it )?again", re.IGNORECASE
)


def _states_scope_and_a_usable_recovery(notice: str) -> tuple[bool, bool]:
    return bool(_SCOPE_THIS_TURN.search(notice)), bool(_RECOVERY_ACTIONS.search(notice))


def _tools_module(name: str) -> Any:
    tools_dir = str(_AGENT_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    return importlib.import_module(name)


def _systems_module(filename: str) -> Any:
    """Load a ``systems/*.py`` file by path, without leaving its dir on ``sys.path``.

    ``compile`` + ``exec``, not ``importlib``'s ``exec_module``: the root AGENTS.md (pitfall 13) explains
    that ``exec_module`` can reuse a stale ``.pyc`` whose timestamp and size still match.
    """
    path = _AGENT_ROOT / "systems" / filename
    module = types.ModuleType(f"a23_operative_claims_{path.stem}")
    module.__file__ = str(path)
    saved_path = list(sys.path)
    sys.modules[module.__name__] = module
    try:
        exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    finally:
        sys.path[:] = saved_path
    return module


# ---------------------------------------------------------------------------
# Refusal notices
# ---------------------------------------------------------------------------


def _rendered_notices() -> dict[str, str]:
    return {
        "unproductive": UNPRODUCTIVE_NOTICE.format(name="search", count=UNPRODUCTIVE_LIMIT),
        "repeat": REPEAT_NOTICE.format(name="search", count=REPEAT_LIMIT),
        "call_surface": CALL_SURFACE_NOTICE.format(count=CALL_SURFACE_ERROR_LIMIT, domain_hints=""),
    }


@pytest.mark.parametrize("kind", ["unproductive", "repeat", "call_surface"])
def test_call_limit_notice_says_this_call_was_not_executed(kind: str) -> None:
    notice = _rendered_notices()[kind]
    assert notice.startswith(REFUSAL_PREFIX), "the notice must open with the not-executed marker"
    assert is_refusal_notice(notice)
    lowered = notice.casefold()
    for word in _ABSOLUTES:
        assert word not in lowered, f"{kind} notice asserts an absolute ({word!r}) the code does not enforce"
    assert not _PREDICTS_OUTCOME.search(notice), f"{kind} notice predicts what a call would return"
    scoped, has_recovery = _states_scope_and_a_usable_recovery(notice)
    assert scoped, f"{kind} notice must say how long the refusal lasts"
    assert has_recovery, f"{kind} notice must name something the model can do instead"


@pytest.mark.parametrize(
    ("bad_notice", "why"),
    [
        (REFUSAL_PREFIX + " 本回合内同样的搜索不会有新结果, 请改用别的工具。", "predicts an outcome"),
        (REFUSAL_PREFIX + " 工具 x 再也不可能返回结果, 请告诉用户。", "asserts an absolute"),
        (REFUSAL_PREFIX + " 这一次没有发出。请改用别的工具。", "no scope"),
        (REFUSAL_PREFIX + " 本回合已停止调用这个工具。", "no recovery action"),
        (REFUSAL_PREFIX + " 下一回合这个限制会解除。", "only says when it ends, no action to take"),
        (REFUSAL_PREFIX + " 这一次没有发出, 下一条消息会重新开始。", "only says when it ends, no action to take"),
    ],
)
def test_the_notice_checks_reject_the_wording_they_are_meant_to_catch(bad_notice: str, why: str) -> None:
    """Negative control: the same predicates the real notices pass must fail on these."""
    lowered = bad_notice.casefold()
    scoped, has_recovery = _states_scope_and_a_usable_recovery(bad_notice)
    flagged = (
        any(word in lowered for word in _ABSOLUTES)
        or bool(_PREDICTS_OUTCOME.search(bad_notice))
        or not scoped
        or not has_recovery
    )
    assert flagged, f"a notice that {why} slipped through the checks"


def test_unproductive_refusal_is_per_tool_and_lasts_for_the_turn_and_the_notice_says_so() -> None:
    """Code branch: ``refusal_for`` futility gate. Scope is one tool, one turn."""
    conv = ToolCallConvergence(domain_hints="")
    for i in range(UNPRODUCTIVE_LIMIT):
        conv.record("search", {"q": f"w{i}"}, '{"items": []}')
    first = conv.refusal_for("search", {"q": "fresh"})
    assert first is not None
    # Still refused afterwards (nothing dispatches, so nothing can reset the streak) ...
    assert conv.refusal_for("search", {"q": "another"}) is not None
    # ... but another tool is untouched.
    assert conv.refusal_for("read", {"path": "a.txt"}) is None
    assert _SCOPE_THIS_TURN.search(first), "the notice must scope the refusal to this turn"
    assert "search" in first


def test_repeat_refusal_is_per_arguments_and_the_notice_does_not_declare_the_result_fixed() -> None:
    """Code branch: verbatim-repeat gate. ``REPEAT_LIMIT`` exists because polling can change."""
    conv = ToolCallConvergence(domain_hints="")
    for _ in range(REPEAT_LIMIT):
        conv.record("poll", {"job": "1"}, '{"status": "running"}')
    notice = conv.refusal_for("poll", {"job": "1"})
    assert notice is not None
    assert conv.refusal_for("poll", {"job": "2"}) is None, "other arguments are still allowed"
    assert not _PREDICTS_OUTCOME.search(notice)
    assert _SCOPE_THIS_TURN.search(notice)


def test_call_surface_refusal_blocks_every_later_call_and_the_notice_does_not_invite_a_retry() -> None:
    """Code branch: the turn-level gate refuses *every* call, valid ones included."""
    conv = ToolCallConvergence(domain_hints="")
    for _ in range(CALL_SURFACE_ERROR_LIMIT):
        conv.record("ghost_tool", {}, "Error: Tool 'ghost_tool' not found")
    notice = conv.refusal_for("read", {"path": "a.txt"})
    assert notice is not None, "a perfectly valid call is refused after the limit"
    # A productive result cannot arrive (nothing dispatches), so the gate never lifts this turn.
    assert conv.refusal_for("read", {"path": "b.txt"}) is not None
    scoped, has_recovery = _states_scope_and_a_usable_recovery(notice)
    assert scoped, "the notice must say the block covers the rest of the turn"
    assert has_recovery, "the notice must give a recovery action that works while every call is refused"
    assert not _INVITES_RETRY_NOW.search(notice), (
        "advice to re-check and call again contradicts a gate that refuses every call"
    )


def test_contradictory_retry_advice_is_detected() -> None:
    """Negative control for the check above: a "check, then call again" wording must be flagged."""
    contradictory = "请立刻停止换名或微调参数重试: 重新对照 tools 列表, 确认确切工具名与参数名后再调"
    assert _INVITES_RETRY_NOW.search(contradictory)


# ---------------------------------------------------------------------------
# Request-size floor
# ---------------------------------------------------------------------------


def _history(rows: int) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = [{"role": "system", "content": "You are an agent."}]
    for i in range(rows):
        history.append({"role": "user", "content": f"q{i} " + "问" * 2000})
        history.append({"role": "assistant", "content": f"a{i} " + "答" * 2000})
    return history


def test_floor_exceeded_is_reported_not_hidden() -> None:
    records: list[tuple[str, str]] = []
    sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    try:
        result = RequestAssembler(max_context_tokens=100).build(
            _history(3),
            [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}],
            {"routing": {"session_id": "s1"}},
        )
    finally:
        logger.remove(sink)

    assert result.within_budget is False
    assert result.reason == "floor_exceeds"
    assert result.over_budget_chars > 0
    assert result.body["messages"], "the request is still sent, so the body is still built"
    errors = [message for level, message in records if level == "ERROR"]
    assert errors, "an over-budget request that is sent anyway must be logged at ERROR"
    assert "budget" in errors[0].casefold()


def test_budget_docs_name_the_floor_exception() -> None:
    """The budget is *enforced by elision*, and elision has a floor it cannot go under.

    Text that promises the request "cannot be sent" or "always fits" has to carry the
    exception, or the reader (model or maintainer) believes a guarantee the code
    deliberately does not make. The behaviour itself is pinned by
    ``test_floor_exceeded_is_reported_not_hidden``.
    """
    module_doc = request_assembly.__doc__ or ""
    assert "floor_exceeds" in module_doc


# ---------------------------------------------------------------------------
# Timeout with partial output
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs a bash executable")
async def test_timeout_returns_partial_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    bash_tool = _tools_module("bash")
    result = await bash_tool.bash("printf a; sleep 5", timeout_seconds=1)
    assert "a" in result
    assert "timed out" in result.casefold()

    # The command text is echoed in the timeout line, so "a" alone cannot tell the partial output
    # from the echo. A marker the shell computes appears only if the process output is returned.
    computed = await bash_tool.bash("printf '%s' $((40 + 2)); sleep 5", timeout_seconds=1)
    assert "timed out" in computed.casefold()
    assert "42" in computed, "the output produced before the limit was dropped"


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="POSIX process groups")
async def test_timeout_on_posix_also_stops_what_the_command_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The docstring says POSIX signals the whole process group; a background child must not survive.

    Signalling only the direct child would leave the background ``sleep`` running and holding
    the pipes, which is the case the group signal exists for.
    """
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    result = await _tools_module("bash").bash("sleep 30 & echo CHILD=$!; wait", timeout_seconds=1)
    assert "timed out" in result.casefold()
    found = re.search(r"CHILD=(\d+)", result)
    assert found is not None, result
    child = int(found.group(1))

    with anyio.move_on_after(5):
        while True:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            await anyio.sleep(0.05)
    pytest.fail(f"background child {child} outlived the timeout")


# ---------------------------------------------------------------------------
# Schedules belong to the workspace; triggers to the agent package
# ---------------------------------------------------------------------------


def test_schedules_follow_the_workspace_and_triggers_follow_the_agent(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    agent = tmp_path / "agent"
    workspace.mkdir()
    agent.mkdir()
    schedule_manage = _tools_module("schedule_manage")
    trigger_manage = _tools_module("trigger_manage")
    with path_scope(workspace=str(workspace), agent=str(agent)):
        schedules_dir = Path(str(schedule_manage._schedules_dir()))
        triggers_dir = Path(str(trigger_manage._triggers_dir()))
    assert schedules_dir == workspace / "schedules"
    assert triggers_dir == agent / "triggers"


# ---------------------------------------------------------------------------
# Outbound send refusal
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_send_refusal_does_not_blame_the_location_of_a_path_that_is_inside(tmp_path: Path) -> None:
    """A missing file inside the workspace is refused too, but not for being outside it."""
    gate = OutboundSendGate(tmp_path)
    text = await gate.feed(f"see [SEND:{tmp_path / 'missing.txt'}]")
    text += await gate.flush()
    assert "not sent" in text.casefold()
    assert "outside" not in text.casefold()


# ---------------------------------------------------------------------------
# Generated OpenAPI
# ---------------------------------------------------------------------------


def _status_codes_returned(handler: ast.AsyncFunctionDef) -> set[int]:
    codes: set[int] = set()
    for node in ast.walk(handler):
        if isinstance(node, ast.keyword) and node.arg == "status" and isinstance(node.value, ast.Constant):
            value = node.value.value
            if isinstance(value, int) and value >= 300:
                codes.add(value)
    return codes


def _route_table() -> list[tuple[str, str, set[int]]]:
    """(METHOD, path, error statuses its handler can return), read from handler source."""
    table: list[tuple[str, str, set[int]]] = []
    for module in (gateway_server, desktop_routes):
        source = inspect.getsource(module)
        handlers = {n.name: n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.AsyncFunctionDef)}
        for found in re.finditer(r'add_(get|post|delete|put|patch)\(\s*"([^"]+)",\s*(\w+)', source):
            method, path, handler_name = found.groups()
            if handler_name in handlers:
                table.append((method, path, _status_codes_returned(handlers[handler_name])))
    return table


def test_openapi_describes_actual_responses() -> None:
    spec = build_openapi_spec(desktop=True)

    # The key never goes back out; only its configuration status does.
    ai_info = spec["components"]["schemas"]["AiInfo"]["properties"]
    assert "api_key_configured" in ai_info
    assert "api_key" not in ai_info

    # Every error status a documented route's handler can return is documented for it.
    undocumented: list[str] = []
    for method, path, returned in _route_table():
        operation = spec["paths"].get(path, {}).get(method)
        if operation is None:
            continue  # route not described at all; a different gap from the one checked here
        documented = {int(code) for code in operation["responses"] if code.isdigit()}
        for code in sorted(returned - documented):
            undocumented.append(f"{method.upper()} {path} returns {code}")
    assert not undocumented, undocumented

    # /defaults returns the UI language alongside the paths.
    assert "language" in spec["components"]["schemas"]["GatewayDefaults"]["properties"]


def _workspace_file_answers_409_for_a_changed_upload() -> bool:
    """Whether the handler has the digest-mismatch branch: it calls ``verify_upload_bytes`` and
    answers 409 for a ``"changed"`` verdict. Read from the handler source, so it reflects the code
    whatever the spec says."""
    source = inspect.getsource(desktop_routes._read_workspace_file)
    return "verify_upload_bytes" in source and "409" in source


def test_openapi_workspace_file_documents_the_upload_conflict_once_it_exists() -> None:
    """Skip only while neither the 409 behaviour nor the spec path exists.

    Once either appears, the spec must describe ``GET /workspace/file`` and list the 409. A route that
    answers 409 but is undocumented, or a documented route that lost its 409, both fail here.
    """
    spec = build_openapi_spec(desktop=True)
    path_item = spec["paths"].get("/workspace/file")
    behaviour = _workspace_file_answers_409_for_a_changed_upload()
    if path_item is None and not behaviour:
        pytest.skip("neither the 409 branch nor a /workspace/file spec entry exists")
    assert path_item is not None, (
        "the handler answers 409 for a changed upload but the spec does not describe the route"
    )
    assert "get" in path_item, "the spec describes /workspace/file without its GET operation"
    assert "409" in path_item["get"]["responses"], "the spec's GET /workspace/file does not list the 409"


# ---------------------------------------------------------------------------
# The per-turn runtime line
# ---------------------------------------------------------------------------


def _runtime_line(turn_context: str) -> str | None:
    return next((line for line in turn_context.splitlines() if line.startswith("Runtime:")), None)


@pytest.mark.anyio
async def test_the_runtime_model_value_is_a_process_wide_display_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Wired path: ``turn_context_builder`` is what reaches the model each turn, and its ``model=`` value
    comes from the ``HAITUN_MODEL`` environment variable of the process, not from the Session's backend.

    So with the variable set every session in the process shows the same label whatever model it talks to;
    unset, there is no ``model=`` at all.
    """
    system_module = _systems_module("system.py")
    kwargs = {"workspace_raw": str(tmp_path), "agent_raw": str(tmp_path)}

    monkeypatch.setenv("HAITUN_MODEL", "display-label-x")
    with_label = _runtime_line(await system_module.turn_context_builder(None, **kwargs))
    assert with_label is not None and "model=display-label-x" in with_label

    monkeypatch.delenv("HAITUN_MODEL", raising=False)
    without_label = _runtime_line(await system_module.turn_context_builder(None, **kwargs))
    assert without_label is not None and "model=" not in without_label


@pytest.mark.anyio
async def test_the_turn_context_does_not_send_the_hostname(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Privacy: the per-turn context goes to the model, so it must not carry the machine name.

    This pins failure shape "``Runtime:`` line includes ``host=<platform.node()>``"; os, arch and shell stay.
    """
    system_module = _systems_module("system.py")
    kwargs = {"workspace_raw": str(tmp_path), "agent_raw": str(tmp_path)}
    sentinel = "sentinel-host-9f3a"
    monkeypatch.setattr(system_module.platform, "node", lambda: sentinel)
    monkeypatch.setenv("SHELL", "/bin/zsh")

    turn_context = await system_module.turn_context_builder(None, **kwargs)
    runtime = _runtime_line(turn_context)

    assert runtime is not None
    assert "host=" not in runtime
    assert sentinel not in turn_context
    assert "os=" in runtime and "shell=zsh" in runtime


# ---------------------------------------------------------------------------
# Method: invalid output and retry
# ---------------------------------------------------------------------------


def _run_method_module() -> Any:
    # ``run_method`` puts the tools dir and the Method skill dir on ``sys.path`` at import time;
    # put it back so the import does not shadow names for the rest of the run.
    saved = list(sys.path)
    try:
        return importlib.import_module("run_method")
    finally:
        sys.path[:] = saved


class _Dispatch:
    def __init__(self, iteration_index: int | None) -> None:
        self.iteration_index = iteration_index
        self.loop_id = None
        self.invocation_id = "inv"


class _Invocation:
    def __init__(self, iteration_index: int | None, output_ids: tuple[str, ...] = ("out",)) -> None:
        self.dispatch = _Dispatch(iteration_index)
        self.output_ids = output_ids
        self.binding_name = "prog"
        self.terminal = False


def test_program_failure_is_a_value_outside_foreach_and_a_retryable_error_inside_it() -> None:
    """The code behind "a launched Program is never retried" and its exception."""
    run_method = _run_method_module()
    execution = importlib.import_module("method.method_execution")
    kwargs = {"phase": "output_format", "kind": "invalid_output_contract", "message": "bad", "attempts": []}

    outside = run_method._program_error_outputs(_Invocation(None), **kwargs)
    assert set(outside) == {"out"}, "outside foreach the failure is published as an error-valued Artifact"

    with pytest.raises(RuntimeError) as raised:
        run_method._program_error_outputs(_Invocation(0), **kwargs)
    assert execution._is_ordinary_step_error(raised.value), "inside foreach the Step's max_attempts retries it"


def test_program_failure_with_no_declared_output_raises_even_outside_foreach() -> None:
    """The third case the docs have to state: nothing can carry the error value, so it raises."""
    run_method = _run_method_module()
    execution = importlib.import_module("method.method_execution")
    kwargs = {"phase": "execution", "kind": "nonzero_exit", "message": "boom", "attempts": []}

    with pytest.raises(RuntimeError) as raised:
        run_method._program_error_outputs(_Invocation(None, output_ids=()), **kwargs)
    assert execution._is_ordinary_step_error(raised.value), "a raised failure can enter the Step retry"


def test_json_repair_accepts_only_trailing_commas() -> None:
    run_method = _run_method_module()
    repair = run_method._parse_agent_step_result_with_json_repair

    repaired, count, _form = repair('{"a": 1,}', step_id="s", output_ids=("a",))
    assert repaired == {"a": 1} and count == 1

    # Valid JSON with nothing to repair is not this function's job either: it is only reached after
    # strict parsing failed, and answering "repaired" for it would hide a different failure.
    for not_a_trailing_comma in ('{"a": 1}', "{'a': 1}", '{"a": 1', '{"a": 1} trailing words'):
        with pytest.raises(ValueError):
            repair(not_a_trailing_comma, step_id="s", output_ids=("a",))


# ---------------------------------------------------------------------------
# Defaults quoted in API text
# ---------------------------------------------------------------------------


def test_openapi_token_default_matches_the_code_default() -> None:
    spec = build_openapi_spec(desktop=False)
    description = spec["components"]["schemas"]["AiCreateRequest"]["properties"]["max_context_tokens"]["description"]
    assert str(DEFAULT_MAX_CONTEXT_TOKENS) in description
