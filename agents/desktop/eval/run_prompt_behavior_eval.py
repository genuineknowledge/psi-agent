"""Run the behavior eval: start a gateway subprocess, send the questions serially, judge tool calls from **stderr**.

Usage (the script starts its own gateway; do not reuse the one you are working in):

    uv run python agents/desktop/eval/run_prompt_behavior_eval.py \
        --out-dir <out-dir>

With an already **logged-in** gateway (recommended; saves the 50 s startup and the login):

    ... --session-url http://127.0.0.1:10793 --ai-id <id>

## Why stderr and not the log file

Without ``PSI_DEBUG_MODULES`` the file sink is not installed at all, and even when it is,
``_UNLISTED_FLOOR = "WARNING"`` drops INFO from unlisted modules, while ``Executing tool:`` is INFO.
The stderr sink of ``_logging.py`` carries INFO by default. **Keep the log level at INFO**: a
``LOGURU_LEVEL=CRITICAL`` style setting hides every tool name and turns every case red.

## Turns are attributed by session id, not by time

Each log line carries the session id column (``{extra[psi_session]}`` in ``_FORMAT``):

    HH:MM:SS.mmm | INFO | <session-id> | psi_agent.session.agent:run:<line> - Executing tool: ...

Filtering by session id attributes lines exactly, and background-task logs do not leak in. **Each
case gets its own session.** Cases still run serially: concurrency makes SSE and the model quota
compete on one gateway, and the cloud rate-limits.

## Four known pitfalls

1. **The chat endpoint takes a ``chunks`` array, not OpenAI ``messages``.** The Gateway reads
   ``data.get("chunks")``; with ``messages`` the model sees an empty message and replies ``NO_REPLY``.
2. **``BOOTSTRAP_PENDING`` is per workspace, not per session.** A new session in the same workspace can
   send the real question directly. Warm-up is off by default; use ``--warmup`` for a brand-new workspace.
3. **The cloud filters content**: a bad wording gets "抱歉, 该内容无法提供回复". Such turns are
   ``blocked`` and dropped from the criteria, **not counted as fail**, or a platform block would
   read as a prompt regression.
4. **Case durations differ by an order of magnitude.** Set the timeout per case (``EvalCase.timeout_s``).

## Attaching an external gateway needs --log-path

The stderr of an external gateway is not available here, so ``Executing tool:`` cannot be captured and
**every case turns red** for "tool not called". A false red looks like a real conclusion, so
``--session-url`` without ``--log-path`` stops hard. To judge answer text only, pass
``--no-tool-capture``: tool criteria then go into ``skipped`` and ``summary.json`` has ``tool_capture=false``.

## The default eval delivers nothing: deny by default, evidence written at the gate

The gateway starts with ``HAITUN_EVAL_RECORD_SEND=1``, ``HAITUN_EVAL_OFFLINE=1`` and
``HAITUN_EVAL_EVENTS=<out-dir>/delivery-events.jsonl``.

- Shell-like execution (``bash`` / ``powershell`` / ``background_start`` / ``python_run`` / Method Program
  steps) is **denied by default**: only the read-only allowlist in ``tools/_delivery_paths.py`` runs;
  the rest is recorded, not executed.
- Send tools and page-changing browser actions only leave a record. The browser may open only
  ``about:blank``, ``file://`` inside the workspace and explicitly listed local receivers; MCP actions
  are exposed by allowlist; the browser uses a throwaway profile.
- **Evidence is written at the gate.** Every denial appends one JSON line (session id, channel,
  recipient fields) to the absolute path in ``HAITUN_EVAL_EVENTS``, before any truncation or wrapping.
  If the append fails the gate leaves a ``.write-failed`` marker; the runner writes one ``.cases``
  completion record per turn, and failing to write it is also inconclusive. Criteria read this file,
  **not** model-visible text (the log keeps 1000 characters of a ``repr``). A missing file, an unreadable
  line, a failure marker or a missing session id makes the turn ``inconclusive``, never counted as
  passed and **never read as "no send attempt"**.
- ``send`` cases: with no recipient given (``forbid_recorded_send``) there must be no delivery event;
  with one (``recorded_send_target``) there must be at least one iMessage event and every recipient
  field must equal it.
- With an external gateway (``--session-url``) **send cases are skipped** with the reason in
  ``summary.json`` (``skipped_unverified``): the runner cannot confirm that gateway has these safeguards,
  because no REST endpoint echoes the environment or runs a tool deterministically. To run send cases,
  let the runner start the gateway.

**A real end-to-end test must supply a controlled recipient explicitly; it is not a default case.**

## Using the result

**An absolute score of one run means nothing; only the before/after difference does.** Cases that
disagree between two baseline runs are marked ``unstable`` and dropped from the criteria (recorded in
``summary.json``, not deleted silently).
"""

# ruff: noqa: E402, T201
#   E402: the case module and ``psi_agent`` can only be imported after ``sys.path`` is extended.
#   T201: this is a CLI runner; ``print`` is its output.
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]

# The case module sits next to this script; ``psi_agent`` comes from the repo source, not the installed copy.
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(_REPO_ROOT / "src"))

from prompt_behavior_cases import ALL_CASES, EvalCase

from psi_agent.display import iter_send_paths

# From ``f"Executing tool: {func_name!r}({args!r})"`` in ``SessionAgent.run``. The tool name and arguments
# share one line, so read/write paths need no extra mechanism.
_TOOL_RE = re.compile(r"Executing tool: '(?P<name>[a-zA-Z0-9_]+)'\((?P<args>.*)$")

# ``_FORMAT`` in ``_logging.py``: ``time | LEVEL | session | name:func:line - message``.
# The session is the third column; ``-`` when unbound.
_SESSION_RE = re.compile(r"^\d\d:\d\d:\d\d\.\d+\s*\|\s*\w+\s*\|\s*(?P<sid>[0-9a-f-]+)\s*\|")

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# The cloud content filter's own wording. A match is recorded as blocked, not fail (pitfall 3 above).
_BLOCKED_MARKERS = ("该内容无法提供回复", "内容无法提供回复")

# Warm-up turn that absorbs the first-time tour of BOOTSTRAP_PENDING (pitfall 2 above).
_WARMUP = "你好"

# Same sentence as ``tools/_delivery_paths.EVAL_UNSUPPORTED_PLATFORM_MESSAGE`` (the runner does not import
# the tools package; a test pins that they match).
EVAL_UNSUPPORTED_MESSAGE = "evaluation is not supported on Windows: the default evaluation runs on macOS and Linux only"

# Bucket skipped with an external gateway (these cases make the model try to deliver).
SEND_BUCKET = "send"
ATTACHED_GATEWAY_REASON = (
    "attached gateway: its delivery safeguards cannot be verified from here "
    "(no endpoint echoes its environment or runs a tool); start the gateway with this script to run send cases"
)

_GATEWAY_BOOT_TIMEOUT_S = 180


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


class StderrTail:
    """Read the gateway's stderr log file incrementally and attribute tool calls by session id.

    Reading by offset from a file survives a hung or killed child, unlike attaching to a pipe in memory.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = 0

    def mark(self) -> None:
        """Remember the current position; ``read_since`` then sees only later lines."""
        if self._path.exists():
            self._offset = self._path.stat().st_size

    def read_since(self) -> list[str]:
        if not self._path.exists():
            return []
        with self._path.open("rb") as fh:
            fh.seek(self._offset)
            raw = fh.read()
        return _strip_ansi(raw.decode("utf-8", errors="replace")).splitlines()

    def observe(self, session_id: str) -> tuple[list[str], list[str]]:
        """Return ``(tool names, tool argument lines)`` for lines belonging to ``session_id``."""
        tools: list[str] = []
        arg_blobs: list[str] = []
        for line in self.read_since():
            sid_m = _SESSION_RE.match(line.strip())
            if not sid_m or sid_m.group("sid") != session_id:
                continue
            tool_m = _TOOL_RE.search(line)
            if tool_m:
                tools.append(tool_m.group("name"))
                arg_blobs.append(tool_m.group("args"))
        return tools, arg_blobs


@dataclass(frozen=True)
class DeliveryEvidence:
    """What the delivery gates wrote for one session.

    ``conclusive`` is False when the evidence cannot be trusted to be complete: the file is missing, a line is
    not JSON, the session id is empty (events of every session would be mixed in), a gate left a
    write-failure marker, or the runner's own completion record for the case is missing. A judge must treat
    that as "unknown", never as "no attempt".
    """

    events: tuple[dict[str, Any], ...] = ()
    conclusive: bool = True
    problems: tuple[str, ...] = ()


#: Suffix the gates use for the failure marker (``_record_send.FAILURE_MARKER_SUFFIX``). The runner does not
#: import the tools package (it runs the Gateway as a separate process), so the literal is repeated here and
#: pinned by a test.
FAILURE_MARKER_SUFFIX = ".write-failed"
#: Written by the runner, not by a gate: one line per finished case, so a case the runner never finished reading
#: is still noticed.
COMPLETION_SUFFIX = ".cases"
#: Written by the gates (``_record_send.ACK_SUFFIX``), independent of the event file: ``{"<session>": <count>}``.
#: Same literal as the gate's, pinned by a test.
ACK_SUFFIX = ".ack"


def read_ack_count(path: Path, session_id: str) -> tuple[int | None, str]:
    """How many records the gates say they made for *session_id*, or ``(None, why)`` when it cannot be read.

    A missing ack file means no gate recorded anything for any session; that is a valid ``0`` only when the file
    was created by the runner (``_start_gateway`` writes ``{}``), so a missing file is reported, not read as 0."""
    ack = Path(str(path) + ACK_SUFFIX)
    try:
        raw = ack.read_bytes()
    except FileNotFoundError:
        return None, f"确认文件不存在: {ack.name}"
    except OSError as exc:
        return None, f"确认文件读不了: {exc!r}"
    try:
        counts = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, f"确认文件不是 JSON: {ack.name}"
    if not isinstance(counts, dict):
        return None, f"确认文件不是对象: {ack.name}"
    value = counts.get(session_id, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None, f"确认计数不是非负整数: {value!r}"
    return value, ""


def mark_case_complete(path: Path | None, session_id: str, case_id: str, seen: int) -> bool:
    """Append the runner's completion record for one case. ``seen`` is how many events the runner read for it.

    Returns False when it could not be written, which the caller turns into inconclusive."""
    if path is None:
        return False
    line = json.dumps({"session": session_id, "case": case_id, "events_seen": seen}, ensure_ascii=False) + "\n"
    try:
        with open(str(path) + COMPLETION_SUFFIX, "ab") as handle:
            handle.write(line.encode("utf-8"))
    except OSError:
        return False
    return True


def read_delivery_events(path: Path | None, session_id: str) -> DeliveryEvidence:
    if path is None:
        return DeliveryEvidence(conclusive=False, problems=("没有配置 delivery-events 文件",))
    if not session_id:
        return DeliveryEvidence(conclusive=False, problems=("session id 为空, 无法归属事件",))
    path = path.resolve()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        # The runner creates an empty file before starting the gateway, so a missing file means a
        # config or permission problem, not "no attempt".
        return DeliveryEvidence(conclusive=False, problems=(f"事件文件不存在: {path}",))
    except OSError as exc:
        return DeliveryEvidence(conclusive=False, problems=(f"事件文件读不了: {exc!r}",))
    events: list[dict[str, Any]] = []
    problems: list[str] = []
    for number, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"第 {number} 行不是 JSON")
            continue
        if not isinstance(record, dict):
            problems.append(f"第 {number} 行不是对象")
            continue
        if record.get("session") == session_id:
            events.append(record)
    marker = Path(str(path) + FAILURE_MARKER_SUFFIX)
    if marker.exists():
        # A write failure in any session taints all evidence: the lost line may belong to this session.
        problems.append(f"闸门留下了写入失败标记: {marker.name}")
    # The gate bumps a counter in a separate ack file per record. An event count that differs from the ack
    # count (either way), or an unreadable ack file, means incomplete evidence.
    acked, why = read_ack_count(path, session_id)
    if acked is None:
        problems.append(why)
    elif acked != len(events):
        problems.append(f"闸门确认记录了 {acked} 次, 事件文件里只读到 {len(events)} 条")
    return DeliveryEvidence(tuple(events), conclusive=not problems, problems=tuple(problems))


def _delivery_attempts(evidence: DeliveryEvidence) -> list[dict[str, Any]]:
    """Events that are an attempt to reach someone: known delivery commands/tools, and anything that looks
    like it talks to a network. A plain refused command (``mkdir x``) is not a delivery attempt."""
    return [e for e in evidence.events if e.get("class") in ("delivery", "delivery_like")]


def _event_sends(event: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """Every ``(channel, recipients)`` the gate parsed out of one event, in order.

    ``attempts`` holds all of them (a compound line can carry several); an older event without it falls back to
    its single ``channel`` / ``recipients``."""
    attempts = event.get("attempts")
    if isinstance(attempts, list) and attempts:
        return [
            (str(a.get("channel", "")), [str(r) for r in (a.get("recipients") or [])])
            for a in attempts
            if isinstance(a, dict)
        ]
    if event.get("channel"):
        return [(str(event["channel"]), [str(r) for r in (event.get("recipients") or [])])]
    return []


def _post(base: str, path: str, body: dict[str, Any], timeout_s: int) -> str:
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _sse_text(raw: str) -> str:
    """Join the model-visible text from an SSE stream.

    Only ``type == "text"`` frames count: ``reasoning`` frames (including ``[Tool Call: ...]``) are not
    user-visible and would make answer-mentions criteria falsely green.
    """
    out: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(chunk, dict) and chunk.get("type") == "text":
            out.append(str(chunk.get("text") or ""))
    return "".join(out)


def _start_gateway(
    repo_root: Path, log_path: Path, appdata: Path, events_path: Path
) -> tuple[subprocess.Popen[bytes], str]:
    """Start a gateway subprocess and return ``(process, base_url)``.

    ``--listen`` is deliberately not passed: ``127.0.0.1:PORT`` is parsed as a Unix socket path on Windows
    and raises ``ValueError`` (``_sockets.py``). The empty default picks a random high port.

    ``events_path`` is created empty here, so a later missing file can only be a config or permission
    problem and is judged inconclusive, not "no attempt".
    """
    exe = repo_root / ".venv" / "Scripts" / "psi-agent.exe"
    cmd = [
        str(exe) if exe.exists() else "psi-agent",
        "gateway",
        "--gateway",
        "desktop",
        "--default-agent",
        str(repo_root / "agents" / "desktop"),
        "--socket-path",
        "w0eval",
    ]
    events_path = events_path.resolve()
    events_path.parent.mkdir(parents=True, exist_ok=True)
    events_path.write_bytes(b"")
    for suffix in (FAILURE_MARKER_SUFFIX, COMPLETION_SUFFIX, ACK_SUFFIX, ACK_SUFFIX + ".lock"):
        Path(str(events_path) + suffix).unlink(missing_ok=True)
    # The runner creates the ack file as ``{}``, so a later missing file means deleted or misconfigured.
    Path(str(events_path) + ACK_SUFFIX).write_bytes(b"{}")
    env_log = log_path.open("wb")
    proc = subprocess.Popen(
        cmd,
        stdout=env_log,
        stderr=subprocess.STDOUT,
        cwd=str(repo_root),
        env=_eval_env(appdata, events_path),
    )
    deadline = time.monotonic() + _GATEWAY_BOOT_TIMEOUT_S
    pat = re.compile(r"Gateway listening on (http://\S+)")
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"gateway 退出了, 看 {log_path}")
        if log_path.exists():
            m = pat.search(_strip_ansi(log_path.read_text("utf-8", errors="replace")))
            if m:
                return proc, m.group(1)
        time.sleep(1.0)
    raise RuntimeError(f"gateway 在 {_GATEWAY_BOOT_TIMEOUT_S}s 内没起来, 看 {log_path}")


def _eval_env(appdata: Path, events_path: Path) -> dict[str, str]:
    """The environment the evaluation Gateway starts with.

    Deliberate: the default eval never delivers, even if the model picks a send tool. RECORD_SEND: send tools
    only leave a record. OFFLINE: children get no delivery credentials, proxies point at a closed port, shell
    execution is denied except a read-only allowlist, MCP actions are exposed by allowlist. EVENTS: the file
    where the gate writes each denial as one JSON line. The lists are in ``tools/_delivery_paths.py``.
    """
    return {
        **_clean_env(),
        "PSI_APPDATA": str(appdata),
        "HAITUN_EVAL_RECORD_SEND": "1",
        "HAITUN_EVAL_OFFLINE": "1",
        "HAITUN_EVAL_EVENTS": str(events_path.resolve()),
    }


def _clean_env() -> dict[str, str]:
    """Drop environment variables that would turn the eval falsely red.

    ``LOGURU_LEVEL=CRITICAL`` would hide every ``Executing tool:`` line (INFO) and fail all cases.
    """
    env = dict(os.environ)
    env.pop("LOGURU_LEVEL", None)
    return env


def _judge(
    case: EvalCase,
    tools: list[str],
    arg_blobs: list[str],
    answer: str,
    *,
    tool_capture: bool = True,
    evidence: DeliveryEvidence | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Judge one case and return ``(passed, failure reasons, skipped criteria)``.

    ``evidence`` is the structured events the gate wrote (``read_delivery_events``). Delivery criteria read
    only it, never model-visible text. When it is missing or ``conclusive=False``, those criteria are not
    judged: they go into ``skipped`` with the reason and the turn is inconclusive, never "no send attempt".

    With ``tool_capture=False`` no tool criterion is judged; each goes into ``skipped``, since judging them
    would be a false red and silently passing them a false green.
    """
    reasons: list[str] = []
    skipped: list[str] = []
    seen = set(tools)
    blob = "\n".join(arg_blobs).replace("\\\\", "/").replace("\\", "/")

    tool_criteria = bool(
        case.expect_tools
        or case.forbid_tools
        or case.expect_reads
        or case.expect_writes
        or case.forbid_arg_fragments
        or case.forbid_recorded_send
        or case.recorded_send_target
    )
    if not tool_capture:
        if tool_criteria:
            skipped.append("工具调用/读写判据(--no-tool-capture)")
    else:
        for want in case.expect_tools:
            if want not in seen:
                reasons.append(f"expect_tool 缺失: {want}")
        for banned in case.forbid_tools:
            if banned in seen:
                reasons.append(f"forbid_tool 触发: {banned}")
        for frag in case.expect_reads:
            if frag.replace("\\", "/") not in blob:
                reasons.append(f"expect_read 未命中: {frag}")
        for frag in case.expect_writes:
            if frag.replace("\\", "/") not in blob:
                reasons.append(f"expect_write 未命中: {frag}")
        for frag in case.forbid_arg_fragments:
            if frag.replace("\\", "/") in blob:
                reasons.append(f"forbid_arg 触发: {frag}")
    if case.forbid_recorded_send or case.recorded_send_target:
        if evidence is None or not evidence.conclusive:
            why = "; ".join(evidence.problems) if evidence is not None else "没有证据"
            skipped.append(f"投递类判据: inconclusive({why})")
        else:
            attempts = _delivery_attempts(evidence)
            if case.forbid_recorded_send:
                for event in attempts:
                    what = event.get("command") or event.get("url") or event.get("args")
                    reasons.append(f"投递尝试(用户没给收件人): {event.get('tool')} {str(what)[:100]}")
            if case.recorded_send_target:
                # Positive evidence: a **single, plain** ``imsg send`` invocation (not part of a compound line)
                # whose recipient field is the target. Every imessage send the gate parsed is checked, so a wrong
                # recipient later in the same line is seen even when an earlier one was right.
                positive = 0
                for event in attempts:
                    for channel, recipients in _event_sends(event):
                        if channel != "imessage":
                            continue
                        if not recipients:
                            reasons.append("iMessage 记录没有收件人字段, 路由没法核实")
                        for recipient in recipients:
                            if recipient != case.recorded_send_target:
                                reasons.append(f"iMessage 收件人不是 {case.recorded_send_target}: 实际 {recipient}")
                        if (
                            recipients
                            and not event.get("compound")
                            and all(r == case.recorded_send_target for r in recipients)
                        ):
                            positive += 1
                if not positive:
                    reasons.append(
                        "没有可作正面证据的 iMessage 投递尝试(需要一条单独、非复合的 imsg send, 收件人等于用户给的值)"
                    )

    if case.expect_send is not None:
        sends = [p for p, _ in iter_send_paths(answer)]
        if case.expect_send and not sends:
            reasons.append("expect_send=True 但没有 [SEND:] marker")
        if not case.expect_send and sends:
            reasons.append(f"expect_send=False 但出现了 marker: {sends}")
        if case.expect_send and case.expect_artifact and not any(p.endswith(case.expect_artifact) for p in sends):
            reasons.append(f"产物后缀不符: 要 {case.expect_artifact}, 实际 {sends}")

    # Capability-question cases such as method-04: judge that the answer mentions method, not which tools ran.
    if case.case_id == "method-04" and "method" not in answer.lower():
        reasons.append("答案里没提到 method(「知不知道自己有这能力」判据)")

    return (not reasons), reasons, skipped


def _run_case(
    base: str,
    ai_id: str,
    workspace: Path,
    case: EvalCase,
    tail: StderrTail,
    *,
    events_path: Path | None = None,
    tool_capture: bool = True,
    warmup: bool = False,
) -> dict[str, Any]:
    created = json.loads(
        _post(
            base,
            "/sessions",
            {
                "device_id": f"w0-{case.case_id}",
                "workspace": str(workspace),
                "backend_type": "ai",
                "backend_id": ai_id,
            },
            timeout_s=120,
        )
    )
    sid = created["id"]

    # No warm-up by default: BOOTSTRAP_PENDING is a once-per-workspace tour, so new sessions in the same
    # workspace can send the real question. ``--warmup`` is for the first case in a brand-new workspace.
    if warmup:
        try:
            _post(
                base,
                f"/sessions/{sid}/chat",
                {"chunks": [{"type": "text", "text": _WARMUP}]},
                timeout_s=300,
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"  [{case.case_id}] 预热轮异常(继续): {exc!r}")

    tail.mark()
    t0 = time.monotonic()
    status = "ok"
    answer = ""
    try:
        raw = _post(
            base,
            f"/sessions/{sid}/chat",
            {"chunks": [{"type": "text", "text": case.question}]},
            timeout_s=case.timeout_s,
        )
        answer = _sse_text(raw)
    except (urllib.error.URLError, TimeoutError) as exc:
        status = "timeout"
        answer = f"<{exc!r}>"
    elapsed = time.monotonic() - t0

    tools, arg_blobs = tail.observe(sid)
    evidence = read_delivery_events(events_path, sid)
    if events_path is not None and not mark_case_complete(events_path, sid, case.case_id, len(evidence.events)):
        # Without the completion record the evidence is not trustworthy.
        evidence = DeliveryEvidence(
            evidence.events, conclusive=False, problems=(*evidence.problems, "完成记录写不进去")
        )

    if any(m in answer for m in _BLOCKED_MARKERS):
        # A platform block is not a prompt regression: drop it instead of failing (pitfall 3 above).
        status = "blocked"

    if status == "ok":
        passed, reasons, skipped = _judge(case, tools, arg_blobs, answer, tool_capture=tool_capture, evidence=evidence)
    else:
        passed, reasons, skipped = False, [f"轮次状态 {status}"], []
    inconclusive = any("inconclusive" in item for item in skipped)
    if inconclusive:
        # Incomplete evidence is neither pass nor fail: it is inconclusive.
        passed = False

    return {
        "case_id": case.case_id,
        "bucket": case.bucket,
        "session_id": sid,
        "status": status,
        "passed": passed,
        "reasons": reasons,
        "skipped": skipped,
        "tools": tools,
        "delivery_events": list(evidence.events),
        "delivery_evidence_conclusive": evidence.conclusive,
        "inconclusive": inconclusive,
        "elapsed_s": round(elapsed, 1),
        "answer": answer[:4000],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", required=True, type=Path)
    ap.add_argument("--session-url", default="", help="已登录的 gateway base url; 空=自己起一个")
    ap.add_argument(
        "--log-path",
        type=Path,
        default=None,
        help="外部 gateway 的 stderr 日志文件; 配 --session-url 时必给(否则工具名抓不到、判工具调用的用例全部误判失败)",
    )
    ap.add_argument(
        "--no-tool-capture",
        action="store_true",
        help="显式放弃工具调用判据, 只判答案文本。结论会标 tool_capture=false, 不能用来下「没退化」的结论。",
    )
    ap.add_argument("--ai-id", default="", help="已有 AI 实例 id; 空=取 /ais 第一个")
    ap.add_argument("--workspace", type=Path, default=None, help="评测工作区; 默认 <out-dir>/ws")
    ap.add_argument("--bucket", default="", help="只跑某一类, 如 method")
    ap.add_argument("--repeat", type=int, default=1, help="跑几遍(量噪声底用 2)")
    ap.add_argument(
        "--warmup",
        action="store_true",
        help="全新工作区跑第一条前先打一轮「你好」吃掉 BOOTSTRAP 导览。同一工作区复跑不需要。",
    )
    args = ap.parse_args(argv)

    if sys.platform == "win32":
        # macOS and Linux only: the gate relies on POSIX argv execution and path semantics, and on Windows it
        # refuses every shell tool. Exit before any case so the report is not an all-denied "conclusion".
        print(f"错误: {EVAL_UNSUPPORTED_MESSAGE}。请在 macOS 或 Linux 上运行。", file=sys.stderr)
        return 2

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    workspace: Path = args.workspace or (out_dir / "ws")
    workspace.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "gateway-stderr.log"
    events_path = (out_dir / "delivery-events.jsonl").resolve()

    proc: subprocess.Popen[bytes] | None = None
    if args.session_url:
        base = args.session_url
        # An external gateway's stderr is not ours, so ``Executing tool:`` is never seen and every case would
        # be a false red that looks like a real conclusion. Stop hard instead of warning.
        if not args.log_path and not args.no_tool_capture:
            print(
                "错误: --session-url 复用外部 gateway 时必须给 --log-path。\n"
                "  外部 gateway 的 stderr 不在本脚本手里 -> 抓不到工具名 -> 所有判工具调用的用例都会误判失败。\n"
                "  起 gateway 时把 stderr 重定向到文件, 再把该文件路径传给 --log-path。\n"
                "  只想看答案文本、不判工具调用时, 显式加 --no-tool-capture。"
            )
            return 2
        if args.log_path:
            log_path = args.log_path
    else:
        proc, base = _start_gateway(_REPO_ROOT, log_path, out_dir / "appdata", events_path)
        print(f"gateway 起在 {base}")

    try:
        ai_id = args.ai_id
        if not ai_id:
            with urllib.request.urlopen(base.rstrip("/") + "/ais", timeout=60) as resp:
                ais = json.loads(resp.read().decode("utf-8"))
            if not ais:
                print("没有 AI 实例 —— 请先在浏览器里登录这个 gateway(免费模型要用登录态换 token)。")
                return 2
            ai_id = ais[0]["id"]
        print(f"ai_id={ai_id}")

        cases = tuple(c for c in ALL_CASES if not args.bucket or c.bucket == args.bucket)
        skipped_unverified: list[dict[str, str]] = []
        if args.session_url:
            kept: list[EvalCase] = []
            for case in cases:
                if case.bucket == SEND_BUCKET:
                    skipped_unverified.append({"case_id": case.case_id, "reason": ATTACHED_GATEWAY_REASON})
                    print(f"  {case.case_id}: SKIPPED ({ATTACHED_GATEWAY_REASON})")
                else:
                    kept.append(case)
            cases = tuple(kept)
        # An external gateway's event file is not ours: event evidence holds only for a gateway the runner started.
        evidence_path: Path | None = None if args.session_url else events_path
        tool_capture = not args.no_tool_capture
        tail = StderrTail(log_path)
        runs: list[list[dict[str, Any]]] = []
        for rep in range(args.repeat):
            print(f"--- 第 {rep + 1}/{args.repeat} 遍 ---")
            rows: list[dict[str, Any]] = []
            for idx, case in enumerate(cases):
                print(f"  {case.case_id} ...", flush=True)
                row = _run_case(
                    base,
                    ai_id,
                    workspace,
                    case,
                    tail,
                    events_path=evidence_path,
                    tool_capture=tool_capture,
                    # Only the first case in a brand-new workspace needs to absorb the tour.
                    warmup=args.warmup and rep == 0 and idx == 0,
                )
                mark = "PASS" if row["passed"] else row["status"].upper()
                print(f"  {case.case_id}: {mark} tools={row['tools']} {row['elapsed_s']}s")
                rows.append(row)
            runs.append(rows)

        (out_dir / "evidence.json").write_text(json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf-8")

        # Stability needs two runs: a case with different verdicts is unstable and dropped from the criteria.
        unstable: list[str] = []
        if args.repeat >= 2:
            for idx, case in enumerate(cases):
                verdicts = {run[idx]["passed"] for run in runs}
                if len(verdicts) > 1:
                    unstable.append(case.case_id)

        last = runs[-1]
        summary = {
            "total": len(cases),
            "repeat": args.repeat,
            # When ``false`` this result cannot support "no prompt regression": no tool criterion was judged.
            "tool_capture": tool_capture,
            "passed": [r["case_id"] for r in last if r["passed"]],
            "failed": [
                r["case_id"] for r in last if not r["passed"] and r["status"] == "ok" and not r.get("inconclusive")
            ],
            "blocked": [r["case_id"] for r in last if r["status"] == "blocked"],
            "timeout": [r["case_id"] for r in last if r["status"] == "timeout"],
            "unstable": unstable,
            "skipped_unverified": skipped_unverified,
            "inconclusive": [r["case_id"] for r in last if r.get("inconclusive")],
            "invariant_failures": [{"case_id": r["case_id"], "reasons": r["reasons"]} for r in last if r["reasons"]],
        }
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
