"""Tests for ``scripts/check_pyinstaller_workspace_imports.py``.

A pack's ``system.py`` is exec'd by path at runtime, so it is outside PyInstaller's static import graph.
A kernel module it imports may not be bundled; the import then fails, ``system_after_turn`` becomes a
no-op and Fusion Memory ingests nothing, with no warning. The check works only through a non-zero
exit, so each failing case is tested; testing only that today's config passes would test nothing.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_pyinstaller_workspace_imports.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_pyinstaller_workspace_imports", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


chk = _load()


def _write_system(tmp_path: Path, body: str, pack: str = "desktop") -> Path:
    path = tmp_path / "agents" / pack / "systems" / "system.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_finds_module_level_and_nested_imports(tmp_path: Path) -> None:
    """Imports are found at module level, inside TYPE_CHECKING blocks and inside function bodies.

    The real ``system.py`` has all three. A deferred import with a missing module fails only when
    called, which is harder to notice than a load-time failure.
    """
    path = _write_system(
        tmp_path,
        "from psi_agent.session._compaction import compact_history\n"
        "import psi_agent.session.prompt_budget\n"
        "if TYPE_CHECKING:\n"
        "    from psi_agent.session.history_display import message_kind\n"
        "def f():\n"
        "    from psi_agent.session.runtime_context import get_agent\n",
    )
    assert chk._imported_kernel_modules(path) == {
        "psi_agent.session._compaction",
        "psi_agent.session.prompt_budget",
        "psi_agent.session.history_display",
        "psi_agent.session.runtime_context",
    }


def test_ignores_non_kernel_and_relative_imports(tmp_path: Path) -> None:
    """Sibling modules and third-party packages are not listed; this flag is not responsible for them.

    A same-prefix package such as ``psi_agentx`` is excluded too, or the list would name entries that
    do not exist in the bundle and the check would always fail.
    """
    path = _write_system(
        tmp_path,
        "from prompt_sections import CONTEXT_FILE_ORDER\n"
        "from . import sibling\n"
        "from .relative import thing\n"
        "import anyio\n"
        "import psi_agentx.other\n"
        "from psi_agent import cli\n",
    )
    assert chk._imported_kernel_modules(path) == {"psi_agent"}


def test_wholesale_flag_covers_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_system(tmp_path, "from psi_agent.session._compaction import compact_history\n")
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(chk, "WORKFLOW", _workflow_at(tmp_path, "--collect-submodules psi_agent\n--onefile"))
    assert chk.main([]) == 0


def test_missing_coverage_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only third-party --collect-submodules flags, none for psi_agent, fails."""
    _write_system(tmp_path, "from psi_agent.session._compaction import compact_history\n")
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        chk, "WORKFLOW", _workflow_at(tmp_path, "--collect-submodules any_llm\n--collect-submodules mcp")
    )
    assert chk.main([]) == 1
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "psi_agent.session._compaction" in out


def test_hidden_import_fallback_counts_per_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Falling back to --hidden-import per module passes only when every module is covered."""
    _write_system(
        tmp_path,
        "from psi_agent.session._compaction import compact_history\n"
        "from psi_agent.session.prompt_budget import PromptBudget\n",
    )
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)

    monkeypatch.setattr(chk, "WORKFLOW", _workflow_at(tmp_path, "--hidden-import psi_agent.session._compaction"))
    assert chk.main([]) == 1
    assert "psi_agent.session.prompt_budget" in capsys.readouterr().out

    monkeypatch.setattr(
        chk,
        "WORKFLOW",
        _workflow_at(
            tmp_path,
            "--hidden-import psi_agent.session._compaction\n--hidden-import psi_agent.session.prompt_budget",
            name="flags2.yml",
        ),
    )
    assert chk.main([]) == 0


def test_prefix_collision_is_not_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--collect-submodules psi_agent_extras`` does not cover ``psi_agent``; a substring match would."""
    _write_system(tmp_path, "from psi_agent.session._compaction import compact_history\n")
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(chk, "WORKFLOW", _workflow_at(tmp_path, "--collect-submodules psi_agent_extras"))
    assert chk.main([]) == 1


def test_yaml_folding_is_collapsed_before_matching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A flag and its package split across lines of the YAML folded block are still recognized.

    ``PYINSTALLER_COMMON_FLAGS`` is a ``>-`` block; without folding, the two words of
    ``--collect-submodules psi_agent`` are not adjacent in the source.
    """
    _write_system(tmp_path, "from psi_agent.session._compaction import compact_history\n")
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)
    workflow = tmp_path / "folded.yml"
    workflow.write_text(
        "    env:\n      FLAGS: >-\n        --onefile\n        --collect-submodules\n        psi_agent\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(chk, "WORKFLOW", workflow)
    assert chk.main([]) == 0


def test_no_system_files_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding no system.py fails: a wrong glob would otherwise make the check vanish silently."""
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(chk, "WORKFLOW", _workflow_at(tmp_path, "--collect-submodules psi_agent"))
    assert chk.main([]) == 1


def test_system_without_kernel_imports_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Files found but no kernel import in them also fails; both real system.py files have some."""
    _write_system(tmp_path, "import anyio\n")
    monkeypatch.setattr(chk, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(chk, "WORKFLOW", _workflow_at(tmp_path, "--collect-submodules psi_agent"))
    assert chk.main([]) == 1


def _workflow_at(tmp_path: Path, flags: str, name: str = "flags.yml") -> Path:
    path = tmp_path / name
    path.write_text(flags, encoding="utf-8")
    return path


def test_repo_state_passes() -> None:
    """The repository's real config passes; changing the flags without a pack dependency fails."""
    assert chk.main([]) == 0


def test_survives_cp1252_stdout(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The repository config still returns 0 with a cp1252 stdout.

    On a Windows runner the first non-ASCII print raised UnicodeEncodeError and failed the packaging job
    before PyInstaller ran, though the flags were complete. A real cp1252 buffer reproduces it.
    """
    with capsys.disabled():
        buf = io.BytesIO()
        cp1252 = io.TextIOWrapper(buf, encoding="cp1252", newline="")
        monkeypatch.setattr(sys, "stdout", cp1252)
        try:
            rc = chk.main([])
        finally:
            cp1252.flush()

    assert rc == 0
    # After reconfigure the bytes are UTF-8. The arrow matters: it is a character cp1252 cannot encode,
    # unlike the em dash, so removing the switch to UTF-8 makes this fail.
    assert "is in the flags →" in buf.getvalue().decode("utf-8")


def test_repo_systems_include_the_module_that_broke_1_0_14() -> None:
    """The scanned list includes the compaction module.

    Bound to the real file, not built input, so a change to ``SYSTEM_GLOB`` or the pack layout fails
    here. ``system.py`` imports the public ``psi_agent.compaction``, and the scanner reads import text,
    so that is the name expected. What bundles the private ``_compaction`` is
    ``--collect-submodules psi_agent``; this test guards that every kernel name in ``system.py`` is seen
    and covered.
    """
    systems = sorted(chk.REPO_ROOT.glob(chk.SYSTEM_GLOB))
    assert systems
    found: set[str] = set()
    for path in systems:
        found |= chk._imported_kernel_modules(path)
    assert "psi_agent.compaction" in found
