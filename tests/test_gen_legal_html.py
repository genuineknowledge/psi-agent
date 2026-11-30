"""Parsing rules of ``scripts/gen_legal_html.py``.

Four rules that regress easily: where the table of contents ends (a repeated heading), tab-separated
tables, bold pass-through, and subheadings versus lead-in lines. The script is loaded by path.
"""
# ruff: noqa: RUF001  full-width colons are literal text from the agreements; ASCII ones would not test real input.

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "gen_legal_html.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_legal_html", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load()


def test_toc_run_ends_at_repeated_heading() -> None:
    """The body's first heading after the TOC also matches the ordinal pattern and must not be swallowed."""
    lines = ["标题", "一、甲", "二、乙", "三、丙", "一、甲", "正文一句。"]
    assert gen._find_toc_range(lines) == (1, 4)


def test_no_toc_when_headings_have_body_between() -> None:
    """The license agreement has body text after every heading and must not be read as having a TOC."""
    lines = ["标题", "一、甲", "正文。", "二、乙", "正文。", "三、丙", "正文。"]
    assert gen._find_toc_range(lines) is None


def test_body_heading_survives_toc() -> None:
    """The body's first heading must not be swallowed by the TOC (one fewer h2 if it is).

    The line order follows the real privacy policy: a TOC, then the chapters.
    """
    lines = ["标题", "一、甲", "二、乙", "三、丙", "一、甲", "正文。", "二、乙", "正文。", "三、丙", "正文。"]
    body, _ = gen._render_body(lines)
    assert body.count("<h2") == 3  # all three chapters are present; the TOC is not numbered
    assert '<nav class="toc">' in body
    assert body.count("<li><a href=") == 3  # each TOC item links to its chapter


def test_bold_passthrough_and_escaping() -> None:
    assert gen._inline("**要紧**的话") == "<strong>要紧</strong>的话"
    # Escape first, then replace, or escape would also escape the generated <strong>
    assert gen._inline("a<b & c") == "a&lt;b &amp; c"
    assert gen._inline("**a<b**") == "<strong>a&lt;b</strong>"


def test_tab_block_becomes_table() -> None:
    body, _ = gen._render_body(["标题", "列一\t列二", "值一\t值二"])
    assert "<th>列一</th>" in body
    assert "<td>值一</td>" in body
    assert body.count("<table>") == 1


def test_numbered_subheading_vs_lead_in() -> None:
    """A numbered line is a subheading; the same shape ending in a full-width colon is a lead-in."""
    assert gen._is_h3("3.2 注册与登录")
    assert not gen._is_h3("3.1 我们可能通过以下几种方式收集用户个人信息：")
    # An overlong numbered line is body text, not a heading
    assert not gen._is_h3("3.3 " + "字" * gen._H3_MAX_LEN)


def test_meta_lines_collected_not_rendered() -> None:
    body, meta = gen._render_body(["标题", "更新日期：2026-08-13", "生效日期：2026-08-13", "正文。"])
    assert meta == ["更新日期：2026-08-13", "生效日期：2026-08-13"]
    assert "更新日期" not in body


def test_repo_docs_render_expected_shape() -> None:
    """Shape checks on the two real agreements, so a new source version cannot silently produce broken HTML."""
    for doc in gen.DOCS_TO_BUILD:
        html_out = gen.render(doc)
        assert html_out.count("<h1>") == 1
        assert html_out.count("<h2") >= 12  # both have at least twelve chapters
        assert 'class="meta"' in html_out
        assert "<strong>" in html_out  # bold is in the md source
        assert "**" not in html_out  # bold markers must not leak into the output


def test_check_mode_passes_for_committed_output() -> None:
    """The checked-in HTML matches its md source; a mismatch means the md changed without regenerating."""
    assert gen.main(["--check"]) == 0


def _one_doc_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, out_name: str = "out.html") -> Path:
    """Narrow DOCS_TO_BUILD to one document with its output in tmp, and return that output path.

    REPO_ROOT changes too: ``main()`` logs the output path relative to REPO_ROOT, which raises for tmp.
    """
    out = tmp_path / out_name
    src = gen.DOCS_TO_BUILD[0]
    monkeypatch.setattr(gen, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(gen, "DOCS_TO_BUILD", (gen.LegalDoc(src.src, out, src.browser_title),))
    return out


def test_check_mode_fails_when_output_is_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CI catches "md changed, HTML not regenerated" only through this non-zero exit.

    Testing only the passing side would stay green even if ``--check`` always returned 0.
    """
    out = _one_doc_at(tmp_path, monkeypatch)
    out.write_text("<html>过期内容</html>", encoding="utf-8")
    assert gen.main(["--check"]) == 1
    # A missing output is stale too, not up to date
    out.unlink()
    assert gen.main(["--check"]) == 1


def test_check_mode_ignores_crlf_from_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A CRLF checkout is not stale.

    With core.autocrlf=true and no .gitattributes, Windows checks out CRLF; a byte comparison would
    fail a clean checkout on windows-latest.
    """
    out = _one_doc_at(tmp_path, monkeypatch)
    generated = gen.render(gen.DOCS_TO_BUILD[0])
    # Simulate an autocrlf checkout: write CRLF
    out.write_bytes(generated.replace("\n", "\r\n").encode("utf-8"))
    assert gen.main(["--check"]) == 0


def test_generate_writes_lf_even_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Generation writes LF, or running it on another machine produces a whole-file diff."""
    out = _one_doc_at(tmp_path, monkeypatch)
    assert gen.main([]) == 0
    assert b"\r\n" not in out.read_bytes()


def test_check_mode_survives_cp1252_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--check`` still returns 0 with a cp1252 stdout.

    On a Windows runner the Chinese success message could not be encoded, so an up-to-date output
    raised UnicodeEncodeError and exited 1. A real cp1252 buffer reproduces it.
    """
    # Only its side effect of pointing the output at tmp matters here.
    _one_doc_at(tmp_path, monkeypatch)
    assert gen.main([]) == 0

    with capsys.disabled():
        buf = io.BytesIO()
        cp1252 = io.TextIOWrapper(buf, encoding="cp1252", newline="")
        monkeypatch.setattr(sys, "stdout", cp1252)
        try:
            rc = gen.main(["--check"])
        finally:
            cp1252.flush()
            monkeypatch.undo()

    assert rc == 0
    # After reconfigure the bytes are UTF-8. The arrow (U+2192) is the point: cp1252 cannot encode it,
    # unlike the em dash, so removing the switch to UTF-8 makes this fail.
    assert "markdown sources →" in buf.getvalue().decode("utf-8")
