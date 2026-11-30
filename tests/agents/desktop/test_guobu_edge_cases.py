"""Edge cases of the national-subsidy tools, each with the answer it must give.

Every case either returns the correct answer or says plainly that the tool cannot tell
(``status == "unknown"``). A silent wrong yes or no is the failure these tests guard against.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from agents.desktop.tools import _guobu_categories, policy_query, review_search, subsidy_calc
else:
    import _guobu_categories
    import policy_query
    import review_search
    import subsidy_calc

CARD_PATH = Path(__file__).resolve().parents[3] / "agents" / "desktop" / "fact-cards" / "guobu-2026.yaml"


def _names() -> tuple[str, ...]:
    card: dict[str, Any] = yaml.safe_load(CARD_PATH.read_text(encoding="utf-8"))
    return tuple(card["categories"])


async def _calc(**kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("price_basis", "结算价")
    return json.loads(await subsidy_calc.subsidy_calc(**kwargs))


# 1, 2: the card's own wording and its synonyms are grade 1.


@pytest.mark.parametrize(
    "level",
    ["一级能效/水效", "1 级能效/水效", "一级能效等级", "国家一级能效", "1级(能效)", "一级能效或水效", "一级（能效）"],  # noqa: RUF001 -- full-width brackets are the user's wording
)
async def test_grade_one_spellings_are_accepted(level: str) -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level=level)
    assert payload["ok"] is True, payload
    assert payload["status"] == "eligible"


@pytest.mark.parametrize("level", ["二级", "2级能效", "国家二级能效"])
async def test_a_recognised_lower_grade_is_ineligible(level: str) -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level=level)
    assert payload["status"] == "ineligible"
    assert "不符合" in payload["reason"]


# 3: a level the tool cannot read is unknown, not ineligible.


@pytest.mark.parametrize("level", ["1.5匹", "不是1级", "一二级", "A++"])
async def test_an_unreadable_energy_level_is_unknown(level: str) -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level=level)
    assert payload["ok"] is False
    assert payload["status"] == "unknown"
    assert payload["need_energy_level"] is True
    assert "不符合" not in payload["reason"]


# 4: category matching ignores case and knows brand names.


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("iPad", "平板"),
        ("IPAD", "平板"),
        ("iPad Air 13", "平板"),
        ("iPhone 17", "手机"),
        ("iphone 17 pro max", "手机"),
        ("MacBook Pro", "电脑"),
        ("ThinkPad X1", "电脑"),
        ("Apple Watch Series 11", "手表"),
    ],
)
def test_brand_names_normalize_to_a_category(token: str, expected: str) -> None:
    assert _guobu_categories.match_category(token, _names()) == expected


@pytest.mark.parametrize("token", ["iPhone 手机壳", "iPad 保护套", "MacBook 电脑包"])
def test_brand_accessories_are_not_the_device(token: str) -> None:
    assert _guobu_categories.match_category(token, _names()) is None


# 5: the unknown-category message does not tell the user the item is excluded.


async def test_unknown_category_message_does_not_claim_exclusion() -> None:
    payload = await _calc(price=2000, category="电视柜", energy_level="一级")
    assert payload["status"] == "unknown"
    assert "手机壳" not in payload["reason"]
    assert "非国补品类" not in payload["reason"]


async def test_ipad_is_computed_as_a_tablet() -> None:
    payload = await _calc(price=4999, category="iPad")
    assert payload["status"] == "eligible"
    assert payload["kind"] == "平板"


# 6: the user can say this year's quota is used.


async def test_a_used_quota_means_no_subsidy() -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level="一级", quota_used=1)
    assert payload["status"] == "ineligible"
    assert payload["subsidy"] == 0
    assert "已经用完" in payload["reason"]


async def test_an_unused_quota_is_stated_not_assumed() -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level="一级", quota_used=0)
    assert payload["status"] == "eligible"
    assert "按未使用计算" not in payload["assumption"]
    assert "已用过 0 件" in payload["assumption"]


async def test_an_undeclared_quota_is_still_disclosed() -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level="一级")
    assert "按未使用计算" in payload["assumption"]


# 7: buying two gives one subsidy.


async def test_the_second_unit_gets_no_subsidy() -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level="一级", quantity=2)
    assert payload["status"] == "eligible"
    assert payload["件数"] == 2
    assert payload["补贴件数"] == 1
    assert payload["补贴"] == 450.0
    assert payload["到手价"] == 5550.0
    assert "其余按原价" in payload["assumption"]


async def test_a_bad_quantity_is_refused() -> None:
    payload = await _calc(price=3000, category="冰箱", energy_level="一级", quantity=0)
    assert payload["status"] == "unknown"


# 8: policy_query says which level of policy applies and that local rules are unknown.


async def test_region_reaches_the_policy_payload() -> None:
    shandong = json.loads(await policy_query.policy_query(subject="手机", region="山东"))["policy"]
    jiangsu = json.loads(await policy_query.policy_query(subject="手机", region="江苏"))["policy"]
    assert shandong != jiangsu
    for region, policy in (("山东", shandong), ("江苏", jiangsu)):
        assert policy["适用范围"] == "全国"
        assert region in policy["地方细则"]
        assert "未知" in policy["地方细则"]


async def test_no_region_still_says_local_policy_is_unknown() -> None:
    policy = json.loads(await policy_query.policy_query(subject="手机"))["policy"]
    assert "未知" in policy["地方细则"]


# 9: a phone above the national gate is unknown, because the card holds no Shandong data.


async def test_a_phone_above_the_gate_is_unknown_not_rejected() -> None:
    payload = await _calc(price=6100, category="手机", region="山东")
    assert payload["ok"] is False
    assert payload["status"] == "unknown"
    assert payload["subsidy"] == 0
    assert "山东" in payload["local_policy"]
    assert "未知" in payload["local_policy"]
    assert "不得断言" in payload["reason"]


def test_the_card_invents_no_local_numbers() -> None:
    notes = yaml.safe_load(CARD_PATH.read_text(encoding="utf-8"))["notes"]
    assert "上限 1000" not in notes["over_gate_hint"]
    assert "10%" not in notes["over_gate_hint"]


# 10: the price basis is part of the input.


async def test_a_list_price_is_not_computed() -> None:
    payload = await _calc(price=4099, price_basis="标价", category="空调", energy_level="一级")
    assert payload["ok"] is False
    assert payload["status"] == "unknown"
    assert payload["need_settlement_price"] is True
    assert payload["subsidy"] == 0


async def test_a_settlement_price_is_labelled() -> None:
    payload = await _calc(price=4099, category="空调", energy_level="一级")
    assert payload["结算价"] == 4099.0


# 11: review_search has a source for every subsidy category and none for headphones.


def test_review_search_covers_every_guobu_category() -> None:
    covered = {key for key in _names() if review_search._category_sources(key)}
    assert covered == set(_names()), sorted(set(_names()) - covered)


@pytest.mark.parametrize(
    ("token", "key"), [("笔记本", "电脑"), ("游戏本", "电脑"), ("iPad", "平板"), ("电冰箱", "冰箱")]
)
def test_review_search_resolves_aliases(token: str, key: str) -> None:
    assert review_search._category_sources(token) == review_search._CATEGORY_SOURCES[key]


def test_review_search_has_no_source_for_non_subsidy_items() -> None:
    assert review_search._category_sources("耳机") == []
    assert review_search._category_sources("电视柜") == []
