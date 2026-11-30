"""scripts/check_license_exceptions.py: exit codes 0 / 1 / 3 and the output shape.

Same three-way contract as ``check_sensitive_content.py``: 0 clean, 1 violation or
invalid input, 3 nothing wrong but an exception still awaits the publisher. Each case
builds a small repository (a rendered THIRD_PARTY_NOTICES.md plus an exceptions file)
in ``tmp_path`` and runs the CLI's ``main`` on it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_license_exceptions", REPO / "scripts" / "check_license_exceptions.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_license_exceptions"] = module
    spec.loader.exec_module(module)
    return module


cle = _load()
# The CLI module has imported the generator (inserting ``scripts/`` on sys.path), and the
# fixtures below render notices with it, so there is one copy of the table format.
gen = cle.gen

PENDING_REASON = "pending-publisher-decision: not decided yet"


def _repo(root: Path, python_license: str, exceptions: str = "") -> Path:
    """A repository whose only python dependency has ``python_license``."""
    notices = gen.Notices(
        python=(gen.PythonRow("dep", "1.0", python_license, "License", gen.SCOPE_RUNTIME, "uv.lock"),),
        npm=(gen.NpmRow("pkg", "1.0", "MIT"),),
        assets=(gen.AssetRow("docs/a.png", "image", "own", "MIT"),),
    )
    (root / "packaging").mkdir(parents=True)
    (root / "THIRD_PARTY_NOTICES.md").write_text(gen.render(notices), encoding="utf-8")
    (root / "packaging" / "license-exceptions.toml").write_text(exceptions, encoding="utf-8")
    return root


def _exception(license_text: str, reason: str) -> str:
    return f'[[exception]]\nsection = "python"\nname = "dep"\nlicense = "{license_text}"\nreason = "{reason}"\n'


def test_clean_repository_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "r", "MIT")
    assert cle.main(["--repo", str(root)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "summary: 0 unregistered, 0 stale, 0 pending"


def test_decided_exception_exits_zero(tmp_path: Path) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only", _exception("AGPL-3.0-only", "接受: 发布者已确认"))
    assert cle.main(["--repo", str(root)]) == 0


def test_pending_exception_exits_three(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only", _exception("AGPL-3.0-only", PENDING_REASON))
    assert cle.main(["--repo", str(root)]) == 3
    lines = capsys.readouterr().out.splitlines()
    assert "PENDING  exceptions#1: python:dep" in lines
    assert lines[-1] == "summary: 0 unregistered, 0 stale, 1 pending"


def test_unregistered_denied_license_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only")
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  python:dep: AGPL-3.0-only" in out
    assert out.splitlines()[-1] == "summary: 1 unregistered, 0 stale, 0 pending"


def test_violation_beside_pending_exits_one_and_reports_both(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # dep is denied and unregistered; the pending entry is for a package that is not there.
    other = '[[exception]]\nsection = "npm"\nname = "other"\nlicense = "SSPL-1.0"\nreason = "' + PENDING_REASON + '"\n'
    root = _repo(tmp_path / "r", "GPL-3.0-only", other)
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  python:dep: GPL-3.0-only" in out
    assert "PENDING  exceptions#1: npm:other" in out
    assert out.splitlines()[-1] == "summary: 1 unregistered, 1 stale, 1 pending"


def test_stale_exception_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "r", "MIT", _exception("AGPL-3.0-only", "接受: 已不适用"))
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  stale exception (matches nothing): exceptions#1: python:dep" in out


def test_exception_without_reason_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only", _exception("AGPL-3.0-only", " "))
    assert cle.main(["--repo", str(root)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_missing_input_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cle.main(["--repo", str(tmp_path)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_notices_that_parse_to_nothing_exit_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An empty table is an empty check, not a clean one."""
    (tmp_path / "packaging").mkdir()
    (tmp_path / "THIRD_PARTY_NOTICES.md").write_text("# nothing\n", encoding="utf-8")
    (tmp_path / "packaging" / "license-exceptions.toml").write_text("", encoding="utf-8")
    assert cle.main(["--repo", str(tmp_path)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_the_real_repository_has_no_pending_exception(capsys: pytest.CaptureFixture[str]) -> None:
    assert cle.main([]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "summary: 0 unregistered, 0 stale, 0 pending"


# --- malformed records never approve, errors name no value ------------------------------

CANARY = "leak-canary-7f3a"


@pytest.mark.parametrize(
    "exceptions",
    [
        # The pending marker inside an array would stringify to something that does not
        # start with it, so the entry would read as decided.
        f'[[exception]]\nsection = "python"\nname = "dep"\nlicense = "AGPL-3.0-only"\nreason = ["{PENDING_REASON}"]\n',
        '[[exception]]\nsection = "python"\nname = "dep"\nlicense = "AGPL-3.0-only"\nreason = 7\n',
        '[[exception]]\nsection = "python"\nname = ["dep"]\nlicense = "AGPL-3.0-only"\nreason = "ok"\n',
        '[[exception]]\nsection = "python"\nlicense = "AGPL-3.0-only"\nreason = "ok"\n',
        '[[exception]]\nsection = ""\nname = "dep"\nlicense = "AGPL-3.0-only"\nreason = "ok"\n',
        f'[exception]\nsection = "python"\nname = "dep"\nlicense = "AGPL-3.0-only"\nreason = "{CANARY}"\n',
        f'exception = "{CANARY}"\n',
        "exception = [1]\n",
    ],
    ids=[
        "reason-array",
        "reason-int",
        "name-array",
        "name-missing",
        "section-empty",
        "exception-table",
        "exception-string",
        "entry-not-a-table",
    ],
)
def test_malformed_exception_records_exit_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], exceptions: str
) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only", exceptions)
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert CANARY not in out
    assert out.splitlines()[-1] == "summary: did not complete (invalid exceptions), pending unknown"


def test_leading_whitespace_does_not_hide_a_pending_exception(tmp_path: Path) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only", _exception("AGPL-3.0-only", f"  {PENDING_REASON}"))
    assert cle.main(["--repo", str(root)]) == 3


def test_an_unreadable_notices_file_still_lists_pending_exceptions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path / "r", "AGPL-3.0-only", _exception("AGPL-3.0-only", PENDING_REASON))
    (root / "THIRD_PARTY_NOTICES.md").unlink()
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "PENDING  exceptions#1: python:dep" in out
    assert out.splitlines()[-1] == "summary: did not complete (input error), 1 pending"


def test_an_empty_table_also_says_it_did_not_finish(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "packaging").mkdir()
    (tmp_path / "THIRD_PARTY_NOTICES.md").write_text("# nothing\n", encoding="utf-8")
    (tmp_path / "packaging" / "license-exceptions.toml").write_text("", encoding="utf-8")
    assert cle.main(["--repo", str(tmp_path)]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "summary: did not complete (input error), 0 pending"


def test_a_control_character_in_a_name_cannot_forge_a_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    notices = gen.Notices(
        python=(gen.PythonRow("dep\x0bsummary: x", "1.0", "AGPL-3.0-only", "License", gen.SCOPE_RUNTIME, "uv.lock"),),
        npm=(gen.NpmRow("pkg", "1.0", "MIT"),),
        assets=(gen.AssetRow("docs/a.png", "image", "own", "MIT"),),
    )
    root = tmp_path / "r"
    (root / "packaging").mkdir(parents=True)
    (root / "THIRD_PARTY_NOTICES.md").write_text(gen.render(notices), encoding="utf-8")
    (root / "packaging" / "license-exceptions.toml").write_text("", encoding="utf-8")
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "\x0b" not in out
    assert [line for line in out.splitlines() if line.startswith("summary:")] == [out.splitlines()[-1]]


# --- any ValueError from the parser is an input error -----------------------------------


def test_a_toml_value_error_is_an_invalid_input_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """tomllib raises a plain ValueError for an integer past Python's digit limit."""
    body = _exception("AGPL-3.0-only", "ok") + "n = " + "9" * 5000 + "\n"
    root = _repo(tmp_path / "r", "AGPL-3.0-only", body)
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "9" * 20 not in out
    assert out.splitlines()[-1] == "summary: did not complete (invalid exceptions), pending unknown"


def test_a_pending_exception_with_an_identifier_shaped_name_prints_it_escaped_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Package names are public metadata, so they stay readable; control characters are escaped."""
    body = (
        '[[exception]]\nsection = "python"\nname = "dep\\u000bx"\nlicense = "AGPL-3.0-only"\n'
        f'reason = "{PENDING_REASON}"\n'
    )
    root = _repo(tmp_path / "r", "AGPL-3.0-only", body)
    assert cle.main(["--repo", str(root)]) in {1, 3}
    assert "\x0b" not in capsys.readouterr().out


# --- the repo root never reaches the output ---------------------------------------------


def test_a_repo_root_with_an_identifier_shaped_name_is_not_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / ("zhangsan" + "@" + "company.cn")
    root.mkdir()
    assert cle.main(["--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "company.cn" not in out and str(tmp_path) not in out
    assert "ERROR exceptions: FileNotFoundError reading" in out
