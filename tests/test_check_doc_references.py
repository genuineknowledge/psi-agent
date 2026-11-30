"""Tests for `scripts/check_doc_references.py`.

Every rule has a failing case: a check that can never fail is no check. The script is not in a
package, so it is loaded by path with importlib.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "check_doc_references.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_doc_references", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


chk = _load()

_FILES = [
    "README.md",
    "AGENTS.md",
    "src/psi_agent/cli.py",
    "src/psi_agent/session/AGENTS.md",
    "scripts/gen_legal_html.py",
    "tests/psi_agent/test_cli.py",
    "agents/desktop/README.md",
    "agents/desktop/docs/haibao-integration.md",
    "docs/assets/hero.jpg",
    "examples/a-simple-schedule/systems/system.py",
]

_CHOICES: dict[tuple[str, ...], set[str]] = {
    (): {"run", "ai", "session", "channel", "gateway-desktop"},
    ("channel",): {"repl", "cli", "telegram"},
}


def _help(args: tuple[str, ...]) -> set[str]:
    return _CHOICES.get(args, set())


def _run(tmp_path: Path, text: str, doc: str = "README.md") -> list[str]:
    target = tmp_path / doc
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    inv = chk.Inventory(_FILES)
    return [f"{f.kind}:{f.target}" for f in chk.check(tmp_path, inv, [doc], _help)]


def test_existing_path_is_not_reported(tmp_path: Path) -> None:
    assert _run(tmp_path, "见 `src/psi_agent/cli.py` 与 [指南](AGENTS.md)。\n") == []


def test_missing_path_is_reported(tmp_path: Path) -> None:
    assert _run(tmp_path, "见 `docs/missing.md`。\n") == ["missing:docs/missing.md"]


def test_missing_path_in_prose_and_link_is_reported(tmp_path: Path) -> None:
    """Paths are checked in bare prose and link targets, not only inside backticks."""
    found = _run(tmp_path, "跑 tests/integration/test_gateway.py 再看 [评测](tests/evals/router/README.md)\n")
    assert found == ["missing:tests/evals/router/README.md", "missing:tests/integration/test_gateway.py"]


def test_link_resolves_relative_to_document(tmp_path: Path) -> None:
    doc = "agents/desktop/README.md"
    assert _run(tmp_path, "[集成](docs/haibao-integration.md) [根](../../README.md)\n", doc) == []
    assert _run(tmp_path, "[缺](docs/absent.md)\n", doc) == ["missing:agents/desktop/docs/absent.md"]


def test_generated_path_is_not_reported(tmp_path: Path) -> None:
    assert _run(tmp_path, "构建后出现 `src/psi_agent/gateway/desktop/spa-v2/dist/index.html`。\n") == []


def test_every_generated_entry_names_its_producer() -> None:
    for path, producer in chk.GENERATED.items():
        assert producer.strip(), path


@pytest.mark.parametrize(
    "text",
    [
        "建一个 `examples/my-pack/tools/x.py`\uff08用户自建\uff09。\n",
        "建一个 `examples/my-pack/tools/x.py` (user-created).\n",
        "(用户自建)\n`examples/my-pack/tools/x.py`\n",
    ],
)
def test_user_created_marker_suppresses(tmp_path: Path, text: str) -> None:
    assert _run(tmp_path, text) == []


def test_user_created_marker_only_reaches_one_line_down(tmp_path: Path) -> None:
    text = "\uff08用户自建\uff09\n\n`examples/my-pack/tools/x.py`\n"
    assert _run(tmp_path, text) == ["missing:examples/my-pack/tools/x.py"]


def test_external_boundary_statement_suppresses(tmp_path: Path) -> None:
    assert _run(tmp_path, "本仓没有 `tests/integration/test_gateway.py`。\n") == []


def test_missing_script_in_fence_is_reported(tmp_path: Path) -> None:
    text = "```bash\nuv run python scripts/不存在.py --check\nuv run python scripts/gen_legal_html.py\n```\n"
    assert _run(tmp_path, text) == ["missing-script:scripts/不存在.py"]


def test_missing_pytest_target_is_reported_across_continuations(tmp_path: Path) -> None:
    text = (
        "```bash\n"
        "uv run pytest -o testpaths= \\\n"
        "  tests/psi_agent/test_cli.py::test_x \\\n"
        "  agents/example/tests/test_example_tools.py\n"
        "```\n"
    )
    assert _run(tmp_path, text) == ["missing-test:agents/example/tests/test_example_tools.py"]


def test_unknown_subcommand_is_reported(tmp_path: Path) -> None:
    text = "```bash\nuv run psi-agent 不存在的子命令 --x\npsi-agent channel nope\npsi-agent channel repl --y\n```\n"
    assert _run(tmp_path, text) == [
        "unknown-subcommand:psi-agent 不存在的子命令",
        "unknown-subcommand:psi-agent channel nope",
    ]


def test_options_after_psi_agent_are_not_subcommands(tmp_path: Path) -> None:
    assert _run(tmp_path, "```bash\nuv run psi-agent --help\n```\n") == []


def test_real_cli_choices_come_from_help_output() -> None:
    """tyro prints the parent help and exits 0 for an unknown subcommand, so read the choices, not the exit code."""
    assert {"run", "ai", "session", "channel", "gateway-desktop"} <= chk.cli_choices(())
    assert chk.cli_choices(("channel",)) == {"repl", "cli", "telegram"}
    assert chk.cli_choices(("ai",)) == set()


@pytest.mark.parametrize("tail", ["。", "\uff0c", "\uff1b", "\uff1a", "\uff09", "、"])
def test_full_width_punctuation_ends_a_path(tmp_path: Path, tail: str) -> None:
    assert _run(tmp_path, f"见 src/psi_agent/cli.py{tail}然后\n") == []
    assert _run(tmp_path, f"见 src/psi_agent/nope.py{tail}然后\n") == ["missing:src/psi_agent/nope.py"]


def test_line_number_suffix_is_not_part_of_the_path(tmp_path: Path) -> None:
    # The suffix is stripped before resolving, so a missing file is still "missing".
    assert _run(tmp_path, "`src/psi_agent/nope.py:12`\n") == ["missing:src/psi_agent/nope.py"]


def test_line_number_reference_to_a_repo_file_is_reported(tmp_path: Path) -> None:
    text = "`src/psi_agent/cli.py:12`, `src/psi_agent/cli.py:1,2,3`, [x](src/psi_agent/cli.py#L5)\n"
    assert sorted(_run(tmp_path, text)) == [
        "line-number:src/psi_agent/cli.py#L5",
        "line-number:src/psi_agent/cli.py:1,2,3",
        "line-number:src/psi_agent/cli.py:12",
    ]


def test_named_reference_is_not_a_line_number(tmp_path: Path) -> None:
    # Reverse control: the same file cited by name passes.
    assert _run(tmp_path, "`src/psi_agent/cli.py` 的 `main`\n") == []


def test_prose_inside_fence_is_not_path_checked(tmp_path: Path) -> None:
    assert _run(tmp_path, "```\nsrc/psi_agent/nope.py\n```\n") == []


def test_fence_with_info_string_does_not_close_block(tmp_path: Path) -> None:
    """CommonMark: a fence with an info string opens a block but cannot close one."""
    text = "```\nx\n```python\ny\n```\n`src/psi_agent/nope.py`\n"
    assert _run(tmp_path, text) == ["missing:src/psi_agent/nope.py"]


def test_shorthand_and_placeholders_are_not_checked(tmp_path: Path) -> None:
    text = "`session/AGENTS.md` `agents/<name>/tools/` `{appdata}/metrics/x.jsonl` `foo.py`\n"
    assert _run(tmp_path, text) == []


def test_from_repo_without_git_reads_the_inventory_not_the_disk(tmp_path: Path) -> None:
    """Without git the file set is the sdist inventory; tool dirs on disk (`.claude`, `.venv`) are not read."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("", encoding="utf-8")
    (tmp_path / ".claude" / "worktrees" / "x").mkdir(parents=True)
    (tmp_path / ".claude" / "worktrees" / "x" / "b.py").write_text("", encoding="utf-8")
    empty = hashlib.sha256(b"").hexdigest()
    (tmp_path / "SDIST-INVENTORY.txt").write_bytes(f"{empty}  src/a.py\n".encode())
    inv = chk.Inventory.from_repo(tmp_path)
    assert inv.files == {"src/a.py"}


def test_from_repo_without_git_or_inventory_refuses(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("", encoding="utf-8")
    with pytest.raises(chk.NoFilesFoundError, match="refusing to guess"):
        chk.Inventory.from_repo(tmp_path)


def test_repository_documents_have_no_findings() -> None:
    inv = chk.Inventory.from_repo(_REPO)
    findings = chk.check(_REPO, inv, chk.entry_documents(inv), chk.cli_choices)
    assert [str(f) for f in findings] == []


# Scanning zero documents must not pass: a renamed fixed entry document would otherwise drop out
# silently and the check would still exit 0.
def test_entry_documents_reports_a_vanished_fixed_document() -> None:
    """A fixed entry document missing from the repository is reported, not skipped."""
    inv = chk.Inventory({"README.md", "src/a.py"})
    missing = chk.missing_entry_documents(inv)
    assert "CONTRIBUTING.md" in missing
    assert "README.md" not in missing


def test_repository_has_every_fixed_entry_document() -> None:
    """Every fixed entry document exists in the repository today."""
    inv = chk.Inventory.from_repo(_REPO)
    assert chk.missing_entry_documents(inv) == []


def test_scanning_zero_documents_is_an_error(tmp_path: Path) -> None:
    """main() fails when there is nothing to scan."""
    assert chk.main(root=tmp_path) == 1
