"""Chinese discovery: the query path that makes deferred tools reachable.

Splitting a query on whitespace does not work for Chinese, which has none:
a whole sentence becomes one term that can never be a substring of an English
haystack, so every Chinese query gets 0 hits. ``tool_search`` is
two-layered:

* cut CJK runs into character bigrams, so a query produces terms at all;
* give each tool a ``中文关键词:`` line, so those terms have Chinese vocabulary
  to match (tool names are English and descriptions mostly are too).

These criteria are the deterministic proxy for the live coverage run: a tool
whose own keywords cannot find it will not be found by a model either.
"""

from __future__ import annotations

import contextlib
import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio

from psi_agent.session.tool_exposure import MANIFEST_NAME, parse_manifest_text

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "agents" / "desktop" / "tools"

# Natural Chinese questions, one per cluster. The target list is what a user
# would accept, not only one exact tool: a question about coupon clues may
# legitimately reach the clues tool or the rules tool first.
_NATURAL_CASES: tuple[tuple[str, frozenset[str]], ...] = (
    ("帮我算一下这个订单能省多少钱", frozenset({"saving_calc", "saving_facts"})),
    ("合肥现在有什么消费券", frozenset({"voucher_clues", "voucher_rules"})),
    ("这台空调国补后多少钱", frozenset({"subsidy_calc", "saving_calc"})),
    ("2026年家电以旧换新政策是什么", frozenset({"policy_query"})),
    ("查一下上个月各门店的销售报表", frozenset({"haibao_ask", "haibao_list_datasets"})),
    ("在Discord的general频道发条消息", frozenset({"send_message"})),
    ("打开这个网页并截图", frozenset({"browser_navigate", "browser_snapshot", "browser_take_screenshot"})),
    ("把这张图在画布上画成流程图", frozenset({"canvas_call"})),
    ("查一下知识库里关于报销的页面", frozenset({"wiki_search", "wiki_read"})),
    ("把这个项目设为目标并记录进度", frozenset({"goal_set", "goal_progress"})),
    ("回忆一下上次关于这个客户的记录", frozenset({"memory_search", "memory_answer_context"})),
    ("把这个会话导出成markdown", frozenset({"sessions_export"})),
    ("把这个PDF读一下并总结", frozenset({"read_pdf"})),
    ("把这些数据导出成Excel", frozenset({"write_excel"})),
    # background_* / subagent_* are foundation tools (always in the schema), so
    # they are deliberately not part of the discovery matrix. The manual checklist
    # covers them as a direct-call control.
    ("这个网页的按钮点不动，帮我看看", frozenset({"browser_click", "browser_snapshot"})),  # noqa: RUF001
    ("搜一下最近的推特讨论", frozenset({"x_search"})),
    ("用谷歌查一下这个", frozenset({"serper_google_search", "serper_call"})),
    ("清理一下C盘空间", frozenset({"c_drive_cleanup"})),
)

# These three are the tool_search meta-tool's own siblings; they are appended to
# the section by build_tooling_section, not searched for.
_NOT_SEARCHABLE = {"tool_search", "tool_describe"}


def _load(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _search_modules() -> Iterator[tuple[Any, Any]]:
    """Desktop ``_tool_index`` + ``tool_search``, isolated from any other ``_tool_index`` on sys.path."""
    saved = {name: sys.modules.get(name) for name in ("_tool_index", "tool_search")}
    saved_path = list(sys.path)
    try:
        index = _load(_TOOLS_DIR / "_tool_index.py", "desktop_tool_index_search_test")
        sys.modules["_tool_index"] = index
        search = _load(_TOOLS_DIR / "tool_search.py", "desktop_tool_search_test")
        yield index, search
    finally:
        # ``tool_search`` inserts its own dir at the front of ``sys.path``; left
        # behind, it shadows another pack's bare helper imports in a full run.
        sys.path[:] = saved_path
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


async def _cached_metas(index: Any) -> list[Any]:
    return await index.index_tools(anyio.Path(str(_TOOLS_DIR)))


async def test_chinese_query_is_cut_into_bigrams() -> None:
    with _desktop_modules_terms() as terms:
        parsed = terms("帮我算一下省钱方案")
    assert "省钱" in parsed
    assert "方案" in parsed
    # Politeness bigrams must not become topic terms.
    assert "帮我" not in parsed
    assert "一下" not in parsed


async def test_mixed_chinese_english_query_keeps_both() -> None:
    with _desktop_modules_terms() as terms:
        parsed = terms("在 Discord 发消息")
    assert "discord" in parsed
    assert "发消" in parsed or "消息" in parsed


async def test_empty_query_still_lists_all() -> None:
    with _search_modules() as (_index, search):
        output = await search.tool_search("", limit=3)
    lines = [line for line in output.splitlines() if " — " in line and not line.startswith("[")]
    assert len(lines) == 3
    assert "Truncated at 3" in output


async def test_stopword_only_query_is_a_miss_not_everything() -> None:
    with _search_modules() as (_index, search):
        output = await search.tool_search("帮我一下")
    assert "no tools match" in output


async def test_exact_name_ranks_first() -> None:
    with _search_modules() as (_index, search):
        output = await search.tool_search("saving_calc", limit=3)
    assert output.splitlines()[0].startswith("saving_calc")


async def test_natural_chinese_questions_reach_their_cluster() -> None:
    with _search_modules() as (index, search):
        metas = await _cached_metas(index)

        async def _cached(*_args: Any, **_kwargs: Any) -> list[Any]:
            return metas

        index.index_tools = _cached  # type: ignore[method-assign]
        failures: list[str] = []
        for query, expected in _NATURAL_CASES:
            output = await search.tool_search(query, limit=20)
            if not any(name in output for name in expected):
                failures.append(f"{query!r} -> 期望 {sorted(expected)}, 实际前 20 都没有")
        assert failures == [], "\n".join(failures)


async def test_a_poster_request_does_not_surface_the_data_query_tools() -> None:
    """Haibao is a business-data query service; making a poster has nothing to do with it."""
    with _search_modules() as (index, search):
        metas = await _cached_metas(index)

        async def _cached(*_args: Any, **_kwargs: Any) -> list[Any]:
            return metas

        index.index_tools = _cached  # type: ignore[method-assign]
        output = await search.tool_search("帮我做一张促销海报", limit=5)
    assert "haibao_ask" not in output, output
    assert "haibao_list_datasets" not in output, output


async def test_every_delayed_tool_is_findable_from_its_own_keywords() -> None:
    """The deterministic proxy for the live delayed-tool run.

    For every delayed tool, the first two terms of its ``中文关键词:`` line must
    surface it in the top 20. A miss means either the keyword line is empty
    (covered separately) or the ranking cannot see it — both make the deferred
    tool unreachable from Chinese.
    """
    with _search_modules() as (index, search):
        metas = await _cached_metas(index)

        async def _cached(*_args: Any, **_kwargs: Any) -> list[Any]:
            return metas

        index.index_tools = _cached  # type: ignore[method-assign]
        declared = parse_manifest_text((_TOOLS_DIR / MANIFEST_NAME).read_text(encoding="utf-8"))
        delayed = [meta for meta in metas if meta.name not in declared and meta.name not in _NOT_SEARCHABLE]
        assert len(delayed) == 82

        failures: list[str] = []
        for meta in delayed:
            keywords = [term.strip() for term in meta.keywords_zh.split(",") if term.strip()]
            assert keywords, f"{meta.name} 没有中文关键词"
            query = " ".join(keywords[:2])
            output = await search.tool_search(query, limit=20)
            # A generated tool shares its declaration's cluster keywords; accept
            # the whole cluster rather than pretending one specific wrapper must
            # win a tie with its siblings.
            if meta.name not in output:
                cluster_hits = [name for name in _cluster_of(meta.name) if name in output and name not in declared]
                if not cluster_hits:
                    failures.append(f"{meta.name} 用关键词 {query!r} 找不到")
        assert failures == [], "\n".join(failures[:20])


def _cluster_of(name: str) -> set[str]:
    """The generated wrappers a query about the cluster may reasonably surface."""
    if name.startswith("browser_") or name == "browser_call":
        return {
            "browser_call",
            "browser_navigate",
            "browser_snapshot",
            "browser_click",
            "browser_tabs",
            "browser_take_screenshot",
            "browser_type",
        }
    if name.startswith("canvas_") or name == "canvas_call":
        return {"canvas_call"}
    if name.startswith("serper") or name == "serper_call":
        return {"serper_call", "serper_google_search"}
    return {name}


@contextlib.contextmanager
def _desktop_modules_terms() -> Iterator[Any]:
    """Expose ``tool_search._query_terms`` from the desktop copy."""
    saved = {name: sys.modules.get(name) for name in ("_tool_index", "tool_search")}
    saved_path = list(sys.path)
    try:
        index = _load(_TOOLS_DIR / "_tool_index.py", "desktop_tool_index_terms_test")
        sys.modules["_tool_index"] = index
        search = _load(_TOOLS_DIR / "tool_search.py", "desktop_tool_search_terms_test")
        yield search._query_terms
    finally:
        sys.path[:] = saved_path
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
