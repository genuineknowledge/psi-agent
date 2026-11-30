"""Behaviour the national-subsidy tools already get right and must keep."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from agents.desktop.tools import _guobu_categories, review_search, subsidy_calc
else:
    import _guobu_categories
    import review_search
    import subsidy_calc

CARD_PATH = Path(__file__).resolve().parents[3] / "agents" / "desktop" / "fact-cards" / "guobu-2026.yaml"


def _names() -> tuple[str, ...]:
    card: dict[str, Any] = yaml.safe_load(CARD_PATH.read_text(encoding="utf-8"))
    return tuple(card["categories"])


async def test_energy_whitelist_accepts_the_plain_spellings() -> None:
    for level in ("一级", "1级", "1级能效", "一级能耗", "国标一级"):
        payload = json.loads(
            await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="冰箱", energy_level=level)
        )
        assert payload["ok"] is True, level


def test_accessory_words_are_rejected() -> None:
    for token in ("电视柜", "空调扇", "手机壳", "洗衣机罩"):
        assert _guobu_categories.match_category(token, _names()) is None, token


def test_plain_aliases_normalize() -> None:
    for token, expected in (("笔记本", "电脑"), ("游戏本", "电脑"), ("平板电脑", "平板"), ("电冰箱", "冰箱")):
        assert _guobu_categories.match_category(token, _names()) == expected, token


async def test_the_quota_assumption_is_declared() -> None:
    payload = json.loads(
        await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="冰箱", energy_level="一级")
    )
    assert "名额" in payload["assumption"]


async def test_region_is_echoed_back() -> None:
    payload = json.loads(
        await subsidy_calc.subsidy_calc(
            price=3000, price_basis="结算价", category="冰箱", energy_level="一级", region="江苏"
        )
    )
    assert payload["region"] == "江苏"
    assert "江苏" in payload["region_basis"]


async def test_echoed_price_is_labelled() -> None:
    payload = json.loads(
        await subsidy_calc.subsidy_calc(price=4099, price_basis="结算价", category="空调", energy_level="一级")
    )
    assert payload["结算价"] == 4099.0
    assert "口径标签" in payload
    assert "公式" in payload


def test_review_search_helpers() -> None:
    assert review_search._category_sources("笔记本")
    assert review_search._category_sources("耳机") == []

    query = review_search._build_query("笔记本", 5000, 6000, "轻薄", "江苏")
    assert "笔记本" in query
    assert "5000" in query
    assert "江苏" in query

    kept = review_search._light_filter([{"title": "某笔记本评测"}, {"title": "中关村在线报价大全"}])
    assert [a["title"] for a in kept] == ["某笔记本评测"]
