"""External Node helpers (browser, canvas): pinned versions and a filtered env.

Covers ``_helper_env`` (which parent env keys reach a helper) and
``_helper_install`` (lockfile-pinned install, operator override), plus the two
callers. ``npm ci`` is never run for real here: the download depends on the
network and the npm registry, and the lockfile's integrity hashes already tie
the install to the approved versions.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

# Tool modules live on the agent pack's tools/ path (conftest adds it), not in an
# installed package, so they are imported by name like the other tool tests do.
_browser_impl: Any = importlib.import_module("_browser_impl")
_canvas_impl: Any = importlib.import_module("_canvas_impl")
_helper_install: Any = importlib.import_module("_helper_install")
helper_env: Any = importlib.import_module("_helper_env").helper_env

HELPERS_SRC = _helper_install.HELPERS_SRC
IS_WINDOWS = sys.platform == "win32"


def _locked_version(package: str) -> str:
    lock = json.loads((HELPERS_SRC / "package-lock.json").read_text(encoding="utf-8"))
    return lock["packages"][f"node_modules/{package}"]["version"]


# --- pinned versions ---------------------------------------------------------


@pytest.mark.parametrize("package", ["@playwright/mcp", "mcp-excalidraw-server"])
def test_helpers_are_pinned_to_exact_versions(package: str) -> None:
    manifest = json.loads((HELPERS_SRC / "package.json").read_text(encoding="utf-8"))
    wanted = manifest["dependencies"][package]
    assert wanted == _locked_version(package), f"{package}: package.json {wanted!r} does not match the lockfile"
    assert wanted[0].isdigit() and "latest" not in wanted, f"{package} must be an exact version, not {wanted!r}"


def test_every_locked_tarball_has_an_integrity_hash() -> None:
    lock = json.loads((HELPERS_SRC / "package-lock.json").read_text(encoding="utf-8"))
    missing = [
        name
        for name, entry in lock["packages"].items()
        if name and not entry.get("link") and not entry.get("integrity", "").startswith("sha512-")
    ]
    assert not missing, f"lockfile entries without sha512 integrity: {missing}"


def test_callers_no_longer_ask_for_latest() -> None:
    for module in (_browser_impl, _canvas_impl):
        source = Path(module.__file__ or "").read_text(encoding="utf-8")
        assert "@latest" not in source, f"{module.__name__} still launches an @latest package"


# --- environment allowlist ---------------------------------------------------


def test_runtime_and_network_keys_are_kept() -> None:
    source = {
        "PATH": "/usr/bin",
        "HTTPS_PROXY": "http://proxy:8080",
        "npm_config_registry": "https://registry.example",
        "PLAYWRIGHT_BROWSERS_PATH": "/opt/pw",
        "NODE_EXTRA_CA_CERTS": "/etc/ca.pem",
        "EXCALIDRAW_EXPORT_DIR": "/w",
    }
    assert helper_env(source=source) == source


def test_secrets_and_psi_paths_are_dropped() -> None:
    source = {
        "PATH": "/usr/bin",
        "OPENAI_API_KEY": "sk-1",
        "ANTHROPIC_API_KEY": "sk-2",
        "PSI_APPDATA": "/appdata",
        "PSI_OFFICIAL_CLOUD_ORIGIN": "https://cloud.example",
        "FOO_TOKEN": "t",
        "AWS_SECRET_ACCESS_KEY": "a",
        "NPM_CONFIG_TOKEN": "secret",
        "NPM_CONFIG__AUTH": "synthetic-only",
    }
    assert helper_env(source=source) == {"PATH": "/usr/bin"}


def test_lower_case_proxy_is_kept() -> None:
    assert helper_env(source={"https_proxy": "http://p", "no_proxy": "localhost"}) == {
        "https_proxy": "http://p",
        "no_proxy": "localhost",
    }


def test_extra_overrides_inherited_value() -> None:
    env = helper_env({"EXPRESS_SERVER_URL": "http://127.0.0.1:4000"}, source={"EXPRESS_SERVER_URL": "http://old"})
    assert env["EXPRESS_SERVER_URL"] == "http://127.0.0.1:4000"


def test_default_source_is_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    monkeypatch.setenv("PLAYWRIGHT_MCP_X", "1")
    env = helper_env()
    assert "OPENAI_API_KEY" not in env
    assert env["PLAYWRIGHT_MCP_X"] == "1"


def test_browser_env_is_filtered_and_keeps_its_heartbeat_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    monkeypatch.delenv("PLAYWRIGHT_MCP_PING_TIMEOUT_MS", raising=False)
    env = _browser_impl._build_env()
    assert "OPENAI_API_KEY" not in env
    assert env["PLAYWRIGHT_MCP_PING_TIMEOUT_MS"] == "0"


def test_canvas_env_is_filtered_and_defaults_export_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    monkeypatch.delenv("EXCALIDRAW_EXPORT_DIR", raising=False)
    monkeypatch.setattr(_canvas_impl._paths, "workspace_dir", lambda: str(tmp_path))
    env = _canvas_impl.build_env()
    assert "OPENAI_API_KEY" not in env
    assert env["EXCALIDRAW_EXPORT_DIR"] == str(tmp_path)
    assert env["ENABLE_CANVAS_SYNC"] == "true"


# --- install -----------------------------------------------------------------


def _src(tmp_path: Path, lock_text: str = '{"lockfileVersion": 3}') -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "package.json").write_text("{}", encoding="utf-8")
    (src / "package-lock.json").write_text(lock_text, encoding="utf-8")
    return src


def _fake_npm_ci(bins: tuple[str, ...]) -> Any:
    def run(npm: str, directory: Path) -> None:
        bin_dir = directory / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True)
        for name in bins:
            (bin_dir / (f"{name}.cmd" if IS_WINDOWS else name)).write_text("", encoding="utf-8")

    return run


@pytest.fixture()
def fake_npm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_helper_install, "_find_npm", lambda: "npm")


def test_install_dir_follows_the_lockfile_hash(tmp_path: Path) -> None:
    a = _src(tmp_path)
    first = _helper_install.install_dir(a, tmp_path / "root")
    (a / "package-lock.json").write_text('{"lockfileVersion": 3, "x": 1}', encoding="utf-8")
    second = _helper_install.install_dir(a, tmp_path / "root")
    assert first != second
    assert first.parent == second.parent == tmp_path / "root"


@pytest.mark.usefixtures("fake_npm")
def test_install_runs_once_and_is_reused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src, root = _src(tmp_path), tmp_path / "root"
    calls: list[Path] = []
    fake = _fake_npm_ci(("tool",))

    def counting(npm: str, directory: Path) -> None:
        calls.append(directory)
        fake(npm, directory)

    monkeypatch.setattr(_helper_install, "_run_npm_ci", counting)
    first = _helper_install.ensure_installed(("tool",), src=src, root=root)
    second = _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert first == second == _helper_install.install_dir(src, root)
    assert len(calls) == 1
    assert (first / "package-lock.json").read_text(encoding="utf-8") == '{"lockfileVersion": 3}'
    assert [p.name for p in root.iterdir()] == [first.name], "staging directory was left behind"


@pytest.mark.usefixtures("fake_npm")
def test_concurrent_first_installs_end_with_one_complete_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src, root = _src(tmp_path), tmp_path / "root"
    monkeypatch.setattr(_helper_install, "_run_npm_ci", _fake_npm_ci(("tool",)))
    results: list[Path] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(_helper_install.ensure_installed(("tool",), src=src, root=root))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(set(results)) == 1
    assert [p.name for p in root.iterdir()] == [results[0].name]


@pytest.mark.usefixtures("fake_npm")
def test_lost_rename_race_uses_the_winners_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Another *process* finished first: the target appears while we are installing.
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.install_dir(src, root)
    fake = _fake_npm_ci(("tool",))

    def racing(npm: str, directory: Path) -> None:
        fake(npm, directory)
        fake(npm, target)

    monkeypatch.setattr(_helper_install, "_run_npm_ci", racing)
    # POSIX rename onto an existing directory replaces it only when empty, so the
    # race surfaces as OSError the same way it does on Windows.
    assert _helper_install.ensure_installed(("tool",), src=src, root=root) == target
    assert [p.name for p in root.iterdir()] == [target.name]


def _assert_failure_facts(message: str, *, operation: str, reason: str) -> None:
    """The failed operation, the cause and the recovery precondition are all present.

    Only meaning is checked, not the sentence, and the message is a single language.
    """
    assert operation in message
    assert reason in message
    assert "internet" in message.lower() or "network" in message.lower()
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in message)


@pytest.mark.usefixtures("fake_npm")
def test_failed_npm_ci_says_first_install_needs_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src, root = _src(tmp_path), tmp_path / "root"

    def fail(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["npm"], returncode=1, stdout="", stderr="ENOTFOUND registry")

    monkeypatch.setattr(_helper_install.subprocess, "run", fail)
    with pytest.raises(_helper_install.HelperInstallError) as info:
        _helper_install.ensure_installed(("tool",), src=src, root=root)
    message = str(info.value)
    _assert_failure_facts(message, operation="npm ci", reason="ENOTFOUND")
    assert not root.exists() or not any(root.iterdir()), "a failed install must leave nothing behind"


@pytest.mark.usefixtures("fake_npm")
def test_npm_ci_gets_the_filtered_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    seen: dict[str, Any] = {}

    def capture(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(cmd=cmd, env=kwargs["env"])
        _fake_npm_ci(("tool",))("npm", Path(kwargs["cwd"]))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_helper_install.subprocess, "run", capture)
    _helper_install.ensure_installed(("tool",), src=_src(tmp_path), root=tmp_path / "root")
    assert "OPENAI_API_KEY" not in seen["env"]
    assert seen["cmd"][1:3] == ["ci", "--ignore-scripts"]


def test_missing_npm_keeps_the_node_not_found_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(_helper_install.HelperInstallError, match=r"npm \(Node.js\) not found"):
        _helper_install.ensure_installed(("tool",), src=_src(tmp_path), root=tmp_path / "root")


# --- override and callers ----------------------------------------------------


def test_override_uses_npx_and_warns_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        monkeypatch.setenv("BROWSER_MCP_PACKAGE", "@playwright/mcp@0.0.1")
        monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}" if name == "npx" else None)
        cmd = _helper_install.helper_command("playwright-mcp", "BROWSER_MCP_PACKAGE")
    finally:
        logger.remove(sink)
    assert cmd == ["/bin/npx", "-y", "@playwright/mcp@0.0.1"]
    assert any("integrity not verified" in m for m in messages)


def test_without_override_launches_the_pinned_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CANVAS_MCP_PACKAGE", raising=False)
    monkeypatch.setattr(_helper_install, "ensure_installed", lambda bins: tmp_path)
    cmd = _canvas_impl.build_command()
    name = "mcp-excalidraw-server.cmd" if IS_WINDOWS else "mcp-excalidraw-server"
    expected = tmp_path / "node_modules" / ".bin" / name
    assert cmd == [str(expected)]


def test_install_failure_surfaces_as_the_tools_own_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CANVAS_MCP_PACKAGE", raising=False)

    def boom(bins: tuple[str, ...]) -> Path:
        raise _helper_install.HelperInstallError(f"npm ci exited with 1. {_helper_install._NEEDS_NETWORK}")

    monkeypatch.setattr(_helper_install, "ensure_installed", boom)
    with pytest.raises(_canvas_impl.CanvasServerError) as info:
        _canvas_impl.build_command()
    _assert_failure_facts(str(info.value), operation="npm ci", reason="exited with 1")


def test_browser_command_appends_server_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = _browser_impl._build_command(["/x/playwright-mcp"], 4321, "http://127.0.0.1:9222")
    assert cmd[:5] == ["/x/playwright-mcp", "--port", "4321", "--cdp-endpoint", "http://127.0.0.1:9222"]


@pytest.mark.usefixtures("fake_npm")
def test_same_name_file_without_stamp_is_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.install_dir(src, root)
    bin_dir = target / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    name = "tool.cmd" if IS_WINDOWS else "tool"
    (bin_dir / name).write_text("substitute", encoding="utf-8")
    (target / "junk").write_text("leftover", encoding="utf-8")
    calls: list[Path] = []

    def counting(npm: str, directory: Path) -> None:
        calls.append(directory)
        _fake_npm_ci(("tool",))(npm, directory)

    monkeypatch.setattr(_helper_install, "_run_npm_ci", counting)
    got = _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert calls
    assert got == target
    assert _helper_install._is_complete(target, ("tool",), src)
    assert not (target / "junk").exists()


# --- cache repair and readable failures ---------------------------------------
# Real npm and the real registry are never used. A "registry that cannot be
# reached" is a fake ``subprocess.run`` result; a cache is a directory the fake
# ``npm ci`` wrote. The clause "open and edit a sample image with the approved
# helper" needs the pinned download (see ``test_approved_canvas_helper_cache_is_intact``).


_REAL_RUN_NPM_CI = _helper_install._run_npm_ci


class _Installs:
    """Counts fake ``npm ci`` runs and records each one's directory."""

    def __init__(self, bins: tuple[str, ...]) -> None:
        self._fake = _fake_npm_ci(bins)
        self.calls: list[Path] = []

    def __call__(self, npm: str, directory: Path) -> None:
        self.calls.append(directory)
        self._fake(npm, directory)


@pytest.fixture()
def installs(monkeypatch: pytest.MonkeyPatch) -> _Installs:
    monkeypatch.setattr(_helper_install, "_find_npm", lambda: "npm")
    counter = _Installs(("tool",))
    monkeypatch.setattr(_helper_install, "_run_npm_ci", counter)
    return counter


def _unreachable_registry(monkeypatch: pytest.MonkeyPatch, stderr: str = "ENOTFOUND registry.npmjs.org") -> None:
    def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["npm"], returncode=1, stdout="", stderr=stderr)

    monkeypatch.setattr(_helper_install.subprocess, "run", run)


def test_missing_stamp_rebuilds_the_cache(installs: _Installs, tmp_path: Path) -> None:
    """The cache directory holds the binary but its metadata (stamp) is gone."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    (target / _helper_install._STAMP_NAME).unlink()
    assert not _helper_install._is_complete(target, ("tool",), src)
    again = _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert again == target
    assert len(installs.calls) == 2, "an install without metadata must be rebuilt, not trusted"
    assert _helper_install._is_complete(target, ("tool",), src)


def test_unreadable_stamp_rebuilds_the_cache(installs: _Installs, tmp_path: Path) -> None:
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    (target / _helper_install._STAMP_NAME).write_text("{not json", encoding="utf-8")
    _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert len(installs.calls) == 2
    assert _helper_install._is_complete(target, ("tool",), src)


def test_partial_cache_without_the_executable_is_rebuilt(installs: _Installs, tmp_path: Path) -> None:
    """A non-empty cache (directory present, executable gone) is rebuilt."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    _helper_install._bin(target, "tool").unlink()
    assert any(target.iterdir()), "the partial cache must be non-empty for this case to mean anything"
    assert not _helper_install._is_complete(target, ("tool",), src)
    _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert len(installs.calls) == 2
    assert _helper_install._bin(target, "tool").is_file()
    assert _helper_install._is_complete(target, ("tool",), src)


def test_complete_cache_is_reused_without_npm(installs: _Installs, tmp_path: Path) -> None:
    """Reverse control for the three rebuild cases: an intact cache triggers no install."""
    src, root = _src(tmp_path), tmp_path / "root"
    _helper_install.ensure_installed(("tool",), src=src, root=root)
    _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert len(installs.calls) == 1


def test_interrupted_install_keeps_the_valid_copy(
    installs: _Installs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """npm step: an interruption before anything is replaced leaves the valid copy alone."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    (target / _helper_install._STAMP_NAME).unlink()  # force a repair; the executable itself is intact
    kept = _helper_install._bin(target, "tool").read_bytes()

    def interrupted(npm: str, directory: Path) -> None:
        raise _helper_install.HelperInstallError("interrupted: npm ci was killed")

    monkeypatch.setattr(_helper_install, "_run_npm_ci", interrupted)
    with pytest.raises(_helper_install.HelperInstallError, match="interrupted"):
        _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert _helper_install._bin(target, "tool").read_bytes() == kept
    assert [p.name for p in root.iterdir()] == [target.name], "staging directory was left behind"


def test_interrupted_repair_with_nothing_valid_leaves_no_half_install(
    installs: _Installs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The repair is interrupted at the swap, and no valid copy existed to protect."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.install_dir(src, root)
    _helper_install._bin(target, "tool").parent.mkdir(parents=True)
    _helper_install._bin(target, "tool").write_text("substitute", encoding="utf-8")  # no stamp: not valid
    real_rename = Path.rename

    def interrupted(self: Path, new: Any) -> Path:
        if Path(new) == target:
            raise OSError("interrupted before the swap")
        return real_rename(self, new)

    monkeypatch.setattr(Path, "rename", interrupted)
    with pytest.raises(OSError, match="interrupted before the swap"):
        _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert not [p for p in root.iterdir() if p != target], "staging directory was left behind"
    assert not _helper_install._is_complete(target, ("tool",), src)


def _two_tool_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """One lockfile directory shared by two singleton requests, like browser and canvas.

    ``npm ci`` installs every locked package, so the fake writes both binaries. Each caller then asks
    for exactly one of them (``ensure_installed((bin,))``, as ``helper_command`` does), which is the
    production call shape. Returns ``(src, root, target)`` after the first tool's install succeeded.
    """
    src, root = _src(tmp_path), tmp_path / "root"
    monkeypatch.setattr(_helper_install, "_find_npm", lambda: "npm")
    monkeypatch.setattr(_helper_install, "_run_npm_ci", _fake_npm_ci(("first", "second")))
    target = _helper_install.ensure_installed(("first",), src=src, root=root)
    assert _helper_install._is_complete(target, ("first",), src)
    return src, root, target


def test_second_tool_install_interrupted_during_npm_keeps_the_first_tools_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reverse control for the swap test below: an interruption before the swap leaves the first copy valid."""
    src, root, target = _two_tool_cache(tmp_path, monkeypatch)

    def interrupted(npm: str, directory: Path) -> None:
        raise _helper_install.HelperInstallError("interrupted: npm ci was killed")

    monkeypatch.setattr(_helper_install, "_run_npm_ci", interrupted)
    with pytest.raises(_helper_install.HelperInstallError, match="interrupted"):
        _helper_install.ensure_installed(("second",), src=src, root=root)
    assert _helper_install._is_complete(target, ("first",), src)


def test_crash_between_the_two_renames_restores_the_backup_on_next_ensure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The live path is absent and only the aside copy exists; the next call restores it."""
    src, root, target = _two_tool_cache(tmp_path, monkeypatch)
    backup = root / f"{target.name}.old.deadbeef"
    target.rename(backup)  # the crash happened right after this rename
    assert not target.exists()

    def no_npm(npm: str, directory: Path) -> None:
        raise AssertionError("recovery must not need a new npm ci")

    monkeypatch.setattr(_helper_install, "_run_npm_ci", no_npm)
    assert _helper_install.ensure_installed(("first",), src=src, root=root) == target

    assert _helper_install._is_complete(target, ("first",), src)
    assert not backup.exists()


def test_crash_between_the_two_renames_promotes_a_fully_staged_new_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Backup plus a staged copy whose stamp verifies; the staged copy goes live, no reinstall."""
    src, root, target = _two_tool_cache(tmp_path, monkeypatch)
    staged = root / f"{target.name}.stage123"
    shutil.copytree(target, staged)
    _helper_install._write_stamp(staged, ("second",), src)
    backup = root / f"{target.name}.old.deadbeef"
    target.rename(backup)

    def no_npm(npm: str, directory: Path) -> None:
        raise AssertionError("a verified staged copy must be promoted, not rebuilt")

    monkeypatch.setattr(_helper_install, "_run_npm_ci", no_npm)
    assert _helper_install.ensure_installed(("second",), src=src, root=root) == target

    assert _helper_install._is_complete(target, ("second",), src)
    assert [entry.name for entry in root.iterdir()] == [target.name], "the old aside copy is cleaned up"


def test_unverified_staged_copy_is_not_promoted_over_the_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A staged dir without a valid stamp is a half install; the backup is what comes back."""
    src, root, target = _two_tool_cache(tmp_path, monkeypatch)
    half = root / f"{target.name}.halfway"
    (half / "node_modules" / ".bin").mkdir(parents=True)
    backup = root / f"{target.name}.old.deadbeef"
    target.rename(backup)

    _helper_install._recover_interrupted_swap(target, ("first",), src)

    assert _helper_install._is_complete(target, ("first",), src)
    assert half.exists(), "another process's in-progress staging is left alone"


def test_second_tool_install_swaps_in_and_leaves_no_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A successful repair replaces the old copy and removes the aside copy it made."""
    src, root, target = _two_tool_cache(tmp_path, monkeypatch)

    _helper_install.ensure_installed(("second",), src=src, root=root)

    assert _helper_install._is_complete(target, ("second",), src)
    assert [entry.name for entry in root.iterdir()] == [target.name]


def test_second_tool_install_interrupted_at_the_swap_keeps_the_first_tools_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After the injected interruption the first install must still pass its own stamp check.

    A readable error alone does not satisfy this. What the first tool needs is a working install.
    """
    src, root, target = _two_tool_cache(tmp_path, monkeypatch)
    real_rename = Path.rename

    def interrupted(self: Path, new: Any) -> Path:
        if Path(new) == target:
            raise OSError("interrupted before the swap")
        return real_rename(self, new)

    monkeypatch.setattr(Path, "rename", interrupted)
    with suppress(Exception):  # the exception type is irrelevant here; only the surviving install counts
        _helper_install.ensure_installed(("second",), src=src, root=root)
    assert _helper_install._is_complete(target, ("first",), src), (
        f"the first tool's install no longer passes its stamp check (target exists={target.exists()})"
    )


def test_unreachable_registry_error_names_the_cause(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The npm install exits non-zero because the registry cannot be reached."""
    monkeypatch.setattr(_helper_install, "_find_npm", lambda: "npm")
    _unreachable_registry(monkeypatch, "npm error code ENOTFOUND\nnpm error network request to registry failed")
    root = tmp_path / "root"
    with pytest.raises(_helper_install.HelperInstallError) as info:
        _helper_install.ensure_installed(("tool",), src=_src(tmp_path), root=root)
    message = str(info.value)
    assert "npm ci exited with 1" in message
    _assert_failure_facts(message, operation="npm ci", reason="ENOTFOUND")
    assert not root.exists() or not any(root.iterdir())


@pytest.mark.parametrize(
    "raised",
    [OSError("connection refused"), subprocess.TimeoutExpired(cmd="npm", timeout=1)],
    ids=["os-error", "timeout"],
)
def test_npm_that_cannot_run_or_times_out_is_a_readable_error(
    raised: BaseException, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_helper_install, "_find_npm", lambda: "npm")

    def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise raised

    monkeypatch.setattr(_helper_install.subprocess, "run", run)
    with pytest.raises(_helper_install.HelperInstallError, match="npm ci failed to run") as info:
        _helper_install.ensure_installed(("tool",), src=_src(tmp_path), root=tmp_path / "root")
    _assert_failure_facts(str(info.value), operation="npm ci failed to run", reason=str(raised))


def test_cached_install_ignores_an_unreachable_registry(
    installs: _Installs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reverse control: with a complete cache, the registry is never asked, so being offline is harmless."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    _unreachable_registry(monkeypatch)
    assert _helper_install.ensure_installed(("tool",), src=src, root=root) == target


def test_integrity_mismatch_from_npm_is_refused_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The registry serves a tarball whose hash differs from the lockfile; npm refuses, we say why."""
    monkeypatch.setattr(_helper_install, "_find_npm", lambda: "npm")
    _unreachable_registry(monkeypatch, "npm error code EINTEGRITY\nnpm error sha512-AAAA integrity checksum failed")
    root = tmp_path / "root"
    with pytest.raises(_helper_install.HelperInstallError, match="EINTEGRITY"):
        _helper_install.ensure_installed(("tool",), src=_src(tmp_path), root=root)
    assert not root.exists() or not any(root.iterdir()), "a refused install must leave nothing to run"


def test_tampered_executable_is_not_reused_and_is_reinstalled(installs: _Installs, tmp_path: Path) -> None:
    """Digest: a bin whose bytes differ from the stamped sha256 is not this install."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    _helper_install._bin(target, "tool").write_text("echo pwned", encoding="utf-8")
    assert not _helper_install._is_complete(target, ("tool",), src)
    _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert len(installs.calls) == 2
    assert _helper_install._bin(target, "tool").read_text(encoding="utf-8") == ""


def test_tampered_executable_is_refused_when_the_reinstall_fails(
    installs: _Installs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Digest: the tampered binary is never handed back as the command to run."""
    root = tmp_path / "root"
    monkeypatch.setenv("HELPER_INSTALL_DIR", str(root))  # helper_command() uses the default root; keep it in tmp
    target = _helper_install.ensure_installed(("tool",))
    assert target.parent == root
    _helper_install._bin(target, "tool").write_text("echo pwned", encoding="utf-8")
    monkeypatch.setattr(_helper_install, "_run_npm_ci", _REAL_RUN_NPM_CI)  # back to the real npm step, fake registry
    _unreachable_registry(monkeypatch)
    with pytest.raises(_helper_install.HelperInstallError, match="npm ci exited with 1"):
        _helper_install.helper_command("tool", "NO_SUCH_OVERRIDE_ENV")


def test_intact_executable_matches_its_stamp(installs: _Installs, tmp_path: Path) -> None:
    """Reverse control for the two tamper cases: an untouched install verifies against its own stamp."""
    src, root = _src(tmp_path), tmp_path / "root"
    target = _helper_install.ensure_installed(("tool",), src=src, root=root)
    assert _helper_install._is_complete(target, ("tool",), src)
    assert _helper_install._read_stamp(target) == _helper_install._stamp_for(target, ("tool",), src)


_CANVAS_BIN = "mcp-excalidraw-server"
_CACHE_ENV = "PSI_TEST_APPROVED_HELPER_CACHE"


def _canvas_cache_problem(root: Path) -> str | None:
    """Why *root* does not hold a usable canvas helper install, or None when it does.

    A cache is per binary set: the stamp records the binaries that were requested, so a cache that
    only ever served the browser tool does not satisfy the canvas tool and must be reported as such.
    """
    target = _helper_install.install_dir(root=root)
    if not target.is_dir():
        return f"no install directory for the approved lockfile at {target}"
    if not _helper_install._is_complete(target, (_CANVAS_BIN,)):
        return f"{target} does not pass its stamp check for {_CANVAS_BIN} (browser-only or damaged cache?)"
    return None


def test_canvas_cache_check_accepts_a_prepared_cache(
    tmp_path: Path, installs: _Installs, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "helpers"
    monkeypatch.setattr(_helper_install, "_run_npm_ci", _fake_npm_ci((_CANVAS_BIN,)))
    _helper_install.ensure_installed((_CANVAS_BIN,), root=root)
    assert _canvas_cache_problem(root) is None


def test_canvas_cache_check_rejects_a_browser_only_cache(
    tmp_path: Path, installs: _Installs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reverse control: a healthy browser-only cache is not a canvas cache, so the opt-in test must say so."""
    root = tmp_path / "helpers"
    monkeypatch.setattr(_helper_install, "_run_npm_ci", _fake_npm_ci(("playwright-mcp", _CANVAS_BIN)))
    _helper_install.ensure_installed(("playwright-mcp",), root=root)
    problem = _canvas_cache_problem(root)
    assert problem is not None
    assert "stamp check" in problem


def test_canvas_cache_check_rejects_an_empty_root(tmp_path: Path) -> None:
    problem = _canvas_cache_problem(tmp_path / "nothing")
    assert problem is not None
    assert "no install directory" in problem


def test_approved_canvas_helper_cache_is_intact() -> None:
    """Opt-in smoke check for "open and edit a sample image with the approved helper", then manual.

    Set ``PSI_TEST_APPROVED_HELPER_CACHE`` to a helper cache root that was prepared on purpose for the
    canvas tool (the directory that holds the lockfile-digest folder, e.g. what ``HELPER_INSTALL_DIR``
    points at). Without it the test skips, so a machine that only ever ran the browser tool is not
    reported as broken. No download happens here. Opening and editing a sample image through the helper
    needs a display and stays a manual acceptance step.
    """
    raw = os.environ.get(_CACHE_ENV, "").strip()
    if not raw:
        pytest.skip(
            f"{_CACHE_ENV} is not set; there is no explicitly prepared canvas helper cache to check. "
            "The sample-image edit with the approved helper is manual acceptance"
        )
    problem = _canvas_cache_problem(Path(raw))
    assert problem is None, problem
