"""Walk the README quick start in a clean copy of the repository.

The README is the first thing a stranger follows. A command that was renamed, a
step that needs a tool the text never mentions, a Gateway that starts but serves
nothing: none of that shows up in unit tests, because no test types the commands
the way the reader does. This script does: it extracts the ``bash`` blocks of the
quick start section, runs them one statement at a time in ``--workdir``, and
where a statement starts the Gateway it also drives one real tool turn through
it against a local mock model.

Usage::

    git archive HEAD | tar -x -C "$(mktemp -d)"      # a clean copy, no .git
    uv run python scripts/readme_journey.py --readme README.md --workdir <copy>
    uv run python scripts/readme_journey.py --readme README_en.md --workdir <copy>
    uv run python scripts/readme_journey.py --readme README.md --workdir <copy> --wheel

What it does and does not do:

- Every statement prints ``STEP n: <cmd> -> exit <code>`` (a line with the elapsed
  time follows; a failing step also prints the tail of its output). Statements the
  walk must not run print ``SKIP n: <reason>``: installers that change the host, the
  servers that need a real API key, the published Nix flake, and PowerShell blocks
  (a person walks those on Windows). The walk keeps going after a failure so one run
  lists every broken step.
- A statement that starts ``gateway-desktop`` is launched in the background. The
  script waits for ``Gateway listening on http://...``, fetches ``/`` (must be 200),
  registers a mock AI, creates a session, sends one chat message and asserts that the
  mock model's ``write`` tool call really created the file in the workspace. The
  model is a loopback server inside this script; no API key and no network model call
  is involved. The Gateway gets a throwaway ``PSI_APPDATA`` so the host's own data is
  never touched. Steps that need the network (``uv sync``, ``npm ci``) are run as
  written; their timing is printed.
- Children never inherit the caller's environment. Every child process (README
  statements, the wheel build, the Gateway) gets an environment built from an
  allowlist (``_ENV_ALLOWLIST``: ``PATH``, locale, temp dir, the Windows system
  variables) plus ``HOME`` pointed at a sandbox under ``.journey/`` and the switches in
  ``SAFETY_ENV``. Building it launches no tool. uv and npm therefore start with cold
  caches under the sandbox ``HOME`` (a cold first run is what a stranger gets); to
  speed up repeat walks export ``UV_CACHE_DIR`` / ``UV_PYTHON_INSTALL_DIR`` /
  ``npm_config_cache`` yourself and they are passed through. Nothing named ``*_API_KEY``, ``*_BASE_URL``, ``PSI_AI_*``,
  ``DASHSCOPE_*`` or ``FUSION_MEMORY_*`` can get through, because only listed names
  are copied. Proxy, CA bundle and registry variables are added for the install steps
  only (``network_env``); the Gateway does not get them.
- The switches (``SAFETY_ENV``) are belt and braces on top of the allowlist, each one
  pointing at the code that reads it: ``FUSION_MEMORY_ENABLE_JOURNAL=0`` (the desktop
  after-turn hook would otherwise ingest the turn and, with a key present, send it to
  an embedding / extraction endpoint), ``PSI_HAITUN_SUPERVISOR_CHILD=0`` (no
  supervisor child), and ``PSI_AUTH_ENDPOINT=""`` plus empty ``PSI_OFFICIAL_CLOUD_ORIGIN``
  / ``PSI_CLOUD_FORWARDER_BASE_URL`` (no ``AuthManager`` is created, so there is no
  login, no connection warm-up to the cloud and no free-model key swap).
- The walk never touches the OS keychain. The Gateway stores a provider key when
  ``POST /ais`` arrives, and with the stock ``keyring`` backend that lands in the
  user's real Keychain / Credential Manager, where synthetic
  ``ai/journey-ai*/api_key`` entries would be left behind. So ``PYTHON_KEYRING_BACKEND``
  is forced to ``keyring.backends.fail.Keyring`` in every child, unconditionally: a
  native backend exported by the caller is not honoured, because the walk's whole
  point is a disposable run. With the fail backend every keyring call raises
  ``NoKeyringError``; ``SecretStore.set_secret`` catches it, logs a warning and falls
  back to its own owner-only sidecar ``{appdata}/secrets.json`` (mode 0600, plaintext).
  That sidecar is inside the throwaway ``PSI_APPDATA`` of the walk, so the synthetic
  key never leaves ``.journey/``. The walk asserts this: after ``POST /ais`` the ref
  ``ai/<id>/api_key`` must be in the sidecar. The Gateway log therefore contains
  keyring warnings by design.
- Every README shell step and the Gateway run in their own process group. On a
  timeout, and again when the step or the Gateway is torn down, the group gets
  SIGTERM, a grace period, then SIGKILL, and the walk verifies no member is left (a
  launcher such as ``uv run`` can exit while the process it started lives on). A
  step that leaves a descendant behind is reported and the descendant is killed.
- ``--wheel`` builds a wheel from the copy right before the first Gateway launch (so
  the SPA built by the earlier ``npm`` steps is inside it), installs it into a fresh
  venv and replaces ``uv run psi-agent`` with the installed ``psi-agent``. ``uv sync``
  is skipped in that mode: the wheel replaces the source install.
- ``--workdir`` must not be a git checkout. Running the README steps writes
  ``.venv`` and ``node_modules`` and the walk is meant to be disposable.

POSIX only (process groups, ``bash``). Exit status: 0 all good, 1 a step or check
failed, 2 bad invocation.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

JOURNEY_FILE = "readme-journey-output.txt"
JOURNEY_CONTENT = "written by the README journey\n"
# Every child process of the walk runs with this keyring backend so that nothing the
# README steps start can write to the host's real secret store. Deliberately the
# backend that always raises, not "no backend": ``SecretStore`` degrades to its own
# sidecar file on that error, which is the path this walk wants to exercise.
KEYRING_BACKEND = "keyring.backends.fail.Keyring"
KEYRING_ENV = "PYTHON_KEYRING_BACKEND"

# The only variables copied from the caller's environment. A name that is not here is
# not passed on, so a new provider variable cannot leak by being added to the product.
_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
)
# Cache locations the caller may set to make repeated walks fast. Passed through only when
# present, never discovered: finding them would mean running uv / npm.
_CACHE_ENV = ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "npm_config_cache", "NPM_CONFIG_CACHE")
# Only for the steps that download (uv sync, npm ci, the wheel build): the Gateway
# never gets these. A proxy URL can carry credentials, and the Gateway does not need
# the network at all.
_NETWORK_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "UV_INDEX_URL",
    "UV_DEFAULT_INDEX",
    "NPM_CONFIG_REGISTRY",
    "npm_config_registry",
)
# Forced into every child, overriding anything else (see the module docstring).
SAFETY_ENV = {
    KEYRING_ENV: KEYRING_BACKEND,
    "FUSION_MEMORY_ENABLE_JOURNAL": "0",
    "PSI_HAITUN_SUPERVISOR_CHILD": "0",
    "PSI_AUTH_ENDPOINT": "",
    "PSI_OFFICIAL_CLOUD_ORIGIN": "",
    "PSI_CLOUD_FORWARDER_BASE_URL": "",
}
# The mock model is on loopback; a system proxy (macOS reads it without any env var)
# would otherwise carry those requests and fail them. Merged into the caller's list.
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
LISTEN_PATTERN = re.compile(r"Gateway listening on (http://\S+)")
UNBUILT_MARKER = "前端还没构建"

_HEADING_QUICKSTART = re.compile(r"^##\s+(快速开始|quick\s*start)\b", re.IGNORECASE)
_FENCE = re.compile(r"^```(\S*)\s*$")


def _out(message: str = "") -> None:
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def extract_blocks(text: str) -> list[tuple[str, str]]:
    """Return ``(language, body)`` for every fenced block in the quick start section.

    The section runs from the "## 快速开始" / "## Quick Start" heading to the next
    level-2 heading. A ``## `` line inside a fence is code, not a heading. Fences
    quoted with ``> `` (the Windows note) start at column 2 and are ignored on purpose:
    they are a callout for the reader, not part of the walk.
    """
    blocks: list[tuple[str, str]] = []
    in_section = False
    lang: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        fence = _FENCE.match(line)
        if lang is not None:
            if fence is not None and fence.group(1) == "":
                if in_section:
                    blocks.append((lang, "\n".join(buf).strip()))
                lang, buf = None, []
            else:
                buf.append(line)
            continue
        if fence is not None:
            lang, buf = fence.group(1).lower(), []
            continue
        if line.startswith("## "):
            in_section = _HEADING_QUICKSTART.match(line) is not None
    return blocks


def extract_quickstart(text: str) -> list[str]:
    """The ``bash`` blocks of the quick start section, in README order."""
    return [body for lang, body in extract_blocks(text) if lang in ("bash", "sh")]


def split_statements(block: str) -> list[str]:
    """Split a bash block into statements a reader would paste one at a time.

    A trailing backslash continues the statement. A line that is only ``(`` opens a
    subshell that runs to the line that is only ``)``; it is one statement because
    the ``cd`` inside it must not leak into the next one. Blank and comment-only
    lines are dropped.
    """
    statements: list[str] = []
    lines = block.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if stripped == "(":
            group = [line]
            i += 1
            while i < len(lines):
                group.append(lines[i])
                closed = lines[i].strip() == ")"
                i += 1
                if closed:
                    break
            statements.append("\n".join(group))
            continue
        statement = [line]
        while statement[-1].rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            statement.append(lines[i])
        statements.append("\n".join(statement))
        i += 1
    return statements


def display_form(statement: str) -> str:
    """One-line rendering of a statement, without trailing ``# comments``.

    Used for the ``STEP`` line and for comparing the two READMEs: the comments are
    prose, translated on purpose, so they must not count as a difference.
    """
    joined = re.sub(r"\\\n\s*", " ", statement)
    lines: list[str] = []
    for raw in joined.splitlines():
        line = re.sub(r"\s+#(?:\s.*)?$", "", raw.strip())
        if line and not line.startswith("#"):
            lines.append(re.sub(r"\s+", " ", line))
    if len(lines) >= 2 and lines[0] == "(" and lines[-1] == ")":
        return "( " + " ; ".join(lines[1:-1]) + " )"
    return " ; ".join(lines)


# ---------------------------------------------------------------------------
# Skip rules
# ---------------------------------------------------------------------------


def skip_reason(statement: str, *, wheel: bool) -> str | None:
    """Why the walk must not run this statement, or ``None`` to run it."""
    cmd = display_form(statement)
    if re.search(r"\|\s*(sh|bash)\b", cmd) or re.search(r"\b(irm|iex)\b", cmd):
        return "installs software on the host; the walk assumes uv and Python 3.14 are already there"
    if re.search(r"\bnix run\b", cmd):
        return "runs the published flake from GitHub, not this copy"
    if re.search(r"psi-agent\s+ai\b", cmd) or "--api-key" in cmd:
        return "needs a real API key and runs until stopped; the model turn is covered by the Gateway check"
    if re.search(r"psi-agent\s+(session|channel|run)\b", cmd):
        return "needs the AI server from the skipped step above and is interactive or long-running"
    if wheel and re.fullmatch(r"uv sync", cmd):
        return "wheel mode installs the built wheel instead of syncing the source tree"
    return None


def is_gateway_launch(statement: str) -> bool:
    return re.search(r"psi-agent\s+gateway-desktop\b", display_form(statement)) is not None


# ---------------------------------------------------------------------------
# Mock model
# ---------------------------------------------------------------------------


def _frame(delta: dict[str, Any], finish_reason: str | None) -> bytes:
    payload = {
        "id": "journey",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "journey-mock",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


class MockModel:
    """A loopback OpenAI-style SSE server that asks for one ``write`` call, then stops.

    First request of a turn: a ``write`` tool call for ``JOURNEY_FILE``. Any request
    that already carries a ``tool`` message: a short final text. A request without
    ``tools`` (for example a title helper): plain text, so nothing else can be
    dragged into a tool call by accident. Every request body is kept in ``requests``.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                if not isinstance(body, dict) or not self.path.endswith("/chat/completions"):
                    self.send_error(404)
                    return
                outer.requests.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for frame in outer._reply(body):
                    self.wfile.write(frame)
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @staticmethod
    def _reply(body: dict[str, Any]) -> list[bytes]:
        messages = body.get("messages")
        has_tool_result = isinstance(messages, list) and any(
            isinstance(m, dict) and m.get("role") == "tool" for m in messages
        )
        if not body.get("tools"):
            return [_frame({"content": "ok"}, "stop")]
        if has_tool_result:
            return [_frame({"content": "Done: the file was written."}, "stop")]
        arguments = json.dumps({"file_path": JOURNEY_FILE, "content": JOURNEY_CONTENT})
        call = {
            "index": 0,
            "id": "journey-call-1",
            "type": "function",
            "function": {"name": "write", "arguments": arguments},
        }
        return [_frame({"tool_calls": [call]}, "tool_calls")]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


# ---------------------------------------------------------------------------
# Running statements
# ---------------------------------------------------------------------------


@dataclass
class Walk:
    workdir: Path
    wheel: bool
    env: dict[str, str]
    net_env: dict[str, str] = field(default_factory=dict)
    counter: int = 0
    failed: int = 0
    skipped: int = 0
    ran: int = 0
    check_failures: int = 0
    spa_built: bool = False
    wheel_bin: Path | None = None
    launches: int = 0
    logs: Path = field(init=False)

    def __post_init__(self) -> None:
        self.logs = self.workdir / ".journey" / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)


def _clean_env(workdir: Path, parent: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of every child: allowlisted names only, sandbox HOME, safety switches.

    No tool is launched to build it: asking ``uv`` or ``npm`` where their caches are
    would run them with the real ``HOME``. uv and npm default their
    caches to places under ``HOME``, so without a pointer the walk starts with cold
    caches and downloads everything, which is also what a stranger's first run does.
    A cache the caller already set (``_CACHE_ENV``) is passed through unchanged to make
    repeated walks fast; nothing is guessed.
    """
    parent = os.environ if parent is None else parent
    home = workdir / ".journey" / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {name: parent[name] for name in _ENV_ALLOWLIST if name in parent}
    env["HOME"] = str(home)
    env.update({name: parent[name] for name in _CACHE_ENV if parent.get(name)})
    env["PSI_APPDATA"] = str(workdir / ".journey" / "appdata")
    env["PYTHONUNBUFFERED"] = "1"
    env.update(SAFETY_ENV)
    _add_loopback_bypass(env)
    return env


def _add_loopback_bypass(env: dict[str, str]) -> None:
    """Add loopback to ``NO_PROXY`` and ``no_proxy``, keeping every host either already lists.

    Both names get the same union: some tools read only the lowercase one, so a host set
    only in ``NO_PROXY`` must not be hidden by a lowercase list that lacks it.
    """
    listed: list[str] = []
    for name in ("NO_PROXY", "no_proxy"):
        for host in env.get(name, "").split(","):
            if host.strip() and host.strip() not in listed:
                listed.append(host.strip())
    merged = ",".join([*listed, *(host for host in _LOOPBACK if host not in listed)])
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged


def network_env(base: Mapping[str, str], parent: Mapping[str, str] | None = None) -> dict[str, str]:
    """``base`` plus the proxy / CA / registry variables, for the steps that download."""
    parent = os.environ if parent is None else parent
    env = dict(base)
    env.update({name: parent[name] for name in _NETWORK_ENV if name in parent})
    env.update(SAFETY_ENV)
    _add_loopback_bypass(env)
    return env


def gateway_env(base: Mapping[str, str], launch: int, workdir: Path) -> dict[str, str]:
    """Environment for the ``launch``-th Gateway: the walk's env with its own AppData.

    The safety switches are applied again here on purpose: whatever ``base`` held, the
    Gateway is the process that stores the key and runs the after-turn hook.
    """
    env = dict(base)
    env["PSI_APPDATA"] = str(workdir / ".journey" / f"appdata-{launch}")
    env.update(SAFETY_ENV)
    _add_loopback_bypass(env)
    return env


def _tail(text: str, lines: int = 30) -> str:
    kept = text.strip().splitlines()[-lines:]
    return "\n".join("    | " + line for line in kept)


def _group_alive(pgid: int) -> bool:
    """Whether any process is still in group ``pgid`` (a zombie counts until it is reaped)."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate_group(proc: subprocess.Popen[Any], *, grace: float = 10.0, kill_wait: float = 5.0) -> bool:
    """SIGTERM the process group of ``proc``, wait ``grace``, SIGKILL it, verify it is gone.

    ``proc`` must have been started with ``start_new_session=True`` so that its pid is
    the group id. The group is signalled, not only the launcher: ``uv run`` and ``bash
    -c`` can exit while the process they started keeps running. The leader is polled
    so that its zombie does not keep the group "alive". Returns True when no member
    is left.
    """
    pgid = proc.pid

    def gone_within(seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            proc.poll()
            if not _group_alive(pgid):
                return True
            time.sleep(0.05)
        proc.poll()
        return not _group_alive(pgid)

    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGTERM)
    if gone_within(grace):
        return True
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)
    return gone_within(kill_wait)


def _timed(
    cmd: list[str] | str, *, cwd: Path, env: Mapping[str, str], timeout: float = 1800.0
) -> tuple[int, str, float]:
    """Run one command in its own process group; kill the whole group on timeout and afterwards.

    Output goes to a temp file, not a pipe: a descendant that outlives the launcher
    would keep a pipe open and ``communicate()`` would wait for it until the timeout.
    Waiting on the leader alone is what lets the leftover check below see it.
    """
    started = time.monotonic()
    argv = ["bash", "-c", cmd] if isinstance(cmd, str) else list(cmd)
    notes: list[str] = []
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as sink:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        code = 1
        try:
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                notes.append(f"TIMEOUT after {timeout:.0f}s: the process group was terminated")
                code = 124
        finally:
            if _group_alive(proc.pid):
                notes.append("the step left a process behind; its process group was terminated")
            if not terminate_group(proc, grace=5.0):
                notes.append("PROCESS GROUP STILL ALIVE after SIGKILL")
                code = code or 1
        sink.seek(0)
        output = sink.read()
    if notes:
        output += "".join(f"\n[journey] {note}" for note in notes)
    return code, output, time.monotonic() - started


def _report_step(walk: Walk, label: str, display: str, code: int, output: str, elapsed: float) -> None:
    _out(f"{label} {walk.counter}: {display} -> exit {code}")
    _out(f"  elapsed {elapsed:.1f}s")
    (walk.logs / f"step-{walk.counter}.log").write_text(output, encoding="utf-8")
    if code != 0 and output.strip():
        _out(_tail(output))


def _build_wheel(walk: Walk) -> Path | None:
    """Build the wheel from the copy, install it in a fresh venv, return its ``bin`` dir."""
    base = walk.workdir / ".journey"
    dist = base / "dist"
    venv = base / "wheel-venv"
    steps: list[tuple[str, list[str]]] = [
        ("uv build --wheel", ["uv", "build", "--wheel", "--out-dir", str(dist)]),
        ("uv venv", ["uv", "venv", str(venv), "--python", "3.14"]),
    ]
    for label, cmd in steps:
        code, output, elapsed = _timed(cmd, cwd=walk.workdir, env=walk.net_env)
        _out(f"WHEEL: {label} -> exit {code} ({elapsed:.1f}s)")
        if code != 0:
            _out(_tail(output))
            return None
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        _out("WHEEL: no .whl file produced")
        return None
    with zipfile.ZipFile(wheels[-1]) as zf:
        has_spa = any(n.endswith("spa-v2/dist/index.html") for n in zf.namelist())
    _out(f"WHEEL: {wheels[-1].name} carries spa-v2/dist/index.html: {'yes' if has_spa else 'no'}")
    py = venv / "bin" / "python"
    code, output, elapsed = _timed(
        ["uv", "pip", "install", "--python", str(py), str(wheels[-1])], cwd=walk.workdir, env=walk.net_env
    )
    _out(f"WHEEL: uv pip install <wheel> -> exit {code} ({elapsed:.1f}s)")
    if code != 0:
        _out(_tail(output))
        return None
    probe = [str(py), "-c", "import psi_agent, sys; sys.stdout.write(psi_agent.__file__)"]
    code, output, _ = _timed(probe, cwd=base, env=walk.env)
    _out(f"WHEEL: psi_agent imported from {output.strip()}")
    return venv / "bin"


def _http(
    url: str, *, method: str = "GET", body: dict[str, Any] | None = None, timeout: float = 60.0
) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _check(walk: Walk, name: str, ok: bool, detail: str = "") -> bool:
    _out(f"CHECK {name} -> {'ok' if ok else 'FAIL'}{(' ' + detail) if detail else ''}")
    if not ok:
        walk.check_failures += 1
    return ok


def _check_key_in_sidecar(walk: Walk, appdata: Path, ai_id: str) -> None:
    """The provider key must sit in the sandbox sidecar, not in a real keychain."""
    sidecar = appdata / "secrets.json"
    ref = f"ai/{ai_id}/api_key"
    stored: object = {}
    if sidecar.is_file():
        with contextlib.suppress(ValueError, OSError):
            stored = json.loads(sidecar.read_text(encoding="utf-8"))
    ok = isinstance(stored, dict) and ref in stored
    where = "inside the walk's AppData" if ok else "NOT in the sidecar; check the keyring backend"
    _check(walk, "provider key stored in the sandbox sidecar, not the OS keychain", ok, f"({sidecar.name}: {where})")


def _tool_turn(walk: Walk, base: str, workspace: Path, appdata: Path) -> None:
    status, body = _http(base + "/")
    unbuilt = UNBUILT_MARKER in body
    _check(
        walk,
        "home page is 200",
        status == 200,
        f"(status {status}, spa={'unbuilt placeholder' if unbuilt else 'built'})",
    )
    if walk.spa_built or walk.wheel:
        _check(walk, "home page is the built SPA, not the placeholder", not unbuilt)

    mock = MockModel()
    mock.start()
    try:
        # Ids become socket file names under the shared /tmp/psi, so two walks (or a
        # walk and a developer's own Gateway) must not reuse them.
        ai_id, session_id = f"journey-ai-{os.getpid()}", f"journey-session-{os.getpid()}"
        status, text = _http(
            base + "/ais",
            method="POST",
            body={
                "provider": "openai",
                "model": "journey-mock",
                "api_key": "sk-journey",
                "base_url": mock.url,
                "id": ai_id,
            },
        )
        if not _check(
            walk, "POST /ais", status == 201, f"(status {status})" + ("" if status == 201 else " " + text[:300])
        ):
            return
        _check_key_in_sidecar(walk, appdata, ai_id)
        workspace.mkdir(parents=True, exist_ok=True)
        status, text = _http(
            base + "/sessions",
            method="POST",
            body={"backend_type": "ai", "backend_id": ai_id, "id": session_id, "workspace": str(workspace)},
        )
        if not _check(
            walk, "POST /sessions", status == 201, f"(status {status})" + ("" if status == 201 else " " + text[:300])
        ):
            return
        status, text = _http(
            base + f"/sessions/{session_id}/chat",
            method="POST",
            body={"chunks": [{"type": "text", "text": f"Write the file {JOURNEY_FILE}."}]},
            timeout=180.0,
        )
        events: list[dict[str, Any]] = []
        for line in text.splitlines():
            if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                with contextlib.suppress(ValueError):
                    parsed = json.loads(line[5:].strip())
                    if isinstance(parsed, dict):
                        events.append(parsed)
        errors = [e for e in events if e.get("type") == "error"]
        _check(
            walk,
            "POST /sessions/{id}/chat streams without error events",
            status == 200 and not errors,
            f"(status {status}, {len(events)} events)" + (f" first error: {errors[0]}" if errors else ""),
        )
        target = workspace / JOURNEY_FILE
        written = target.is_file() and target.read_text(encoding="utf-8") == JOURNEY_CONTENT
        _check(walk, f"tool turn wrote {JOURNEY_FILE} into the workspace", written, f"({target})")
        _check(
            walk, "mock model saw a tool call round trip", len(mock.requests) >= 2, f"({len(mock.requests)} requests)"
        )
        for kind, path in (("sessions", session_id), ("ais", ai_id)):
            _http(base + f"/{kind}/{path}", method="DELETE")
    finally:
        mock.stop()


def _launch_gateway(walk: Walk, statement: str) -> tuple[int, str, float]:
    """Start the gateway statement in the background, run the journey, stop it."""
    walk.launches += 1
    n = walk.launches
    env = gateway_env(walk.env, n, walk.workdir)
    cmd = statement
    if walk.wheel_bin is not None:
        cmd = statement.replace("uv run psi-agent", shlex.quote(str(walk.wheel_bin / "psi-agent")))
        _out(f"WHEEL: launching {display_form(cmd)}")
    log_path = walk.logs / f"gateway-{n}.log"
    started = time.monotonic()
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            ["bash", "-c", cmd],
            cwd=walk.workdir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        address: list[str] = []
        listening = threading.Event()

        def pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                log.write(line)
                log.flush()
                match = LISTEN_PATTERN.search(line)
                if match and not address:
                    address.append(match.group(1))
                    listening.set()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        before = walk.check_failures
        try:
            if not listening.wait(timeout=180) or (proc.poll() is not None and not address):
                _out(f"CHECK gateway prints 'Gateway listening on http://...' -> FAIL (log: {log_path})")
                walk.check_failures += 1
                return 1, log_path.read_text(encoding="utf-8"), time.monotonic() - started
            _out(f"CHECK gateway listening -> ok {address[0]} (log: {log_path})")
            _tool_turn(
                walk,
                address[0].rstrip("/"),
                walk.workdir / ".journey" / f"workspace-{n}",
                Path(env["PSI_APPDATA"]),
            )
        finally:
            gone = terminate_group(proc, grace=20.0)
            _check(
                walk, "gateway process group is gone after teardown", gone, "" if gone else "(SIGKILL did not clear it)"
            )
            reader.join(timeout=5)
    ok = walk.check_failures == before
    return (0 if ok else 1), ("" if ok else log_path.read_text(encoding="utf-8")), time.monotonic() - started


def run_statement(walk: Walk, statement: str) -> None:
    walk.counter += 1
    display = display_form(statement)
    reason = skip_reason(statement, wheel=walk.wheel)
    if reason is not None:
        walk.skipped += 1
        _out(f"SKIP {walk.counter}: {display} ({reason})")
        return
    walk.ran += 1
    if is_gateway_launch(statement):
        if walk.wheel and walk.wheel_bin is None:
            walk.wheel_bin = _build_wheel(walk)
            if walk.wheel_bin is None:
                walk.failed += 1
                _out(f"STEP {walk.counter}: {display} -> exit 1")
                _out("  the wheel could not be built or installed; see the WHEEL lines above")
                return
        code, output, elapsed = _launch_gateway(walk, statement)
    else:
        code, output, elapsed = _timed(statement, cwd=walk.workdir, env=walk.net_env)
        if code == 0 and "npm run build" in display:
            walk.spa_built = True
    if code != 0:
        walk.failed += 1
    _report_step(walk, "STEP", display, code, output, elapsed)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Walk the README quick start in a clean copy.")
    parser.add_argument("--readme", required=True, help="README.md or README_en.md, relative to --workdir")
    parser.add_argument("--workdir", required=True, type=Path, help="a clean `git archive` copy (no .git)")
    parser.add_argument("--wheel", action="store_true", help="build and install a wheel, run the installed psi-agent")
    args = parser.parse_args(argv)

    workdir = args.workdir.resolve()
    if (workdir / ".git").exists():
        _out(f"REFUSE: {workdir} contains .git; pass a `git archive` copy, the walk writes .venv and node_modules")
        return 2
    readme = workdir / args.readme
    if not readme.is_file():
        _out(f"REFUSE: {readme} not found")
        return 2

    base_env = _clean_env(workdir)
    walk = Walk(workdir=workdir, wheel=args.wheel, env=base_env, net_env=network_env(base_env))
    _out(f"JOURNEY {args.readme} in {workdir} (wheel={args.wheel}, python={sys.version.split()[0]})")
    started = time.monotonic()
    for lang, body in extract_blocks(readme.read_text(encoding="utf-8")):
        if lang in ("powershell", "ps1", "pwsh"):
            walk.counter += 1
            walk.skipped += 1
            first = next((ln for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
            _out(f"SKIP {walk.counter}: {first.strip()} ... (PowerShell block; a person walks it on Windows)")
        elif lang in ("bash", "sh"):
            for statement in split_statements(body):
                run_statement(walk, statement)
    _out(
        f"SUMMARY: ran={walk.ran} failed={walk.failed} skipped={walk.skipped} "
        f"check_failures={walk.check_failures} elapsed={time.monotonic() - started:.1f}s"
    )
    return 0 if walk.failed == 0 and walk.check_failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
