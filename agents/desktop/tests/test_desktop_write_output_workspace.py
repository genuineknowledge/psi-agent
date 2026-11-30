"""Desktop writers must land deliverables in the session workspace — never the package.

The failure shape these tests pin: a bare output name such as ``write_excel("a.xlsx")``
resolved against the tool process cwd, which is the agent package, so deliverables
landed in version-controlled pack files instead of the user's workspace.

Bare/relative output paths resolve under the session workspace, the success message
reports the resolved path, and absolute paths into the agent package are refused
outright (for ``write`` / ``edit`` as well as the document writers). With unbound
ContextVars the two roots collapse, so the guard deliberately allows the write
(single-root use).
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

from psi_agent import runtime_context

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = WORKSPACE_ROOT / "tools"
AGENT_DIR = TOOLS_DIR.parent  # agents/desktop — version-controlled, must stay clean
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

write = importlib.import_module("write")
edit = importlib.import_module("edit")
excel = importlib.import_module("write_excel")
word = importlib.import_module("write_word")
paths = importlib.import_module("_runtime_paths")

pytestmark = pytest.mark.asyncio

ROWS = '[["Name", "Score"], ["Alice", 92], ["Bob", 88]]'
BLOCKS = [{"type": "paragraph", "text": "报告正文"}]


async def _in_session(ws: Path, call):
    """Run one tool call exactly as a Session turn does: workspace and agent
    package bound apart on the runtime ContextVars."""
    with runtime_context.path_scope(workspace=str(ws), agent=str(AGENT_DIR)):
        return await call()


async def test_write_bare_name_lands_in_workspace(tmp_path) -> None:
    result = await _in_session(tmp_path, lambda: write.write("note.txt", "hello"))
    assert "[OK]" in result, result
    assert str(tmp_path) in result, "success message must report the resolved workspace path"
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello"


async def test_unbound_context_is_standalone_and_allows_writes(tmp_path) -> None:
    """No agent ContextVar = single-root/standalone use; the guard must stay open."""
    assert paths.refuse_agent_write(str(AGENT_DIR / "stray.txt")) is None


async def test_same_bound_root_allows_writes(tmp_path) -> None:
    """Both roots configured to one directory is a legitimate single-root setup."""
    with runtime_context.path_scope(workspace=str(tmp_path), agent=str(tmp_path)):
        result = await write.write("note.txt", "hello")
    assert "[OK]" in result, result
    assert (tmp_path / "note.txt").is_file()


@pytest.mark.skipif(os.name != "nt", reason="path case-insensitivity is Windows-specific")
async def test_case_different_roots_still_count_as_the_same_root(tmp_path) -> None:
    """``C:\\X`` and ``c:\\x`` are one directory; this must not turn into a refusal."""
    with runtime_context.path_scope(workspace=str(tmp_path), agent=str(tmp_path).upper()):
        result = await write.write("note.txt", "hello")
    assert "[OK]" in result, result
    assert (tmp_path / "note.txt").is_file()


async def test_write_relative_subdir_resolves_under_workspace(tmp_path) -> None:
    await _in_session(tmp_path, lambda: write.write("out/note.txt", "hello"))
    assert (tmp_path / "out" / "note.txt").is_file()


async def test_write_refuses_agent_package_dir(tmp_path) -> None:
    poisoned = AGENT_DIR / "stray-output.txt"
    result = await _in_session(tmp_path, lambda: write.write(str(poisoned), "nope"))
    assert "[Error]" in result and "agent package" in result, result
    assert not poisoned.exists(), "the package dir must stay clean"


async def test_edit_bare_name_resolves_under_workspace(tmp_path) -> None:
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    result = await _in_session(tmp_path, lambda: edit.edit("note.txt", "hello", "bye"))
    assert "[OK]" in result, result
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "bye"


async def test_edit_refuses_agent_package_dir(tmp_path) -> None:
    poisoned = AGENT_DIR / "stray-edit.txt"
    result = await _in_session(tmp_path, lambda: edit.edit(str(poisoned), "a", "b"))
    assert "[Error]" in result and "agent package" in result, result
    assert not poisoned.exists()


async def test_write_excel_bare_name_lands_in_workspace(tmp_path) -> None:
    result = await _in_session(tmp_path, lambda: excel.write_excel("report.xlsx", ROWS))
    assert "[OK]" in result, result
    assert str(tmp_path) in result, "success message must report the resolved workspace path"
    assert (tmp_path / "report.xlsx").is_file()


async def test_write_excel_adds_extension_then_resolves(tmp_path) -> None:
    await _in_session(tmp_path, lambda: excel.write_excel("report", ROWS))
    assert (tmp_path / "report.xlsx").is_file()


async def test_write_excel_relative_subdir_resolves_under_workspace(tmp_path) -> None:
    await _in_session(tmp_path, lambda: excel.write_excel("out/report.xlsx", ROWS))
    assert (tmp_path / "out" / "report.xlsx").is_file()


async def test_write_excel_absolute_path_outside_package_used_as_is(tmp_path) -> None:
    outside = tmp_path / "elsewhere" / "r.xlsx"
    result = await _in_session(tmp_path, lambda: excel.write_excel(str(outside), ROWS))
    assert "[OK]" in result, result
    assert outside.is_file()


async def test_write_excel_refuses_agent_package_dir(tmp_path) -> None:
    poisoned = AGENT_DIR / "stray-output.xlsx"
    result = await _in_session(tmp_path, lambda: excel.write_excel(str(poisoned), ROWS))
    assert "[Error]" in result and "agent package" in result, result
    assert not poisoned.exists(), "the package dir must stay clean"


async def test_write_word_bare_name_lands_in_workspace(tmp_path) -> None:
    result = await _in_session(tmp_path, lambda: word.write_word("report.docx", BLOCKS))
    assert "[OK]" in result, result
    assert str(tmp_path) in result, "success message must report the resolved workspace path"
    assert (tmp_path / "report.docx").is_file()


async def test_write_word_relative_subdir_resolves_under_workspace(tmp_path) -> None:
    await _in_session(tmp_path, lambda: word.write_word("docs/report.docx", BLOCKS))
    assert (tmp_path / "docs" / "report.docx").is_file()


async def test_write_word_refuses_agent_package_dir(tmp_path) -> None:
    poisoned = AGENT_DIR / "stray-output.docx"
    result = await _in_session(tmp_path, lambda: word.write_word(str(poisoned), BLOCKS))
    assert "[Error]" in result and "agent package" in result, result
    assert not poisoned.exists()


async def test_write_word_from_markdown_resolves_source_and_output(tmp_path) -> None:
    (tmp_path / "draft.md").write_text("# 标题\n\n正文段落", encoding="utf-8")

    async def run() -> str:
        return await word.write_word_from_markdown("draft.md", "final.docx")

    result = await _in_session(tmp_path, run)
    assert "[OK]" in result, result
    assert (tmp_path / "final.docx").is_file()
