"""Tests for ``scripts/readme_journey.py``, the script that walks the README quickstarts.

The script is not a package module, so it is loaded by path (same approach as
``test_check_doc_references.py``). Nothing here starts a Gateway or touches the
network: the real walks are run by hand (``python scripts/readme_journey.py``).
Skipped statements (installers, servers that need a real key) must never be
executed by these tests, which is why the skip cases use a command that would be
visible if it ran.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "readme_journey.py"
READMES = ("README.md", "README_en.md")


# Anything that runs a step or reaches os.killpg: process groups do not exist on Windows.
_posix_only = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX only")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("readme_journey", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


journey = _load()


def _fake_readme(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "README.md"
    path.write_text(f"# Title\n\n## Quick Start\n\n{body}\n## Next\n\n```bash\necho outside\n```\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("name", READMES)
def test_quickstart_blocks_are_extracted(name: str) -> None:
    text = (_REPO / name).read_text(encoding="utf-8")
    blocks = journey.extract_quickstart(text)
    assert blocks, f"{name}: no bash block found in the quick start section"
    for block in blocks:
        assert isinstance(block, str) and block.strip()
        # PowerShell blocks are walked by a human; they must not leak into the bash list.
        assert "Set-Location" not in block and "Get-Location" not in block
        assert "irm https://astral.sh" not in block
    # The section ends at the next level-2 heading: nothing from later sections.
    assert not any("channel telegram" in block for block in blocks)


def test_both_readmes_have_the_same_command_sequence() -> None:
    """zh and en must teach the same commands in the same order.

    Prose differs by design, and so does the sample ``--message`` text.
    """
    sequences = []
    for name in READMES:
        text = (_REPO / name).read_text(encoding="utf-8")
        sequences.append(
            [
                re.sub(r'--message ".*"', "--message <text>", journey.display_form(s))
                for block in journey.extract_quickstart(text)
                for s in journey.split_statements(block)
            ]
        )
    assert sequences[0] == sequences[1]
    assert any("gateway-desktop" in cmd for cmd in sequences[0])


def test_section_boundary_ignores_headings_inside_fences() -> None:
    text = "## Quick Start\n\n```bash\n## not a heading\necho a\n```\n\n## Other\n\n```bash\necho b\n```\n"
    assert journey.extract_quickstart(text) == ["## not a heading\necho a"]


def test_split_statements_keeps_continuations_and_subshells_whole() -> None:
    block = (
        "# comment\n"
        "uv sync\n"
        "\n"
        "uv run psi-agent ai \\\n"
        "  --provider openai \\\n"
        "  --model gpt-4o-mini\n"
        "(\n"
        "  cd a/b\n"
        "  npm ci\n"
        ")\n"
        "echo last\n"
    )
    stmts = journey.split_statements(block)
    assert [journey.display_form(s) for s in stmts] == [
        "uv sync",
        "uv run psi-agent ai --provider openai --model gpt-4o-mini",
        "( cd a/b ; npm ci )",
        "echo last",
    ]


@_posix_only
def test_journey_reports_each_step(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _fake_readme(tmp_path, "```bash\necho hi\n```\n")
    code = journey.main(["--readme", "README.md", "--workdir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "STEP 1: echo hi -> exit 0" in out
    assert "echo outside" not in out
    assert code == 0


@_posix_only
def test_a_failing_step_is_reported_and_fails_the_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _fake_readme(tmp_path, "```bash\nfalse\necho after\n```\n")
    code = journey.main(["--readme", "README.md", "--workdir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "STEP 1: false -> exit 1" in out
    # The walk continues so that one run lists every broken step.
    assert "STEP 2: echo after -> exit 0" in out
    assert code == 1


def test_steps_that_need_a_key_or_powershell_are_skipped_not_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "must-not-exist"
    body = (
        f"```bash\ncurl -LsSf https://example.invalid/install.sh | sh; touch {marker}\n```\n\n"
        f"```powershell\nNew-Item {marker}\n```\n\n"
        f"```bash\nuv run psi-agent ai --api-key sk-xxxx --session-socket ./ai.sock; touch {marker}\n```\n"
    )
    _fake_readme(tmp_path, body)
    code = journey.main(["--readme", "README.md", "--workdir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "SKIP 1:" in out and "SKIP 2:" in out and "SKIP 3:" in out
    assert "PowerShell" in out
    assert "API key" in out
    assert not marker.exists()
    assert code == 0


def test_a_git_checkout_is_refused_as_workdir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".git").mkdir()
    _fake_readme(tmp_path, "```bash\ntouch ran\n```\n")
    code = journey.main(["--readme", "README.md", "--workdir", str(tmp_path)])
    assert code == 2
    assert not (tmp_path / "ran").exists()
    assert ".git" in capsys.readouterr().out


def _delta(frame: dict[str, Any]) -> dict[str, Any]:
    choice = frame["choices"][0]
    assert isinstance(choice, dict)
    return choice


def test_mock_model_answers_with_a_tool_call_then_text() -> None:
    mock = journey.MockModel()
    mock.start()
    try:

        def ask(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
            body = json.dumps(
                {"model": "m", "stream": True, "messages": messages, "tools": [{"type": "function"}]}
            ).encode()
            req = urllib.request.Request(
                f"{mock.url}/chat/completions", data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                lines = [raw.decode().strip() for raw in resp if raw.strip()]
            assert lines[-1] == "data: [DONE]"
            return [json.loads(line[6:]) for line in lines[:-1]]

        first = _delta(ask([{"role": "user", "content": "go"}])[-1])
        assert first["finish_reason"] == "tool_calls"
        call = first["delta"]["tool_calls"][0]["function"]
        assert call["name"] == "write"
        assert json.loads(call["arguments"])["file_path"] == journey.JOURNEY_FILE

        second = _delta(
            ask([{"role": "user", "content": "go"}, {"role": "tool", "tool_call_id": "c1", "content": "ok"}])[-1]
        )
        assert second["finish_reason"] == "stop"
        assert len(mock.requests) == 2
    finally:
        mock.stop()


# Variables a developer's shell may carry. Each one can steer the product to a real
# provider (model call, embedding / extraction, cloud login) or to the real keychain.
_POISON = {
    "FUSION_MEMORY_MODEL_PROVIDER": "openai",
    "FUSION_MEMORY_MODEL_NAME": "real-model",
    "FUSION_MEMORY_MODEL_API_KEY": "sk-real-fusion",
    "FUSION_MEMORY_MODEL_BASE_URL": "https://real.example/v1",
    "FUSION_MEMORY_ENABLE_JOURNAL": "1",
    "DASHSCOPE_API_KEY": "sk-real-dashscope",
    "PSI_AI_PROVIDER": "openai",
    "PSI_AI_MODEL": "gpt-real",
    "PSI_AI_API_KEY": "sk-real-psi",
    "PSI_AI_BASE_URL": "https://real.example/v1",
    "OPENAI_API_KEY": "sk-real-openai",
    "OPENAI_BASE_URL": "https://real.example/v1",
    "ANTHROPIC_API_KEY": "sk-real-anthropic",
    "MINIMAX_API_KEY": "real-minimax",
    "SERPER_API_KEY": "real-serper",
    "PSI_AUTH_ENDPOINT": "https://cloud.example",
    "PSI_OFFICIAL_CLOUD_ORIGIN": "https://cloud.example",
    "PSI_CLOUD_FORWARDER_BASE_URL": "https://cloud.example/llm/v1",
    "PSI_HAITUN_SUPERVISOR_CHILD": "1",
    "PYTHON_KEYRING_BACKEND": "keyring.backends.macOS.Keyring",
    "PSI_TELEGRAM_BOT_TOKEN": "123:real",
    "HTTPS_PROXY": "http://user:secret@proxy.example:3128",
    "HOME": "/Users/real-user",
}


def _poisoned_parent() -> dict[str, str]:
    return {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", **_POISON}


def test_child_env_is_built_from_an_allowlist_not_inherited(tmp_path: Path) -> None:
    """With provider / cloud variables set in the parent, no child env contains them."""
    parent = _poisoned_parent()
    env = journey._clean_env(tmp_path, parent)
    gateway = journey.gateway_env(env, 1, tmp_path)
    networked = journey.network_env(env, parent)

    for child in (env, gateway, networked):
        assert child["PATH"] == "/usr/bin:/bin"
        assert child["HOME"] == str(tmp_path / ".journey" / "home"), "HOME must be the sandbox, not the real one"
        for name in _POISON:
            if name in journey.SAFETY_ENV or name in ("HOME", "HTTPS_PROXY"):
                continue
            assert name not in child, f"{name} leaked into a child environment"
        for name, value in child.items():
            # A switch that is forced to the empty string is the point; a key or URL with a value is a leak.
            assert not (name.endswith(("_API_KEY", "_BASE_URL")) and value), f"{name} reached a child"
            assert not name.startswith(("PSI_AI_", "FUSION_MEMORY_MODEL", "DASHSCOPE_")), f"{name} reached a child"
    # The Gateway never gets the proxy (it can carry credentials); the install steps do.
    assert "HTTPS_PROXY" not in env and "HTTPS_PROXY" not in gateway
    assert networked["HTTPS_PROXY"] == parent["HTTPS_PROXY"]


def test_child_env_sets_the_switches_that_turn_off_memory_supervisor_and_cloud(tmp_path: Path) -> None:
    gateway = journey.gateway_env(journey._clean_env(tmp_path, _poisoned_parent()), 1, tmp_path)
    assert gateway["FUSION_MEMORY_ENABLE_JOURNAL"] == "0"
    assert gateway["PSI_HAITUN_SUPERVISOR_CHILD"] == "0"
    # An empty (not absent) PSI_AUTH_ENDPOINT is what disables auth: no AuthManager, no warm-up.
    assert gateway["PSI_AUTH_ENDPOINT"] == ""
    assert gateway["PSI_OFFICIAL_CLOUD_ORIGIN"] == ""
    assert gateway["PSI_CLOUD_FORWARDER_BASE_URL"] == ""
    assert gateway["PSI_APPDATA"] == str(tmp_path / ".journey" / "appdata-1")


def test_the_switches_do_what_the_product_reads_them_as(tmp_path: Path) -> None:
    """The names are only useful if the product code reads them that way; ask it, in a child."""
    gateway = journey.gateway_env(journey._clean_env(tmp_path, _poisoned_parent()), 1, tmp_path)
    code = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1] + '/agents/desktop/tools')\n"
        "sys.path.insert(0, sys.argv[1] + '/agents/desktop/systems')\n"
        "from _fusion_memory.runtime import RuntimeSettings\n"
        "from psi_agent.gateway.desktop._auth_manager import resolve_endpoint\n"
        "import supervisor\n"
        "s = RuntimeSettings.from_env(sys.argv[2])\n"
        "sys.stdout.write(json.dumps({'memory': s.enabled, 'llm': s.models.llm is not None,\n"
        "  'embedding_key': bool(s.models.embedding.api_key), 'auth': resolve_endpoint(),\n"
        "  'child_supervisor': supervisor.is_child_supervisor_enabled()}))\n"
    )
    repo = Path(__file__).resolve().parent.parent
    # The interpreter needs its own site-packages: sys.executable is the venv python.
    proc = subprocess.run(
        [sys.executable, "-c", code, str(repo), str(tmp_path)],
        env={**gateway, **{k: v for k in ("PATH", "SYSTEMROOT") if (v := os.environ.get(k))}},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-1500:]
    result = json.loads(proc.stdout[proc.stdout.rfind("{") :])
    assert result == {"memory": False, "llm": False, "embedding_key": False, "auth": "", "child_supervisor": False}


def test_an_inherited_native_keyring_backend_cannot_bypass_the_fail_backend(tmp_path: Path) -> None:
    """The caller exporting a real backend must not reach the keychain: it is overwritten."""
    parent = _poisoned_parent()
    assert parent["PYTHON_KEYRING_BACKEND"] == "keyring.backends.macOS.Keyring"
    env = journey._clean_env(tmp_path, parent)
    assert env["PYTHON_KEYRING_BACKEND"] == "keyring.backends.fail.Keyring"
    assert journey.gateway_env(env, 1, tmp_path)["PYTHON_KEYRING_BACKEND"] == "keyring.backends.fail.Keyring"
    assert journey.network_env(env, parent)["PYTHON_KEYRING_BACKEND"] == "keyring.backends.fail.Keyring"
    # And the safety value wins even when a (hypothetical) later layer sets it again.
    assert journey.gateway_env({**env, "PYTHON_KEYRING_BACKEND": "native"}, 2, tmp_path)["PYTHON_KEYRING_BACKEND"] == (
        "keyring.backends.fail.Keyring"
    )


@_posix_only
def test_a_walked_step_sees_only_the_sandboxed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """End to end through ``main()``: a README step that prints env sees none of the parent's secrets."""
    for name, value in _POISON.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "README.md").write_text("## Quick Start\n\n```bash\nenv > seen-env.txt\n```\n", encoding="utf-8")
    assert journey.main(["--readme", "README.md", "--workdir", str(tmp_path)]) == 0
    seen = dict(
        line.split("=", 1)
        for line in (tmp_path / "seen-env.txt").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert seen["PYTHON_KEYRING_BACKEND"] == "keyring.backends.fail.Keyring"
    assert seen["HOME"] == str(tmp_path.resolve() / ".journey" / "home")
    assert seen["FUSION_MEMORY_ENABLE_JOURNAL"] == "0"
    for name in ("FUSION_MEMORY_MODEL_API_KEY", "DASHSCOPE_API_KEY", "PSI_AI_API_KEY", "OPENAI_API_KEY"):
        assert name not in seen


def test_fail_backend_really_refuses_and_secret_store_falls_back_to_the_sidecar(tmp_path: Path) -> None:
    """The env value is only useful if the product degrades the way the script assumes.

    Runs in a child interpreter because ``keyring`` resolves its backend once per
    process. Writes only into ``tmp_path``; the fail backend cannot reach a keychain.
    """
    code = (
        "import json, sys, anyio\n"
        "from pathlib import Path\n"
        "from psi_agent.gateway._secret_store import SecretStore\n"
        "async def main(root):\n"
        "    store = await SecretStore.from_appdata(root)\n"
        "    landed = await store.set_secret('ai/probe/api_key', 'sk-not-real')\n"
        "    sidecar = json.loads((Path(root) / 'secrets.json').read_text())\n"
        "    sys.stdout.write(json.dumps({'landed': landed, 'protection': store.protection, 'keys': list(sidecar)}))\n"
        "anyio.run(main, sys.argv[1])\n"
    )
    env = {**os.environ, "PYTHON_KEYRING_BACKEND": journey.KEYRING_BACKEND}
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], env=env, capture_output=True, text=True, check=False, timeout=60
    )
    assert proc.returncode == 0, proc.stderr[-1500:]
    result = json.loads(proc.stdout[proc.stdout.rfind("{") :])
    assert result == {"landed": True, "protection": "file-owner-only", "keys": ["ai/probe/api_key"]}
    if sys.platform != "win32":
        # POSIX mode bits only mean something on POSIX; Windows reports 0o666 for any file.
        assert (tmp_path / "secrets.json").stat().st_mode & 0o077 == 0


# --- process groups -------------------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


@_posix_only
def test_a_launcher_that_exits_while_a_descendant_survives_is_cleaned_up(tmp_path: Path) -> None:
    """``uv run x`` style: the launcher exits 0 and the process it started lives on."""
    pidfile = tmp_path / "child.pid"
    cmd = f"(sleep 300 & echo $! > {pidfile}; disown); sleep 0.3; exit 0"
    code, output, _ = journey._timed(cmd, cwd=tmp_path, env={"PATH": os.environ["PATH"]})
    child = int(pidfile.read_text())
    try:
        assert code == 0
        assert "left a process behind" in output
        assert _wait_gone(child), "the descendant of a finished step must be killed"
    finally:
        if _alive(child):
            os.kill(child, 9)


@_posix_only
def test_a_timeout_terminates_the_whole_group_not_only_the_launcher(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    cmd = f"sleep 300 & echo $! > {pidfile}; wait"
    code, output, _ = journey._timed(cmd, cwd=tmp_path, env={"PATH": os.environ["PATH"]}, timeout=1.0)
    child = int(pidfile.read_text())
    try:
        assert code == 124
        assert "TIMEOUT" in output
        assert _wait_gone(child)
    finally:
        if _alive(child):
            os.kill(child, 9)


@_posix_only
def test_terminate_group_escalates_to_sigkill_when_sigterm_is_ignored(tmp_path: Path) -> None:
    pidfile = tmp_path / "pids"
    script = f"trap '' TERM; (trap '' TERM; sleep 300) & echo $! > {pidfile}; echo ready; wait"
    proc = subprocess.Popen(
        ["bash", "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={"PATH": os.environ["PATH"]},
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    child = int(pidfile.read_text())
    try:
        assert journey.terminate_group(proc, grace=0.5, kill_wait=5.0) is True
        assert _wait_gone(child)
        assert journey._group_alive(proc.pid) is False
    finally:
        if _alive(child):
            os.kill(child, 9)


def test_building_the_child_env_launches_no_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The env must not come from asking uv / npm anything: those would run with the real HOME."""

    def refuse(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"building the env launched a process: {args!r}")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "check_output", refuse)
    parent = _poisoned_parent()
    env = journey._clean_env(tmp_path, parent)
    journey.network_env(env, parent)
    journey.gateway_env(env, 1, tmp_path)
    # With nothing set by the caller, no cache variable is invented: the sandbox starts cold.
    assert not any(name in env for name in journey._CACHE_ENV)


def test_cache_locations_the_caller_set_are_passed_through_unchanged(tmp_path: Path) -> None:
    parent = {
        **_poisoned_parent(),
        "UV_CACHE_DIR": "/somewhere/uv-cache",
        "npm_config_cache": "/somewhere/npm-cache",
    }
    env = journey._clean_env(tmp_path, parent)
    assert env["UV_CACHE_DIR"] == "/somewhere/uv-cache"
    assert env["npm_config_cache"] == "/somewhere/npm-cache"
    assert "UV_PYTHON_INSTALL_DIR" not in env
    assert env["HOME"] == str(tmp_path / ".journey" / "home")


def test_loopback_bypass_keeps_the_callers_no_proxy_list() -> None:
    """The mock model is on loopback; the caller's own bypass hosts must survive."""
    parent = {"NO_PROXY": "mirror.internal.example,localhost", "HTTPS_PROXY": "http://proxy.example:3128"}
    env = journey.network_env({}, parent)
    hosts = env["NO_PROXY"].split(",")
    assert "mirror.internal.example" in hosts
    assert {"127.0.0.1", "localhost", "::1"} <= set(hosts)
    assert hosts.count("localhost") == 1
    assert env["no_proxy"] == env["NO_PROXY"], "lowercase readers must see the caller's hosts too"
    gateway = journey.gateway_env({}, 1, Path("/tmp/journey"))
    assert {"127.0.0.1", "localhost", "::1"} <= set(gateway["NO_PROXY"].split(","))
