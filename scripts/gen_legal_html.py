"""Generate HTML from the agreement markdown, so the installer and the product share one artifact.

The source files have no Markdown structure at all (zero `#`, zero `|`):
headings are bare lines with a Chinese ordinal such as "一、定义", and tables are
bare Tab-separated lines. A general-purpose markdown renderer therefore cannot be
used -- the parsing rules are in `_render_body`.

The only Markdown syntax kept is `**bold**`: bolding is a legal judgement,
written into the markdown source where it can be reviewed in a diff, and this
script only passes it through.

Usage:
    python scripts/gen_legal_html.py            # generate
    python scripts/gen_legal_html.py --check    # verify the artifacts match the sources (used by CI)
"""
# ruff: noqa: T201  This is a command-line script; stdout is its output channel.

import argparse
import html
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_SPA_V2 = REPO_ROOT / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2"
# **The sources deliberately do not live in a docs/ directory**: this markdown is
# not developer documentation, it is the agreement text shipped to users --
# editing it means editing product content. Keeping it next to the generated
# output makes the source-to-artifact relationship obvious at a glance.
SRC_DIR = _SPA_V2 / "legal"
OUT_DIR = _SPA_V2 / "public"

# The generated HTML ships with the SPA. The login screen does not link to it.
# Installer assembly that shows these pages is outside this repository.
_H1_LINE = 0
_H2_RE = re.compile(r"^(?:\*\*)?(?:[一二三四五六七八九十]+、|[IVX]+\.\s)")
_H3_RE = re.compile(r"^(?:\*\*)?\d+\.\d+ ")
_META_RE = re.compile(r"^(?:更新日期|生效日期|Last Updated|Effective Date)[：:]")  # noqa: RUF001
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_UNNUMBERED_H2 = ("导言", "Introduction")
# A numbered line ending in a full-width colon introduces body text rather than
# being a subheading (for example "3.1 我们可能通过以下几种方式收集用户个人信息：");  # noqa: RUF003
# the trailing character tells them apart.
_NOT_HEADING_TAIL = ("：", "。", "，", "、", "）")  # noqa: RUF001  as above: these are body-text literals to match against
_H3_MAX_LEN = 30
_H3_MAX_LEN_BY_LANG: dict[str, int] = {"zh": 30, "en": 60}
# Threshold for detecting a table-of-contents block: N or more consecutive
# ordinal-style heading lines with no body text interleaved is treated as a TOC.
# In the privacy policy, lines 12-23 are a 12-line TOC that repeats the body
# headings verbatim; processing it under the h2 rule would emit duplicate
# headings with colliding ids. The license agreement has no such block (body
# text starts at line 12, with body text immediately after each heading), so the
# same rule is a no-op there.
_TOC_MIN_RUN = 3


@dataclass(frozen=True)
class LegalDoc:
    """One agreement: markdown source -> HTML artifact."""

    src: Path
    out: Path
    browser_title: str
    lang: str = "zh"


DOCS_TO_BUILD: tuple[LegalDoc, ...] = (
    LegalDoc(SRC_DIR / "Haitun_软件许可及服务协议_1.0.md", OUT_DIR / "terms.html", "软件许可及服务协议"),
    LegalDoc(SRC_DIR / "Haitun_隐私保护政策_1.0.md", OUT_DIR / "privacy.html", "隐私保护政策"),
    LegalDoc(
        SRC_DIR / "Haitun_Software_License_and_Service_Agreement_1.0_EN.md",
        OUT_DIR / "terms-en.html",
        "Haitun Agent Software License and Service Agreement",
        lang="en",
    ),
    LegalDoc(
        SRC_DIR / "Haitun_Privacy_Protection_Policy_1.0_EN.md",
        OUT_DIR / "privacy-en.html",
        "Haitun Agent Privacy Protection Policy",
        lang="en",
    ),
)

_PUBLISHER = "合肥真知人工智能应用软件有限公司"
_PUBLISHER_EN = "Hefei Genuine Knowledge Artificial Intelligence Application Software Co., Ltd."


def _inline(text: str) -> str:
    """Escape HTML, then pass `**bold**` through.

    Escape first, replace second; otherwise escape would also escape the tags
    this produces.
    """
    return _BOLD_RE.sub(r"<strong>\1</strong>", html.escape(text))


def _strip_bold(line: str) -> str:
    """Strip ``**`` markers so heading and TOC detection are unaffected by bold wrapping."""
    return line.replace("**", "")


def _is_heading(line: str) -> bool:
    clean = _strip_bold(line)
    return bool(_H2_RE.match(clean)) or _is_h3(clean) or clean in _UNNUMBERED_H2


def _is_h3(line: str, lang: str = "zh") -> bool:
    clean = _strip_bold(line)
    max_len = _H3_MAX_LEN_BY_LANG.get(lang, _H3_MAX_LEN)
    return bool(_H3_RE.match(clean)) and len(clean) <= max_len and not clean.endswith(_NOT_HEADING_TAIL)


def _find_toc_range(lines: list[str]) -> tuple[int, int] | None:
    """Find the line range [start, end) of the table-of-contents block, or None if there is none.

    **A repeated heading marks the end of the TOC.** The privacy policy's TOC
    ends with "十二、联系我们", immediately followed by the body's first heading
    "一、定义" -- which also matches `_H2_RE`, so counting only "consecutive"
    lines would swallow it into the TOC and leave the body one heading short.
    A TOC lists distinct headings, so the second occurrence of any heading is
    where the body starts.
    """
    run_start: int | None = None
    seen: set[str] = set()
    for i, raw in enumerate(lines):
        line = _strip_bold(raw.strip())
        if _H2_RE.match(line) and line not in seen:
            if run_start is None:
                run_start = i
                seen = set()
            seen.add(line)
            continue
        if run_start is not None and i - run_start >= _TOC_MIN_RUN:
            return (run_start, i)
        run_start = None
        seen = set()
    if run_start is not None and len(lines) - run_start >= _TOC_MIN_RUN:
        return (run_start, len(lines))
    return None


def _heading_ids(lines: list[str], toc: tuple[int, int] | None) -> dict[str, str]:
    """Pre-scan body headings into anchor ids so the TOC can link into the body (the TOC itself is not numbered)."""
    ids: dict[str, str] = {}
    section = 0
    for i, raw in enumerate(lines):
        line = _strip_bold(raw.strip())
        if i == _H1_LINE or (toc and toc[0] <= i < toc[1]) or "\t" in line:
            continue
        if _H2_RE.match(line) or line in _UNNUMBERED_H2:
            section += 1
            ids.setdefault(line, f"sec-{section}")
    return ids


def _render_table(rows: list[str]) -> list[str]:
    """A block of Tab-separated lines -> a table, with the first line as the header."""
    out = ["<table>", "<thead><tr>"]
    out += [f"<th>{_inline(c)}</th>" for c in rows[0].split("\t")]
    out += ["</tr></thead>", "<tbody>"]
    for row in rows[1:]:
        cells = "".join(f"<td>{_inline(c)}</td>" for c in row.split("\t"))
        out.append(f"<tr>{cells}</tr>")
    out += ["</tbody>", "</table>"]
    return out


def _render_body(lines: list[str], lang: str = "zh") -> tuple[str, list[str]]:
    """Render the body under the parsing rules; returns (HTML, metadata lines)."""
    toc = _find_toc_range(lines)
    ids = _heading_ids(lines, toc)
    body: list[str] = []
    meta: list[str] = []
    i = 0
    while i < len(lines):
        raw_line = lines[i].strip()
        line = _strip_bold(raw_line)
        if not line or i == _H1_LINE:  # the caller renders h1 separately from the first line
            i += 1
            continue
        if _META_RE.match(line):
            meta.append(line)
            i += 1
            continue
        if toc and toc[0] <= i < toc[1]:
            if i == toc[0]:
                body.append('<nav class="toc"><ul>')
            anchor = ids.get(line)
            item = f'<a href="#{anchor}">{_inline(raw_line)}</a>' if anchor else _inline(raw_line)
            body.append(f"<li>{item}</li>")
            if i == toc[1] - 1:
                body.append("</ul></nav>")
            i += 1
            continue
        if "\t" in raw_line:
            block = []
            while i < len(lines) and "\t" in lines[i]:
                block.append(_strip_bold(lines[i].strip()))
                i += 1
            body += _render_table(block)
            continue
        if _H2_RE.match(line) or line in _UNNUMBERED_H2:
            body.append(f'<h2 id="{ids[line]}">{_inline(_strip_bold(raw_line))}</h2>')
        elif _is_h3(line, lang):
            body.append(f"<h3>{_inline(_strip_bold(raw_line))}</h3>")
        else:
            body.append(f"<p>{_inline(raw_line)}</p>")
        i += 1
    return "\n".join(body), meta


def render(doc: LegalDoc) -> str:
    """Generate the complete HTML for one agreement."""
    lines = doc.src.read_text(encoding="utf-8").splitlines()
    if not lines:
        raise ValueError(f"{doc.src} is empty")
    title = _strip_bold(lines[_H1_LINE].strip())
    body, meta = _render_body(lines, doc.lang)
    meta_html = f'<p class="meta">{_inline(" · ".join(meta))}</p>' if meta else ""
    html_lang = "en" if doc.lang == "en" else "zh-CN"
    publisher = _PUBLISHER_EN if doc.lang == "en" else _PUBLISHER
    return f"""<!doctype html>
<html lang="{html_lang}">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(doc.browser_title)} · HaiTun Agent</title>
<link rel="stylesheet" href="legal.css" />
<!-- Generated by scripts/gen_legal_html.py from the markdown sources in spa-v2/legal/. Do not edit by hand. -->
</head>
<body>
<main>
  <h1>{_inline(title)}</h1>
  {meta_html}
{body}
</main>
<footer>{html.escape(publisher)}</footer>
</body>
</html>
"""


def _normalize(text: str) -> str:
    """Normalize line endings so --check is unaffected by CRLF conversion on checkout."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _force_utf8_stdout() -> None:
    """Switch stdout to UTF-8. **This script prints non-ASCII text and crashes without it.**

    The source filenames themselves contain Chinese, so every ``print`` of a
    path emits non-ASCII. The Windows console defaults to cp1252 and cannot
    encode it -- on GitHub's windows-latest that raises
    ``UnicodeEncodeError``, so CI's ``--check`` step fails with exit code 1 even
    when **the artifacts are actually in sync**. That is worse than missing a
    check: it turns the sync guard into "always red on Windows".

    Fixed in the script rather than by adding ``PYTHONIOENCODING`` to the
    workflow -- a
    person running this in cmd.exe hits the same problem, and fixing only CI
    would leave that for them.

    ``reconfigure`` may be absent when stdout has been replaced with something
    other than a ``TextIOWrapper`` (as some capture implementations do), so it
    is probed before being called; if it is missing, things are left as they are
    rather than breaking the main flow for the sake of logging.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdout()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "verify without writing: returns 1 when the checked-in artifacts do not match the "
            "markdown sources (so editing the markdown and forgetting to regenerate fails in CI)"
        ),
    )
    args = parser.parse_args(argv)

    stale: list[Path] = []
    for doc in DOCS_TO_BUILD:
        generated = render(doc)
        if args.check:
            # Normalize line endings before comparing: a Windows checkout
            # with core.autocrlf=true turns the checked-in LF into CRLF -- comparing bytes directly
            # would make CI (windows-latest) report the artifacts as stale on a
            # clean checkout.
            current = _normalize(doc.out.read_text(encoding="utf-8")) if doc.out.exists() else ""
            if current != _normalize(generated):
                stale.append(doc.out)
                print(f"stale: {doc.out.relative_to(REPO_ROOT)}")
            continue
        # newline="\n": the two checked-in artifacts must keep LF even when
        # generated on Windows, otherwise every change of machine produces a
        # whole-file diff.
        doc.out.write_text(generated, encoding="utf-8", newline="\n")
        print(f"generated {doc.out.relative_to(REPO_ROOT)} ({len(generated):,} bytes)")

    if args.check:
        if stale:
            print(f"\n{len(stale)} artifacts do not match the markdown sources; run: python scripts/gen_legal_html.py")
            return 1
        # The "→" is deliberate and load-bearing: test_check_mode_survives_cp1252_stdout
        # asserts on this line to prove stdout was switched to UTF-8. The character has
        # to be outside cp1252, not merely non-ASCII -- cp1252 covers an em-dash,
        # accented letters and the like, so those encode fine and would leave the test
        # green with the switch removed. U+2192 has no cp1252 mapping, which is
        # the codec the test pins. Keep it.
        print("The artifacts match the markdown sources → every one of them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
