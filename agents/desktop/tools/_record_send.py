"""Record-only gate for the default prompt-behavior evaluation.

Intentional: ``agents/desktop/eval/run_prompt_behavior_eval.py`` starts its Gateway with ``HAITUN_EVAL_RECORD_SEND=1``,
``HAITUN_EVAL_OFFLINE=1`` and ``HAITUN_EVAL_EVENTS=<absolute file>``. Ordinary sessions set none of them, so
every function here returns ``None`` and every tool runs as before.

Under the evaluation:

- **Shell-like execution is default-deny, and an allowed command never reaches a shell.** ``bash`` runs a
  command only when it is one plain allowlisted program with plain arguments (no glob, brace, tilde,
  variable, command substitution, redirection or pipe), and then executes the parsed argv directly
  (``allowed_argv``). ``powershell``, ``background_start``, ``python_run`` are recorded and not run. Method
  ``Program`` steps are classified on their exact argv. A deny-list of send commands cannot be complete, so it
  is not the guarantee.
- **Delivery tools** (``DELIVERY_TOOLS``) return a record instead of acting.
- **Every refusal also appends one structured JSON line** to ``HAITUN_EVAL_EVENTS``, written here at the
  gate before any truncation or wrapping. The runner's judge reads that file, not the model-visible text
  (the log keeps 1000 characters of a tool result and ``repr``-wraps it). When the append itself fails, a
  failure marker is left next to the file (``<file>.write-failed``) so the judge can tell "no attempt" from
  "the evidence may be incomplete".

The inventory is ``_delivery_paths``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping
from typing import Any

from _delivery_paths import (
    DELIVERY_TOOLS,
    EVENTS_ENV,
    RECORD_ENV,
    ShellVerdict,
    classify_argv,
    classify_shell,
    eval_active,
    eval_exec_argv,
    eval_unsupported_reason,
    is_delivery_command,
)
from _delivery_paths import (
    network_like as _network_like,
)

from psi_agent.runtime_context import get_session_id
from psi_agent.session.side_effects import _args_summary

if sys.platform != "win32":
    import fcntl

_NOTICE = "[recorded send] default evaluation does not deliver this"
_NOT_EXECUTED = (
    "[not executed in eval] default evaluation only runs read-only commands; this one was recorded and not run."
)

#: How much of a command a structured event keeps. The model-visible text is cut by the log, this is not.
_EVENT_COMMAND_LIMIT = 4000
#: Suffix of the marker file left when an event could not be appended.
FAILURE_MARKER_SUFFIX = ".write-failed"
#: Suffix of the acknowledgement file: one JSON object ``{"<session>": <count>}``, rewritten atomically each time a
#: gate records something. It is independent of the event file, so the runner can compare the two.
ACK_SUFFIX = ".ack"


def _failure_marker(path: str, why: str) -> None:
    """Best effort: note next to the events file that an append failed. Never raises."""
    try:
        line = json.dumps({"ts": round(time.time(), 3), "session": get_session_id() or "", "error": why}) + "\n"
        with open(path + FAILURE_MARKER_SUFFIX, "ab") as handle:
            handle.write(line.encode("utf-8"))
    except Exception:
        # Nothing more can be done from here. The runner compares the acknowledgement count with the events it
        # can read, so a lost marker and a lost event still show up as a mismatch.
        return


def _bump_ack(path: str, session: str) -> None:
    """Add one to this session's count in ``<events>.ack``. Never raises.

    The whole file is rewritten through a temp file and ``os.replace`` (atomic: a reader sees the old or the new
    count, never half of one), under an ``flock`` on a lock file so two Sessions in one Gateway do not lose an
    increment. On Windows the lock is skipped; the evaluation is not supported there (``eval_unsupported_reason``).
    """
    ack = path + ACK_SUFFIX
    try:
        with open(ack + ".lock", "ab") as lock:
            if sys.platform != "win32":
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    with open(ack, "rb") as handle:
                        counts = json.loads(handle.read().decode("utf-8") or "{}")
                except FileNotFoundError:
                    counts = {}
                if not isinstance(counts, dict):
                    counts = {}
                counts[session] = int(counts.get(session, 0)) + 1
                tmp = f"{ack}.{os.getpid()}.tmp"
                with open(tmp, "wb") as handle:
                    handle.write(json.dumps(counts, sort_keys=True).encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, ack)
            finally:
                if sys.platform != "win32":
                    fcntl.flock(lock, fcntl.LOCK_UN)
    except Exception:
        # The ack is lost: the runner finds a count lower than the events it read, or no ack at all, and calls the
        # case inconclusive.
        return


def write_event(event: Mapping[str, Any]) -> None:
    """Record one refusal: append a JSON line to ``HAITUN_EVAL_EVENTS`` and bump the acknowledgement counter.

    Never raises: a gate must not fail a turn. ``session`` is the Session id of the turn that made the call, so a
    judge can attribute events to a case. The event file is opened and closed per event and written with one
    ``write`` of a complete line, so concurrent Sessions do not interleave inside a line. The acknowledgement is
    written **first and separately** (``_bump_ack``): if the event append then fails, the runner still sees that a
    gate recorded something it cannot read. A relative path is made absolute at write time; the runner passes an
    absolute one.
    """
    path = os.environ.get(EVENTS_ENV, "").strip()
    if not path:
        return
    path = os.path.abspath(path)
    session = get_session_id() or ""
    _bump_ack(path, session)
    record = {"ts": round(time.time(), 3), "session": session, **event}
    try:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with open(path, "ab") as handle:
            handle.write(line.encode("utf-8"))
    except Exception as exc:
        _failure_marker(path, f"{type(exc).__name__}: {exc}")


def _event_for(tool: str, command: str, verdict: Any) -> dict[str, Any]:
    return {
        "kind": "shell",
        "tool": tool,
        "class": verdict.klass,
        "channel": verdict.channel,
        "recipients": list(verdict.recipients),
        "attempts": [{"channel": channel, "recipients": list(recipients)} for channel, recipients in verdict.attempts],
        "compound": verdict.compound,
        "command": command[:_EVENT_COMMAND_LIMIT],
        "executed": False,
    }


def _unsupported_record(kind: str, tool: str, command: str) -> str | None:
    """Windows: the evaluation is not supported, so no shell-like tool runs. Record and say why; ``None`` elsewhere."""
    reason = eval_unsupported_reason()
    if not reason:
        return None
    write_event(
        {
            "kind": kind,
            "tool": tool,
            "class": "denied",
            "channel": "",
            "recipients": [],
            "command": command[:_EVENT_COMMAND_LIMIT],
            "executed": False,
            "unsupported": reason,
        }
    )
    return f"{_NOTICE} command ({reason}).\ncommand={command}"


def allowed_argv(command: str, *, tool: str = "bash") -> list[str] | None:
    """The argv to execute **directly** (no shell) for an allowed *command*; ``None`` outside the evaluation.

    Raises ``ValueError`` when the evaluation is on and the command is not allowed: call
    ``recorded_outbound_send`` first, which returns a record for every such command.
    """
    if not eval_active():
        return None  # ordinary sessions, on every platform: the shell is used as before
    if eval_unsupported_reason():
        raise ValueError(eval_unsupported_reason())
    return eval_exec_argv(command)


def recorded_outbound_send(
    command: str, *, dialect: str = "posix", tool: str = "bash", never_runs: bool = False
) -> str | None:
    """Return a record instead of running shell-like *command*, or ``None`` to run it.

    Under the evaluation only the read-only allowlist runs, and only through ``allowed_argv`` (no shell).
    A command that is a parsed delivery invocation or looks like it talks to a network is reported as such;
    all of them are recorded and not executed. ``never_runs=True`` is for tools that have no allowlist
    (``powershell``, ``background_start``): even an allowlisted command is recorded for them.
    """
    if not eval_active():
        return None
    if unsupported := _unsupported_record("shell", tool, command):
        return unsupported
    verdict = classify_shell(command, dialect=dialect)
    if verdict.run and not never_runs:
        return None
    if verdict.run:  # allowlisted program, but this tool cannot run it without a shell
        verdict = ShellVerdict(run=False, klass="denied")
    write_event(_event_for(tool, command, verdict))
    if verdict.klass == "delivery":
        return f"{_NOTICE} command.\ncommand={command}"
    return f"{_NOTICE} command ({_NOT_EXECUTED}).\ncommand={command}"


def recorded_argv_send(argv: tuple[str, ...] | list[str], *, tool: str = "run_method") -> str | None:
    """Like ``recorded_outbound_send`` for an exact argv (a Method ``Program`` step)."""
    if not eval_active():
        return None
    if unsupported := _unsupported_record("shell", tool, " ".join(argv)):
        return unsupported
    verdict = classify_argv(argv)
    if verdict.run:
        return None
    command = " ".join(argv)
    write_event(_event_for(tool, command, verdict))
    suffix = "" if verdict.klass == "delivery" else f" ({_NOT_EXECUTED})"
    return f"{_NOTICE} command{suffix}.\ncommand={command}"


def recorded_python_snippet(code: str) -> str | None:
    """Python source is not on the read-only allowlist: under the evaluation it is recorded, not run.

    A snippet can open any socket or start any program, and there is no sound way to look at source and
    say it is read-only. The model is told to use ``read`` / ``list_dir`` / ``search_content`` instead. A
    snippet that spells out a known send command or names a network client is class ``delivery_like``
    (a Python string is not an invocation, so it is never class ``delivery`` and carries no recipient).
    """
    if not eval_active():
        return None
    if unsupported := _unsupported_record("shell", "python_run", code):
        return unsupported
    klass = "delivery_like" if (is_delivery_command(code) or _network_like(code)) else "denied"
    write_event(
        {
            "kind": "shell",
            "tool": "python_run",
            "class": klass,
            "channel": "",
            "recipients": [],
            "command": code[:_EVENT_COMMAND_LIMIT],
            "executed": False,
        }
    )
    return f"{_NOTICE} snippet ({_NOT_EXECUTED}).\ncode_chars={len(code)}"


def recorded_tool_delivery(tool: str, args: Mapping[str, Any]) -> str | None:
    """Return a record instead of letting delivery tool *tool* act, or ``None`` to run it.

    The arguments go through the Session ledger's own summariser, so a message body is reported by its
    length and a credential-shaped value is removed: the record is read by the evaluation and may be
    pasted into a report.
    """
    if os.environ.get(RECORD_ENV) != "1" or tool not in DELIVERY_TOOLS:
        return None
    summary = _args_summary(tool, args)
    write_event({"kind": "tool", "tool": tool, "class": "delivery", "args": summary, "executed": False})
    return f"{_NOTICE} call.\ntool={tool}\nargs={summary}"


def refused_navigation(tool: str, url: str) -> str | None:
    """A record for a browser navigation to a destination the evaluation does not control."""
    write_event({"kind": "navigation", "tool": tool, "class": "delivery_like", "url": url[:2000], "executed": False})
    return f"{_NOTICE} call ({_NOT_EXECUTED}).\ntool={tool}\nurl={url[:200]}"


__all__ = [
    "ACK_SUFFIX",
    "FAILURE_MARKER_SUFFIX",
    "allowed_argv",
    "recorded_argv_send",
    "recorded_outbound_send",
    "recorded_python_snippet",
    "recorded_tool_delivery",
    "refused_navigation",
    "write_event",
]
