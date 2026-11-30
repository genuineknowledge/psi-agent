"""``scripts/coverage_report.py`` counts per OS and fails loudly.

The script lives under ``scripts/`` (not a package), so it is loaded by path.
The exit-code cases go through a real
subprocess, because the release gate depends on the exit code and nothing else.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "coverage_report.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("coverage_report", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["coverage_report"] = module
    spec.loader.exec_module(module)
    return module


cr = _load()

_SOCK = "tests.psi_agent.test_sockets"


def _case(classname: str, name: str, outcome: str = "passed") -> str:
    inner = {
        "passed": "",
        "failed": '<failure message="boom">trace</failure>',
        "error": '<error message="setup">trace</error>',
        "skipped": '<skipped type="pytest.skip" message="nope" />',
    }[outcome]
    return f'<testcase classname="{classname}" name="{name}" time="0.1">{inner}</testcase>'


def _junit(path: Path, cases: list[str]) -> None:
    body = "".join(cases)
    path.write_text(
        f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">{body}</testsuite></testsuites>',
        encoding="utf-8",
    )


def _windows_ok(path: Path) -> None:
    _junit(
        path / "junit-windows.xml",
        [
            _case(_SOCK, "test_named_pipe_round_trip_on_windows[asyncio]"),
            _case(_SOCK, "test_resolve_named_pipe_on_windows_ok[asyncio]"),
            _case(_SOCK, "test_resolve_named_pipe_off_windows_raises_clear_error[asyncio]"),
            _case("tests.a", "test_x", "failed"),
            _case("tests.a", "test_y", "skipped"),
        ],
    )


def _macos_ok(path: Path) -> None:
    _junit(path / "junit-macos.xml", [_case("tests.a", "test_x"), _case("tests.a", "test_z", "error")])


def _run(reports: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(_SCRIPT), str(reports)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_counts_per_os(tmp_path: Path) -> None:
    # passed / failed / skipped / deselected per OS, Linux legs merged.
    _windows_ok(tmp_path)
    _macos_ok(tmp_path)
    nested = tmp_path / "junit-core"  # download-artifact puts each artifact in a subdirectory
    nested.mkdir()
    _junit(nested / "junit-core.xml", [_case("tests.a", "test_x"), _case("tests.a", "test_y")])
    _junit(tmp_path / "junit-desktop.xml", [_case("agents.t", "test_q", "skipped")])
    (tmp_path / "deselected-windows.json").write_text(
        json.dumps(["tests/integration/test_end_to_end.py::test_a", "tests/integration/test_end_to_end.py::test_b"]),
        encoding="utf-8",
    )

    records = cr.collect(tmp_path)

    win = records["windows"]
    assert (win.passed, win.failed, win.skipped, len(win.deselected)) == (3, 1, 1, 2)
    assert win.named_pipe_passed == 1  # constructor and ``off_windows`` do not count
    assert win.deselected_files == ["tests/integration/test_end_to_end.py"]
    mac = records["macos"]
    assert (mac.passed, mac.failed, mac.skipped) == (1, 1, 0)  # <error> counts as failed
    linux = records["linux"]
    assert (linux.passed, linux.failed, linux.skipped) == (2, 0, 1)
    assert cr.check(records) == ([], [])
    text = cr.render(records, [], [])
    assert "| windows | 3 | 1 | 1 | 2 |" in text
    assert "`tests/integration/test_end_to_end.py`" in text


def test_complete_record_exits_zero(tmp_path: Path) -> None:
    _windows_ok(tmp_path)
    _macos_ok(tmp_path)
    summary = tmp_path / "summary.md"
    out = tmp_path / "record.json"
    assert cr.main([str(tmp_path), "--summary", str(summary), "--json", str(out)]) == 0
    assert "Test coverage by OS" in summary.read_text(encoding="utf-8")
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["claimed_os"] == ["windows", "macos"]
    assert record["os"]["windows"]["named_pipe_passed"] == 1


def test_constructor_only_named_pipe_case_fails(tmp_path: Path) -> None:
    # A green constructor check never opens a pipe. It must not open the gate.
    _junit(
        tmp_path / "junit-windows.xml",
        [
            _case(_SOCK, "test_resolve_named_pipe_on_windows_ok[asyncio]"),
            _case(_SOCK, "test_named_pipe_round_trip_on_windows[asyncio]", "skipped"),
        ],
    )
    _macos_ok(tmp_path)
    result = _run(tmp_path)
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_zero_named_pipe_cases_fails(tmp_path: Path) -> None:
    # a Windows record without a passed named-pipe case proves nothing about
    # the transport the desktop product uses there.
    _junit(
        tmp_path / "junit-windows.xml",
        [
            _case(_SOCK, "test_resolve_named_pipe_off_windows_raises_clear_error[asyncio]"),
            _case(_SOCK, "test_named_pipe_round_trip_on_windows[asyncio]", "skipped"),
        ],
    )
    _macos_ok(tmp_path)
    result = _run(tmp_path)
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_missing_windows_junit_fails(tmp_path: Path) -> None:
    _macos_ok(tmp_path)
    result = _run(tmp_path)
    assert result.returncode != 0
    assert "missing junit for claimed OS: windows" in result.stderr


def test_missing_macos_junit_fails(tmp_path: Path) -> None:
    _windows_ok(tmp_path)
    result = _run(tmp_path)
    assert result.returncode != 0
    assert "missing junit for claimed OS: macos" in result.stderr
    assert "windows" not in result.stderr


def test_missing_linux_junit_is_only_noted(tmp_path: Path) -> None:
    # Linux is a dev / CI environment, not a claimed platform.
    _windows_ok(tmp_path)
    _macos_ok(tmp_path)
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "no Linux junit" in result.stdout
    assert "| linux | - |" in result.stdout


def test_unknown_leg_is_ignored(tmp_path: Path) -> None:
    _junit(tmp_path / "junit-unknown.xml", [_case("tests.a", "test_x")])
    assert cr.collect(tmp_path) == {}


# --- the exchange case itself must pass; skipped, failed and look-alikes do not ---
# The run on real Windows junit is manual; synthetic junit pins the rule here.

_EXCHANGE = "test_named_pipe_round_trip_on_windows[asyncio]"


def _gate(tmp_path: Path, windows_cases: list[str]) -> subprocess.CompletedProcess[str]:
    _junit(tmp_path / "junit-windows.xml", windows_cases)
    _macos_ok(tmp_path)
    return _run(tmp_path)


def test_skipped_exchange_case_fails_the_gate(tmp_path: Path) -> None:
    result = _gate(tmp_path, [_case(_SOCK, _EXCHANGE, "skipped"), _case("tests.a", "test_x")])
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_failed_exchange_case_fails_the_gate(tmp_path: Path) -> None:
    result = _gate(tmp_path, [_case(_SOCK, _EXCHANGE, "failed"), _case("tests.a", "test_x")])
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_errored_exchange_case_fails_the_gate(tmp_path: Path) -> None:
    result = _gate(tmp_path, [_case(_SOCK, _EXCHANGE, "error"), _case("tests.a", "test_x")])
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_same_name_in_another_class_is_not_the_exchange_test(tmp_path: Path) -> None:
    """Right test name, but the classname is not test_sockets, so it is not the exchange test."""
    result = _gate(tmp_path, [_case("tests.psi_agent.test_other", _EXCHANGE)])
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_lookalike_names_in_the_sockets_class_do_not_count(tmp_path: Path) -> None:
    """A name with named_pipe_round_trip_on_windows as prefix or suffix is not the exchange test itself."""
    result = _gate(
        tmp_path,
        [
            _case(_SOCK, "test_named_pipe_round_trip_on_windows_helper[asyncio]"),
            _case(_SOCK, "test_x_named_pipe_round_trip_on_windows_extra"),
            _case(_SOCK, "test_named_pipe_round_trip_off_windows[asyncio]"),
        ],
    )
    assert result.returncode != 0
    assert "0 passed named-pipe cases" in result.stderr


def test_one_passed_exchange_case_opens_the_gate(tmp_path: Path) -> None:
    """Reverse control: flipping only the exchange case to passed opens the gate."""
    result = _gate(tmp_path, [_case(_SOCK, _EXCHANGE), _case("tests.a", "test_x", "skipped")])
    assert result.returncode == 0, result.stderr
    assert "named-pipe" not in result.stderr


def test_exchange_case_without_param_suffix_also_counts(tmp_path: Path) -> None:
    """Reverse control: the pytest [param] suffix is optional; the exchange test without it still counts."""
    result = _gate(tmp_path, [_case(_SOCK, "test_named_pipe_round_trip_on_windows")])
    assert result.returncode == 0, result.stderr
