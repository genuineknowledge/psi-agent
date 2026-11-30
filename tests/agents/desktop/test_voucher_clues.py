# ruff: noqa: RUF001  # Samples follow real return shapes; full-width punctuation in them is data, not a typo.
"""Regression criteria for `voucher_clues`, the local-voucher clue layer.

In order of importance:

1. Clues, not conclusions. The return says which pages exist, not which coupons. The tool never extracts face
   value or threshold: deriving "满500减50" from a title is the easiest place to invent.
2. Dates are load-bearing. The newest item on a topic page may be months expired, and dozens of undated results
   make the model treat a 2024 movie coupon as current. Each carries `published` / `age_days` / `clue_freshness`,
   and undated items sort last (not as the newest).
3. Say so when it cannot be fetched. A captcha risk-control hit -> `blocked` and stop; unreachable ->
   `source_unreachable`; city not in the table -> `unknown_city` (never guess pinyin: a guessed code 404s, and a 404
   looks the same in the body as "this city has no coupons").

Invariant (same origin as `saving_read`): every `ok=false` return carries no `clues` field. A missing field is only
missing information; an extra empty list is a false fact that will be believed.

Tests never use the network: `_fetch` is replaced by a stub that returns fixed pages.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion and resolves by package path. Same pattern as test_saving_login.py.
if TYPE_CHECKING:
    from agents.desktop.tools import _voucher_sources
    from agents.desktop.tools import voucher_clues as _voucher_clues
else:
    import _voucher_sources
    import voucher_clues as _voucher_clues

WORKSPACE_ROOT = Path(__file__).resolve().parents[3] / "agents" / "desktop"
SOURCES_FILE = WORKSPACE_ROOT / "sources" / "voucher-sources.yaml"

TODAY = date(2026, 9, 18)


def _page(*rows: str) -> str:
    """Build HTML that looks like a topic page: each item is link text with a date."""
    links = "".join(f'<a href="http://m.hf.bendibao.com/live/{i}.shtm">{row}</a>' for i, row in enumerate(rows))
    return f"<html><body><div class='list'>{links}</div></body></html>"


def _iso(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


async def _call(**kwargs: Any) -> dict[str, Any]:
    return json.loads(await _voucher_clues.voucher_clues(**kwargs))


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Replace `_fetch` with fixed pages; tests never use the network."""

    def _install(html: str | None) -> None:
        # The E2E path uses the real clock; pin it to TODAY so the 5/100-day
        # fixtures stay in the "current"/"recent" buckets no matter when CI runs.
        class _FixedDate(date):
            @classmethod
            def today(cls) -> date:
                return TODAY

        monkeypatch.setattr(_voucher_clues, "date", _FixedDate)

        async def _fake(url: str, total_seconds: float = 25.0) -> str | None:
            return html

        monkeypatch.setattr(_voucher_clues, "_fetch", _fake)

        # General search is also stubbed as "unavailable" by default: otherwise a machine with SERPER_API_KEY would hit
        # the network and results would vary; tests must not depend on whether a key exists.
        async def _no_search(*, q: str, num: str = "10", **_kw: Any) -> str:
            return "SERPER_API_KEY is empty!"

        monkeypatch.setattr(_voucher_clues.web_search, "serper_google_search", _no_search)

    return _install


# --------------------------------------------------------------------------- #
# 1. Freshness: dates are load-bearing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (0, "current"),
        (30, "current"),
        (31, "recent"),
        (180, "recent"),
        (181, "stale"),
        (900, "stale"),
        (None, "undated"),
    ],
)
def test_freshness_buckets(age: int | None, expected: str) -> None:
    assert _voucher_clues._freshness(age) == expected


def test_undated_is_its_own_bucket_not_the_newest() -> None:
    """No date is **not** newest; this is the easiest assertion in the file to get wrong."""
    assert _voucher_clues._freshness(None) == "undated"
    assert _voucher_clues._freshness(None) != "current"


def test_clues_are_sorted_newest_first_and_undated_last() -> None:
    html = _page(
        f"合肥餐饮消费券 {_iso(200)}",
        f"合肥汽车消费券 {_iso(3)}",
        "合肥百货消费券",  # no date
    )
    clues = _voucher_clues._parse_clues(html, TODAY)
    assert [c["published"] for c in clues[:2]] == [_iso(3), _iso(200)]
    assert clues[-1]["published"] is None
    assert clues[-1]["clue_freshness"] == "undated"


def test_publish_time_is_stripped_from_the_title() -> None:
    """A topic-page item is "title + date + time"; the time should not reach the model context."""
    clues = _voucher_clues._parse_clues(_page(f"2026合肥瑶海区五一餐饮消费券领券方式 {_iso(5)} 10:29"), TODAY)
    assert clues[0]["title"] == "2026合肥瑶海区五一餐饮消费券领券方式"
    assert "10:29" not in clues[0]["title"]


# --------------------------------------------------------------------------- #
# 2. Parsing: accept only items whose link text contains "消费券"
# --------------------------------------------------------------------------- #


def test_non_coupon_links_are_ignored() -> None:
    html = _page("合肥本地宝首页", f"合肥餐饮消费券 {_iso(5)}", "联系我们")
    clues = _voucher_clues._parse_clues(html, TODAY)
    assert [c["title"] for c in clues] == ["合肥餐饮消费券"]


def test_duplicate_titles_are_collapsed() -> None:
    """One coupon often has two articles ("how to claim" and "how to use"), but exact same-name duplicates are
    removed."""
    html = _page(f"合肥餐饮消费券 {_iso(5)}", f"合肥餐饮消费券 {_iso(6)}")
    clues = _voucher_clues._parse_clues(html, TODAY)
    assert len(clues) == 1


def test_category_counts_come_from_titles() -> None:
    html = _page("合肥汽车消费券", "合肥餐饮消费券", "合肥餐饮消费券第二期", "合肥百货消费券")
    clues = _voucher_clues._parse_clues(html, TODAY)
    assert _voucher_clues._categories_seen(clues) == {"餐饮": 2, "汽车": 1, "百货": 1}


def test_category_counts_use_title_keywords_not_the_category_enum() -> None:
    """``categories_seen`` counts title keywords, not canonical ids of the category enum.

    The keyword table is wider than the enum (it has words such as 数码 and 家居 that are not ids) and the output is a
    count, not a judgment: a missed word only loses a sense of volume, whereas a missed enum id makes the user's words
    unrecognised, so the two tables are not merged.
    Source: ``categories`` in ``agents/desktop/sources/category-enum.yaml``.
    """
    enum = yaml.safe_load((WORKSPACE_ROOT / "sources" / "category-enum.yaml").read_text(encoding="utf-8"))
    assert {"数码", "家居"}.isdisjoint(enum["categories"]), "前提变了: 这两个词成了枚举 id"

    html = _page("合肥数码消费券", "合肥家居消费券")
    clues = _voucher_clues._parse_clues(html, TODAY)
    assert _voucher_clues._categories_seen(clues) == {"家居": 1, "数码": 1}


# --------------------------------------------------------------------------- #
# 3. Risk control: stop on a hit
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("marker", ["请完成拼图验证以继续访问", "请完成验证", "安全检查中", "人机验证"])
def test_verification_pages_are_detected(marker: str) -> None:
    assert _voucher_clues._is_blocked(f"<html><body>{marker}</body></html>")


def test_a_normal_page_is_not_mistaken_for_a_challenge() -> None:
    assert not _voucher_clues._is_blocked(_page("合肥餐饮消费券 2026-04-24"))


# --------------------------------------------------------------------------- #
# 4. End to end (offline)
# --------------------------------------------------------------------------- #


async def test_happy_path_returns_clues_with_freshness(page: Any) -> None:
    # Use margins safely inside the bucket (5 / 100 days), not on the 30 / 180 boundaries: this path uses the real
    # clock, so boundary values would turn red at random depending on the day the tests run.
    page(_page(f"合肥汽车消费券 {_iso(5)}", f"合肥餐饮消费券 {_iso(100)}"))

    data = await _call(city="合肥")
    assert data["ok"] is True
    assert data["query"]["city"] == "合肥"
    assert data["query"]["city_code"] == "hf"
    assert data["paths"]["aggregator"]["ok"] is True
    assert data["totals"]["parsed"] == 2
    assert data["totals"]["by_clue_freshness"] == {"current": 1, "recent": 1, "stale": 0, "undated": 0}
    assert data["categories_seen"] == {"汽车": 1, "餐饮": 1}


async def test_category_is_a_keyword_filter_and_reports_what_it_dropped(page: Any) -> None:
    """Filtering is keyword matching, not semantic, so both matched and parsed are reported."""
    page(_page(f"合肥汽车消费券 {_iso(5)}", f"合肥餐饮消费券 {_iso(5)}"))

    data = await _call(city="合肥", category="汽车")
    assert data["totals"]["parsed"] == 2
    assert data["totals"]["matched"] == 1
    assert [c["title"] for c in data["clues"]] == ["合肥汽车消费券"]


async def test_a_category_outside_the_observed_subset_is_still_searched(page: Any) -> None:
    """The local-voucher subset records only categories seen; absence means no evidence, not no coupons.

    教育 is not in ``scenarios.local_voucher``, yet when a user asks for it the tool still searches and returns matches
    and does not refuse by the subset. Source: ``scenarios.local_voucher`` in
    ``agents/desktop/sources/category-enum.yaml``.
    """
    page(_page(f"合肥教育消费券 {_iso(5)}", f"合肥餐饮消费券 {_iso(5)}"))

    data = await _call(city="合肥", category="教育")
    assert data["ok"] is True
    assert data["totals"]["matched"] == 1
    assert [c["title"] for c in data["clues"]] == ["合肥教育消费券"]


async def test_max_results_caps_the_list_but_not_the_counts(page: Any) -> None:
    page(_page(*[f"合肥餐饮消费券第{i}期 {_iso(5)}" for i in range(10)]))

    data = await _call(city="合肥", max_results=3)
    assert len(data["clues"]) == 3
    assert data["totals"]["parsed"] == 10


async def test_the_note_sends_judgement_to_the_ontology(page: Any) -> None:
    """The tool gives clues only; overreaching inference is most likely right after the list arrives."""
    page(_page(f"合肥汽车消费券 {_iso(5)}"))

    note = (await _call(city="合肥"))["note"]
    assert "线索" in note
    assert "本体" in note
    assert "不要在这里算" in note


#: Every case where all three routes fail. Each must report only the reason, not clues.
FAILURE_CASES = [
    ("blocked", "<html>请完成拼图验证以继续访问</html>"),
    ("unreachable", None),
]


@pytest.mark.parametrize(("name", "html"), FAILURE_CASES, ids=[c[0] for c in FAILURE_CASES])
async def test_no_failure_ever_reports_clues(page: Any, name: str, html: str | None) -> None:
    """Invariant: `ok=false` never carries `clues`; an empty clue list would be read as "this city has no coupons"."""
    page(html)

    data = await _call(city="合肥")
    assert data["ok"] is False, name
    assert data["reason"] == "no_clues_found", name
    assert "clues" not in data, name
    assert "totals" not in data, name
    # What each of the three routes did must be visible, or "none fetched" gets read as "no coupons"
    assert {"search", "official", "aggregator"} <= set(data["paths"]), data["paths"]
    assert "不是" in data["note"]


async def test_a_challenge_page_does_not_kill_the_other_paths(page: Any) -> None:
    """A risk-control hit on the aggregator no longer fails the whole call; the other two routes are unaffected and the
    hit
    is shown in its own slot."""
    page("<html>请完成拼图验证以继续访问</html>")

    data = await _call(city="合肥")
    agg = data["paths"]["aggregator"]
    assert agg["blocked"] is True
    assert "不要重试" in agg["note"]
    assert "截图" in agg["message"]  # the canonical message shown to the user


async def test_an_unreachable_source_is_not_reported_as_no_vouchers(page: Any) -> None:
    page(None)

    data = await _call(city="合肥")
    assert data["reason"] == "no_clues_found"
    assert "不是「这个城市没有券」" in data["note"]
    assert data["paths"]["aggregator"]["ok"] is False


async def test_an_unknown_city_says_so_and_never_guesses_a_code(page: Any) -> None:
    """A city missing from the table affects only the aggregator route; the search route has no city-code table and must
    not die with it."""
    page(None)
    data = await _call(city="霍尔果斯")
    assert data["paths"]["aggregator"]["ok"] is False
    assert "不要猜城市代码" in data["paths"]["aggregator"]["note"]
    assert data["registered_cities"] > 100
    assert "clues" not in data


async def test_a_province_name_is_not_a_city(page: Any) -> None:
    """The table is organised by city; a province name must be reported as "not in the aggregator", not matched to some
    city."""
    page(None)
    data = await _call(city="安徽")
    assert data["paths"]["aggregator"]["ok"] is False


async def test_the_search_path_reports_honestly_when_the_generic_tool_is_unavailable(page: Any) -> None:
    """Without SERPER_API_KEY the search route must say "unavailable" and not fall back to scraping search-engine HTML.

    That is the degraded path named in the module note of the general search tool (search.py): "scraping
    search-engine HTML, which returns plausible-looking garbage".
    """
    page(None)
    data = await _call(city="合肥")
    search = data["paths"]["search"]
    assert search["ok"] is False
    assert search["note"], "检索路失败也必须留下原因"
    assert "不可用" in search["note"]


async def test_the_three_paths_are_reported_even_on_success(page: Any) -> None:
    """A success must also report the state of all three routes; clues alone do not show which route gave them."""
    page(_page(f"合肥汽车消费券 {_iso(5)}"))
    data = await _call(city="合肥")
    assert set(data["paths"]) == {"search", "official", "aggregator"}
    assert data["paths"]["aggregator"]["ok"] is True
    assert data["totals"]["by_via"]["aggregator"] == 1


async def test_return_json_false_gives_plain_text(page: Any) -> None:
    page(_page(f"合肥汽车消费券 {_iso(5)}"))

    text = await _voucher_clues.voucher_clues(city="合肥", return_json=False)
    assert "clues" in text
    with pytest.raises(json.JSONDecodeError):
        json.loads(text)


# --------------------------------------------------------------------------- #
# 5. Shipped data: the coupon-source registry
# --------------------------------------------------------------------------- #


def _sources_data() -> dict[str, Any]:
    return yaml.safe_load(SOURCES_FILE.read_text(encoding="utf-8"))


def test_the_registry_says_where_its_data_came_from() -> None:
    """The city table is generated; where the data came from and when must travel with the values, or its age cannot be
    judged."""
    data = _sources_data()
    assert data["derived_from"].startswith("https://")
    assert data["derived_at"]
    assert data["verified_at"]


def test_the_city_table_is_derived_and_large_enough_to_be_useful() -> None:
    codes = _sources_data()["aggregators"]["bendibao"]["city_codes"]
    assert len(codes) > 300
    for city in ("合肥", "北京", "上海", "杭州", "武汉"):
        assert city in codes


def test_verified_cities_are_actually_in_the_table() -> None:
    """README-style consistency check: a city claimed as "verified fetchable" must exist in the table."""
    data = _sources_data()
    codes = data["aggregators"]["bendibao"]["city_codes"]
    verified = data["verified_working"]
    assert verified, "至少要有验证过的城市"
    assert set(verified) <= set(codes)


def test_city_keys_are_single_city_names() -> None:
    """A key is one city name: whitespace means scraped text ran together and the lookup can never match it."""
    entry = _sources_data()["aggregators"]["bendibao"]
    bad = [k for k in entry["city_codes"] if not isinstance(k, str) or k != k.strip() or any(c.isspace() for c in k)]
    assert bad == []
    for city, code in (("乌兰浩特", "wlht"), ("凯里", "kaili"), ("塔城", "tacheng"), ("格尔木", "grm")):
        assert _voucher_sources.city_code(entry, city) == code


def test_city_code_lookup_normalizes_the_suffix() -> None:
    entry = _sources_data()["aggregators"]["bendibao"]
    assert _voucher_sources.city_code(entry, "合肥") == "hf"
    assert _voucher_sources.city_code(entry, "合肥市") == "hf"


def test_city_code_lookup_never_guesses() -> None:
    """The cost of guessing pinyin: a guessed code 404s, and a 404 looks like "this city has no coupons"."""
    entry = _sources_data()["aggregators"]["bendibao"]
    assert _voucher_sources.city_code(entry, "霍尔果斯") is None
    assert _voucher_sources.city_code(entry, "hefei") is None


def test_topic_url_pattern_comes_from_data_not_code() -> None:
    entry = _sources_data()["aggregators"]["bendibao"]
    assert _voucher_sources.topic_url(entry, "hf") == "https://m.hf.bendibao.com/news/zhuantixiaofeiquan/"


def test_a_malformed_source_definition_fails_loudly() -> None:
    """A missing field must raise, not be defaulted in code; that would be a second configuration."""
    with pytest.raises(ValueError, match="缺少"):
        _voucher_sources.aggregator({"aggregators": {"x": {"name": "X"}}}, "x")


async def test_the_note_forbids_inferring_validity_from_the_article_date(page: Any) -> None:
    """A known pitfall: an article is `recent` (147 days ago) but its coupon was valid for 2 days and expired long ago.

    So the fields are named `published` / `clue_freshness` (freshness of the clue), and the note must state that the
    claim window is to be read from the source text, or the model uses the article date as the coupon's validity.
    """
    page(_page(f"合肥汽车消费券 {_iso(5)}"))

    data = await _call(city="合肥")
    note = data["note"]
    assert "不是券的有效期" in note
    assert "valid_from" in note and "valid_to" in note
    assert "不许因为文章还新就说「能领」" in note

    clue = data["clues"][0]
    assert "published" in clue and "clue_freshness" in clue
    assert "date" not in clue, "字段名不能叫 date —— 会被读成「券的日期」"
    assert "freshness" not in clue, "字段名不能叫 freshness —— 会被读成「券的时效」"


# --------------------------------------------------------------------------- #
# 6. Official entry points: a checked list, not written from memory
# --------------------------------------------------------------------------- #


def test_the_registry_records_a_verified_official_entry() -> None:
    """Section 4, "the source list comes before the data": to stay maintainable, an official entry must be stored with
    its evidence.

    A bare URL gives the next person no way to judge whether it still counts, so they must recheck it and the list was
    maintained for nothing.
    """
    official = _sources_data().get("official")
    assert official, "注册表里没有 official 段"
    entry = official["mofcom_promotion"]
    assert entry["tier"] == "official"
    assert "{n}" in entry["list_url"], "分页占位符丢了就没法翻页"
    assert entry["verified_at"]
    assert len(entry["evidence"]) >= 3, "至少要记下几条验证证据"
    assert entry["coverage"], "必须写明覆盖范围 —— 官方源也不保证每个城市都有"


def test_failed_candidates_are_recorded_so_nobody_reprobes_them() -> None:
    """Record dead ends too, or a later person walks the same path again."""
    rejected = _sources_data().get("rejected")
    assert rejected, "至少该记下探过但不行的候选"
    for item in rejected:
        assert item["url"].startswith("https://")
        assert item["why"], f"{item['url']} 没说为什么不行"
        assert item["verified_at"]


def test_both_source_tiers_are_declared_apart() -> None:
    """Official sources and aggregators differ (one authoritative but maybe not covering your city, the other finer by
    city but lagging); each has a tier so reports can tell them apart and not present an aggregator as the official
    line."""
    data = _sources_data()
    tiers = {data["official"]["mofcom_promotion"]["tier"]} | {v["tier"] for v in data["aggregators"].values()}
    assert tiers == {"official", "aggregator"}


# --------------------------------------------------------------------------- #
# 7. The general-search route: reuse it instead of scraping HTML; parse by the real return shape
# --------------------------------------------------------------------------- #

#: A sample of the serper return shape (all fields, snippet removed; city and links are examples).
#: A parser that has not seen this shape would drop all of Serper's English dates.
_SERPER_SAMPLE = (
    '{"searchParameters": {"q": "西安 消费券", "type": "search", "num": 5, "page": 1, "engine": "google"},'
    ' "credits": 1,'
    ' "organic": ['
    '{"title": "西安发放餐饮住宿消费券", "link": "http://m.cnwest.com/sxxw/a/2026/08/27/23420792.html",'
    ' "date": "Aug 27, 2026", "position": 1},'
    '{"title": "2026年西安市西咸新区消费券领取指南（时间+入口+流程）",'
    ' "link": "https://xa.bendibao.com/live/2026810/1.shtm", "date": "Aug 10, 2026", "position": 2}'
    "]}"
)


@pytest.fixture
def fake_search(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Replace the general search tool with fixed returns; tests need no SERPER_API_KEY and no network."""

    def _install(result: str) -> None:
        async def _fake(*, q: str, num: str = "10", **_kw: Any) -> str:
            assert q.strip(), "查询词不该是空的"
            return result

        monkeypatch.setattr(_voucher_clues.web_search, "serper_google_search", _fake)

    return _install


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-08-27", "2026-08-27"),
        ("Aug 27, 2026", "2026-08-27"),
        ("Aug 5, 2026", "2026-08-05"),
        ("September 30, 2026", "2026-09-30"),  # full month names also work (the first three letters decide the month)
        ("昨天", None),
        ("", None),
        (None, None),
    ],
)
def test_search_dates_are_normalized_or_left_empty(raw: Any, expected: str | None) -> None:
    """serper's ``date`` is written like ``"Aug 27, 2026"`` with an English month, not ISO.

    Accepting only ISO would drop every search result as ``undated`` although each has a date, defeating the freshness
    tiers and leaving "claimable" stuck on undated.
    """
    published, age = _voucher_clues._date_hint(raw, TODAY)
    assert published == expected
    assert (age is None) == (expected is None)


def test_links_are_collected_without_hardcoding_a_key_name() -> None:
    """Collect by shape (objects with link + title) and do not hard-code ``organic``: serper has a dozen verticals with
    different wrapper keys, and hard-coding one silently returns empty on another."""
    out: list[dict[str, Any]] = []
    _voucher_clues._collect_links(json.loads(_SERPER_SAMPLE), out)
    assert [r["url"] for r in out] == [
        "http://m.cnwest.com/sxxw/a/2026/08/27/23420792.html",
        "https://xa.bendibao.com/live/2026810/1.shtm",
    ]


def test_nested_shapes_are_also_collected() -> None:
    """Another vertical (such as news) has a different wrapper key and must be collected too."""
    payload = {"news": [{"items": [{"title": "某某市消费券发放", "link": "https://example.gov.cn/a"}]}]}
    out: list[dict[str, Any]] = []
    _voucher_clues._collect_links(payload, out)
    assert [r["url"] for r in out] == ["https://example.gov.cn/a"]


async def test_search_clues_are_built_from_the_real_payload(page: Any, fake_search: Any) -> None:
    """The whole search route: shape sample in, clues out; dates must enter the freshness tiers, not all be undated."""
    page(None)  # neither aggregator nor official can be fetched, only search remains
    fake_search(_SERPER_SAMPLE)

    data = await _call(city="西安")
    assert data["ok"] is True
    assert data["paths"]["search"]["ok"] is True
    assert data["totals"]["by_via"] == {"search": 2}
    assert data["totals"]["by_clue_freshness"]["undated"] == 0, "样本里的日期应当被解析出来"
    assert all(c["via"] == "search" for c in data["clues"])


async def test_an_unavailable_generic_tool_never_falls_back_to_scraping(page: Any, fake_search: Any) -> None:
    """When general search is unavailable, report the error honestly; do not fall back to scraping search-engine HTML.

    That is the degraded path named in the module note of the general search tool (search.py): "scraping
    search-engine HTML, which returns plausible-looking garbage rather than an honest error".
    """
    page(None)
    fake_search("SERPER_API_KEY is empty!")

    data = await _call(city="合肥")
    assert data["paths"]["search"]["ok"] is False
    assert "不可用" in data["paths"]["search"]["note"]
    assert "clues" not in data  # all three routes empty -> only the reason


async def test_a_non_json_search_result_is_reported_not_guessed(page: Any, fake_search: Any) -> None:
    page(None)
    fake_search("<html>some search page</html>")

    data = await _call(city="合肥")
    assert data["paths"]["search"]["ok"] is False
    assert "JSON" in data["paths"]["search"]["note"]


# --------------------------------------------------------------------------- #
# 8. Official list: provincial items must not vanish because the query is a city
# --------------------------------------------------------------------------- #

#: The official list is national (the data below is an example) and provincial activities are often written
#: as 「某某省…」. Filtering by city name would miss them, and provincial activities usually cover the capital;
#: a city name alone misses them, and adding the province name matches.
_OFFICIAL_PAGE = (
    "<html><body><ul>"
    '<li><a href="/news/123/2026/9/a.html">安徽省铜陵市启动金秋消费季活动 2026-08-31</a></li>'
    '<li><a href="/news/123/2026/9/b.html">河南有奖发票活动全省推广 2026-09-18</a></li>'
    '<li><a href="/news/123/2026/9/c.html">合肥市发放新一轮消费券 2026-09-10</a></li>'
    "</ul></body></html>"
)


async def test_official_list_matches_the_province_too(page: Any) -> None:
    page(_OFFICIAL_PAGE)
    entry = {"list_url": "https://example.gov.cn/saleinfo/page{n}.html", "host_url": "https://example.gov.cn"}

    only_city = await _voucher_clues._official_clues(entry, "合肥", "", 1, TODAY)
    assert [c["title"] for c in only_city] == ["合肥市发放新一轮消费券"]

    with_province = await _voucher_clues._official_clues(entry, "合肥", "安徽省", 1, TODAY)
    titles = [c["title"] for c in with_province]
    assert "安徽省铜陵市启动金秋消费季活动" in titles, titles
    assert "河南有奖发票活动全省推广" not in titles, "别的省不该被匹配进来"
    assert len(titles) == 2


async def test_search_runs_every_template_not_just_the_first_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local vouchers fluctuate and one query recalls too little: a narrow query often returns nothing while a wide one
    does, and the reverse.

    So all templates are run and merged, not "stop at the first with results"; two templates each giving one result pin
    it.
    """
    calls: list[str] = []

    async def _fake(*, q: str, num: str = "10", **_kw: Any) -> str:
        calls.append(q)
        payload = {
            "organic": [
                {
                    "title": f"{q} 的结果条目",
                    "link": f"https://example.gov.cn/{len(calls)}.html",
                    "date": "Sep 10, 2026",
                }
            ]
        }
        return json.dumps(payload, ensure_ascii=False)

    # Set with monkeypatch by string name: `serper_google_search` is injected onto the search module by the @mcp
    # decorator at import time, invisible to static analysis, so direct assignment/deletion would be reported by ty
    # as unresolved-attribute.
    monkeypatch.setattr(_voucher_clues.web_search, "serper_google_search", _fake)
    got, why = await _voucher_clues._search_clues("合肥", "餐饮", ["{city} 消费券", "{city} {category} 消费券"])

    assert len(calls) == 2, f"两个模板都该跑, 实际: {calls}"
    assert len(got) == 2, "两个模板的结果都要合并进来"
    assert why == ""


# --------------------------------------------------------------------------- #
# 9. A clue's `url` must be directly openable; a relative path is not a URL
# --------------------------------------------------------------------------- #
#
# This locks a defect visible only in a real end-to-end run: the official list and the aggregator both give
# in-site relative hrefs (`/news/123/2026/9/xxx.html`) and neither route made them absolute. A clue exists so the
# agent opens that page and copies the terms; a relative path is resolved by the browser against the current
# page, giving a 404 at best, and a 404 looks the same as "no coupons here", the costliest silent error here.
#
# Per-route criteria alone cannot cover it: a fixture using only **absolute** hrefs, or asserting only `title`
# and not `url`, would not show the gap. So besides the two per-route criteria there is a general one: whichever
# route a url comes from, it must be absolute.


def test_parse_clues_resolves_relative_hrefs() -> None:
    """The aggregator route's relative href is made absolute against the address of the fetched page; leave absolute
    ones
    alone."""
    html = (
        "<html><body>"
        '<a href="/news/123/2026/9/a.html">合肥市发放新一轮消费券 2026-09-10</a>'
        '<a href="https://other.example.com/b.html">合肥市餐饮消费券 2026-09-11</a>'
        "</body></html>"
    )

    out = _voucher_clues._parse_clues(html, TODAY, "https://m.hf.bendibao.com/news/zhuantixiaofeiquan/")

    # Compare by title -> url, independent of order: `_parse_clues` sorts by date descending, and order is not what
    # this criterion is about (another one covers it).
    assert {c["title"]: c["url"] for c in out} == {
        "合肥市发放新一轮消费券": "https://m.hf.bendibao.com/news/123/2026/9/a.html",
        "合肥市餐饮消费券": "https://other.example.com/b.html",
    }


async def test_official_clues_resolve_without_a_host_url_key(page: Any) -> None:
    """The official route's relative href is resolved against the page actually fetched, not the registry's `host_url`.

    `host_url` is deliberately not given: the shipped registry has no such key. An implementation of
    `entry["host_url"] + href` would be `"" + href`, a dead prefix, and a fixture that passed `host_url` itself would
    stay green. Feed inputs in the shipped shape.
    """
    page('<html><body><a href="/news/123/2026/9/c.html">合肥市发放新一轮消费券 2026-09-10</a></body></html>')
    entry = {"list_url": "https://example.gov.cn/saleinfo/page{n}.html"}

    out = await _voucher_clues._official_clues(entry, "合肥", "", 1, TODAY)

    assert [c["url"] for c in out] == ["https://example.gov.cn/news/123/2026/9/c.html"]


async def test_every_clue_url_is_openable(page: Any) -> None:
    """General criterion: whichever route a clue comes from, its `url` must be a directly openable absolute address.

    The fixture deliberately uses relative hrefs only, as real channels do. The criterion is independent of the route,
    so any channel added later that forgets normalisation turns this red.
    """
    page('<html><body><a href="/news/123/2026/9/a.html">合肥市发放新一轮消费券 2026-09-10</a></body></html>')

    data = await _call(city="合肥")

    clues = data["clues"]
    assert clues, "这个夹子本该至少产出一条线索, 否则判据本身失效了"
    bad = [(c["via"], c["url"]) for c in clues if not str(c["url"]).startswith("http")]
    assert not bad, f"这些线索的 url 打不开: {bad}"
