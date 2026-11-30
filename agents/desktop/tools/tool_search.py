"""tool_search — find tools by keyword, like ``apropos`` for the tool catalog.

Use this to discover which tools exist without needing every tool definition
loaded up front. It matches your keywords against each tool's name, description
and Chinese keyword line and returns a compact list (name + one-line summary),
so you can then call ``tool_describe`` to read the full definition of the one
you want.

Chinese has no spaces, so a query is also cut into character bigrams
(``省钱方案`` → ``省钱`` / ``钱方`` / ``方案``). That is what lets a natural
Chinese sentence reach an English-named tool; ``中文关键词:`` lines in tool
docstrings supply the Chinese vocabulary that names and English descriptions
cannot.
"""

from __future__ import annotations

# ruff: noqa: E402
import re
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import _tool_index as _idx

# One CJK run, split into bigrams below. Extension A is included because names
# and user text can contain it; the range is deliberately conservative.
_CJK_RUN = re.compile(r"[㐀-䶿一-鿿]+")
_ASCII_WORD = re.compile(r"[a-z0-9_]+")

# Bigrams that appear in almost every Chinese request. Left in, they rank by
# politeness rather than topic (``帮我``, ``一下``), and one of them appearing in
# a tool's Chinese keyword line would pull that tool into almost every search.
_STOP_BIGRAMS = frozenset(
    {
        "帮我",
        "一下",
        "怎么",
        "可以",
        "我想",
        "我要",
        "这个",
        "那个",
        "什么",
        "多少",
        "请问",
        "如何",
        "我的",
        "你能",
        "麻烦",
    }
)


def _query_terms(query: str) -> set[str]:
    """Search terms for *query*: ASCII words plus CJK character bigrams.

    Bigrams are the smallest unit that survives Chinese word segmentation
    without a dictionary: ``优惠券`` yields ``优惠`` / ``惠券``, so a keyword line
    that contains the whole word matches on both halves and outranks a tool
    whose unrelated description happens to contain one half.
    """
    lowered = query.lower()
    terms: set[str] = set()
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            terms.add(run)
        else:
            terms.update(run[index : index + 2] for index in range(len(run) - 1))
    terms.update(_ASCII_WORD.findall(lowered))
    return {term for term in terms if term not in _STOP_BIGRAMS}


def _score(meta: _idx.ToolMeta, terms: set[str]) -> int:
    """Rank one tool: exact name > name substring > Chinese keyword > description."""
    name = meta.name.lower()
    keywords_zh = meta.keywords_zh.lower()
    description = meta.description.lower()
    score = 0
    for term in terms:
        if term == name:
            score += 10
        elif term in name:
            score += 4
        if keywords_zh and term in keywords_zh:
            score += 3
        elif term in description:
            score += 1
    return score


async def tool_search(query: str, limit: int = 20) -> str:
    """Search the tool catalog by keyword (name + description + 中文关键词).

    Discovery tool: given free-text keywords, it ranks tools by how many of
    those keywords appear in the tool's name, description, and Chinese keyword
    line, and returns a compact list of ``name — summary (file)`` lines. Use it
    to find candidate tools in a large catalog, then call ``tool_describe`` to
    read a tool's full signature and docstring before invoking it. Pair with
    ``tool_search_code`` when you need to match on implementation detail rather
    than description.

    Chinese works without spaces: the query is cut into character bigrams, and
    each tool's ``中文关键词:`` line supplies the Chinese terms its mostly-English
    name and description do not have.

    Args:
        query: Free-text keywords. Matching is case-insensitive; a tool ranks
            higher the more distinct keywords it matches. An empty query lists
            all tools.
        limit: Maximum number of tools to return (default 20).

    Returns:
        A newline-separated list of ``name — summary (file)`` lines, or a
        message when nothing matches.
    """
    metas = await _idx.index_tools()
    terms = _query_terms(query)

    if not query.strip():
        ranked = metas
    elif not terms:
        # A query made only of stopwords ("帮我一下") carries no topic; listing
        # every tool would look like a match rather than the miss it is.
        ranked = []
    else:
        scored: list[tuple[int, _idx.ToolMeta]] = []
        for meta in metas:
            score = _score(meta, terms)
            if score:
                scored.append((score, meta))
        scored.sort(key=lambda pair: (-pair[0], pair[1].name))
        ranked = [meta for _, meta in scored]

    if not ranked:
        return f"(no tools match {query!r})"

    truncated = len(ranked) > limit
    ranked = ranked[:limit]
    lines = [f"{m.name} — {m.summary or '(no description)'} ({m.file})" for m in ranked]
    out = "\n".join(lines)
    if truncated:
        out += f"\n[Truncated at {limit} results — narrow the query for more]"
    return out
