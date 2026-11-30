"""Tests for ``scripts/probe_frozen_workspace_imports.py``, the artifact layer of the packaging check.

1. ``collect_flags()`` decides the probe's build flags. Stripping too many makes the probe a different
   collection than the main executable, so its pass proves nothing about it.
2. ``probe()``'s non-zero exit is the check itself; if it always returned 0 the layer would do nothing.

The script is loaded by path with importlib.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO_ROOT / "scripts" / "probe_frozen_workspace_imports.py"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "pyinstaller.yml"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("probe_frozen_workspace_imports", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load()


def _production_flags() -> str:
    data = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return data["jobs"]["pyinstaller"]["env"]["PYINSTALLER_COMMON_FLAGS"]


def test_collect_flags_drops_only_naming_and_data() -> None:
    raw = (
        "--onefile --name psi-agent --distpath pyinstaller-dist "
        "--add-data src/a/dist:a/dist --add-data src/b:b "
        "--collect-submodules psi_agent --hidden-import sqlite3"
    )
    assert probe.collect_flags(raw) == "--collect-submodules psi_agent --hidden-import sqlite3"


def test_collect_flags_keeps_every_collection_flag_from_production() -> None:
    """The probe's collection flags match the main executable's; one missing and it proves nothing."""
    raw = _production_flags()
    stripped = probe.collect_flags(raw).split()
    original = raw.split()

    kept = [t for t in original if t.startswith(("--collect-submodules", "--hidden-import"))]
    for flag in kept:
        assert flag in stripped
    # Every collection flag and its value stays
    assert original.count("--collect-submodules") == stripped.count("--collect-submodules")
    assert original.count("--hidden-import") == stripped.count("--hidden-import")
    # --add-data and its value (a path with a colon) are stripped together, leaving no bare path
    assert "--add-data" not in stripped
    assert not [t for t in stripped if ":" in t and "/" in t]


def test_collect_flags_strips_add_data_values_not_just_the_flag() -> None:
    """``--add-data`` is stripped with its value.

    Dropping only the flag leaves ``src/...:...`` on the command line, which PyInstaller takes as a second
    entry script, with an error that has nothing to do with packaging.
    """
    raw = "--add-data src/psi_agent/i18n:psi_agent/i18n --collect-submodules psi_agent"
    assert probe.collect_flags(raw) == "--collect-submodules psi_agent"


def test_collect_flags_mode_needs_the_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing environment variable is an error exit, not an empty string.

    Empty flags would build a probe that collects nothing; it would always report missing modules, and
    someone might loosen the check to make it pass.
    """
    monkeypatch.delenv("PYINSTALLER_COMMON_FLAGS", raising=False)
    assert probe.main(["--collect-flags"]) == 1


def test_collect_flags_error_survives_cp1252_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """That error goes to stderr and must encode under cp1252 too.

    ``--collect-flags`` does not go through ``probe()``, so switching only stdout left stderr on cp1252,
    and the real cause was buried under an encoding traceback.
    """
    monkeypatch.delenv("PYINSTALLER_COMMON_FLAGS", raising=False)

    with capsys.disabled():
        buf = io.BytesIO()
        cp1252 = io.TextIOWrapper(buf, encoding="cp1252", newline="")
        monkeypatch.setattr(sys, "stderr", cp1252)
        try:
            rc = probe.main(["--collect-flags"])
        finally:
            cp1252.flush()

    assert rc == 1
    # The arrow (U+2192) is the point: cp1252 cannot encode it, unlike the em dash, so removing the
    # switch to UTF-8 makes this fail.
    assert "PYINSTALLER_COMMON_FLAGS is empty →" in buf.getvalue().decode("utf-8")


def test_collect_flags_mode_prints_stripped_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PYINSTALLER_COMMON_FLAGS", "--onefile --collect-submodules psi_agent")
    assert probe.main(["--collect-flags"]) == 0
    assert capsys.readouterr().out.strip() == "--collect-submodules psi_agent"


def test_required_list_covers_the_known_gaps() -> None:
    """The list includes the two external modules that are easy to leave out, plus the kernel module."""
    assert "sqlite3" in probe.REQUIRED  # Fusion Memory storage
    assert "wave" in probe.REQUIRED  # speech-to-text
    assert "psi_agent.tools" in probe.REQUIRED  # reached only through system.py, invisible to analysis


def test_required_modules_are_actually_imported_by_the_workspace() -> None:
    """Every external module in the list is really imported by a pack; otherwise it is a made-up failing entry."""
    workspace = _REPO_ROOT / "agents" / "desktop"
    sources = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in workspace.rglob("*.py"))
    for name in ("sqlite3", "wave"):
        assert f"import {name}" in sources, f"{name} 在清单里但 workspace 不导入它"


def test_allowed_missing_entries_carry_a_reason() -> None:
    """Every exemption states its reason; unexplained exemptions turn into a list of known gaps."""
    assert probe.ALLOWED_MISSING
    for name, reason in probe.ALLOWED_MISSING.items():
        assert reason.strip(), f"{name} 的豁免没写理由"
        assert name not in probe.REQUIRED, f"{name} 既在必需清单又在豁免清单里"


def test_probe_passes_in_this_interpreter() -> None:
    """All green in the source environment. This is not an artifact-layer result: sqlite3 is always present
    here, and only the frozen executable can answer (the script prints a ::warning:: saying so).
    """
    assert probe.probe() == 0


def test_probe_warns_when_not_frozen(capsys: pytest.CaptureFixture[str]) -> None:
    """Outside a frozen build the script says the result is not an artifact-layer conclusion."""
    probe.probe()
    assert "::warning::" in capsys.readouterr().out


def test_probe_reports_failure_for_a_missing_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check stops a missing module only through this non-zero exit."""
    monkeypatch.setattr(probe, "REQUIRED", ("definitely_not_a_real_module_xyz",))
    assert probe.probe() == 1


def test_workflow_runs_the_probe_after_compile() -> None:
    """The workflow's probe step comes after compile; it builds a second executable."""
    data = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    steps = data["jobs"]["pyinstaller"]["steps"]
    names = [step.get("name") or step.get("run", "") for step in steps]
    compile_at = next(i for i, n in enumerate(names) if "uv run pyinstaller --log-level DEBUG" in n)
    probe_at = next(i for i, n in enumerate(names) if "frozen bundle" in n)
    source_at = next(i for i, n in enumerate(names) if "covered by packaging flags" in n)
    # The source layer runs before compile (no ten-minute build when coverage is missing), the artifact layer after.
    assert source_at < compile_at < probe_at
