"""Regression criteria for fill-in suggestions (`suggest_fill`): how far to the threshold, what to add.

The key assertions require that "buying more costs more" appears in the result. A tool that reports only
savings misleads users: with the national subsidy limited to one item per category, a second item adds
spend, not subsidy.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agents.desktop.tools import _offer_engine
    from agents.desktop.tools import saving_calc as _saving_calc
else:
    import _offer_engine
    import saving_calc as _saving_calc


def _order(**over: Any) -> dict[str, Any]:
    base = {"结算价": 299, "品类": "餐饮", "城市": "合肥", "日期": "2026-04-30"}
    base.update(over)
    return base


def _fill(order: dict[str, Any], rules: list[dict[str, Any]], candidates: list[dict[str, Any]]) -> dict[str, Any]:
    return _offer_engine.suggest_fill(order, rules, candidates)


# --------------------------------------------------------------------------- #
# Fill-ins that pay off and fill-ins that cost more: both directions must be reported
# --------------------------------------------------------------------------- #

_THRESHOLD_300 = {"id": "t300", "名称": "满300减50", "类型": "满减", "门槛": 300, "面额": 50}


def test_a_one_yuan_gap_is_worth_filling() -> None:
    """1 yuan short of the threshold: adding 5 yuan activates the 50 yuan coupon, net change negative = worthwhile."""
    out = _fill(_order(结算价=299), [_THRESHOLD_300], [{"id": "f1", "名称": "5元小物", "单价": 5}])
    assert out["ok"] is True
    assert out["差额"]["差额"] == 1.0, out["差额"]
    top = out["建议"][0]
    # 304 reaches the threshold, minus 50 -> 254 paid; baseline is 299 (no coupon usable) -> net change -45
    assert top["净变化"] == -45.0, top
    assert top["结论"] == "值得"
    assert out["结论"] == "可以凑单"


def test_filling_that_costs_more_than_it_saves_is_still_reported() -> None:
    """Filling up costs more: must appear in the result, marked as not worthwhile.

    Settlement 299, threshold 300, face value 20; candidate 200. Filling gains only a 20 coupon but spends 200.
    """
    out = _fill(
        _order(结算价=299),
        [{"id": "t300", "名称": "满300减20", "类型": "满减", "门槛": 300, "面额": 20}],
        [{"id": "big", "名称": "200元商品", "单价": 200}],
    )
    assert out["建议"], "不划算的组合也必须出现"
    entry = out["建议"][0]
    assert entry["结论"] == "不划算", entry
    assert entry["加购"] == "200元商品"
    assert "下界" in entry["依据"] or "不划算" in entry["结论"]
    assert out["结论"] == "没有能省钱的凑法", "一个划算的都没有时不许硬凑一个建议"


def test_pruning_never_changes_the_verdict() -> None:
    """Pruning removes recomputation, not the conclusion: pruned combinations are still reported as not worthwhile."""
    out = _fill(
        _order(结算价=299),
        [{"id": "t300", "名称": "满300减20", "类型": "满减", "门槛": 300, "面额": 20}],
        [{"id": "big", "名称": "200元商品", "单价": 200}],
    )
    assert out["剪枝数"] >= 1, "这个组合应当被下界剪掉"
    assert any(e["结论"] == "不划算" for e in out["建议"]), "剪枝不等于可以不报"


def test_no_candidate_means_say_so_plainly() -> None:
    """With no candidates, say there is no money-saving fill-in instead of inventing a suggestion."""
    out = _fill(_order(结算价=299), [_THRESHOLD_300], [])
    assert out["建议"] == []
    assert out["结论"] == "没有能省钱的凑法"


def test_the_quota_is_why_a_second_unit_does_not_help() -> None:
    """The national subsidy limit of one item per category blocks fill-in: a second item adds spend only.

    This needs the card's machine value `quota_per_category`; previously only the display text `quota_label`
    existed.
    """
    rule = {
        "id": "guobu",
        "名称": "国补",
        "类型": "比例补贴",
        "比例": 0.15,
        "封顶": 1500,
        "限购": {"每人每类件数": 1},
    }
    out = _fill(
        _order(结算价=3000, 品类="空调", 件数=1),
        [rule],
        [{"id": "same", "名称": "同款空调", "单价": 3000, "品类": "空调"}],
    )
    assert out["建议"], out
    entry = out["建议"][0]
    assert entry["结论"] == "不划算", entry
    # This one is usually cut by the lower bound (adding 3000 cannot save back 450 of subsidy), so the net
    # change may appear only as a bound; either form counts as reported unprofitable.
    delta = entry.get("净变化", entry.get("净变化下界"))
    assert delta is not None and delta > 0, "第二件拿不到补贴, 只多花 3000"


def test_the_baseline_is_the_engine_result_not_a_hand_count() -> None:
    """The fill-in baseline must come from the engine, together with the rules it was computed under."""
    out = _fill(_order(结算价=299), [_THRESHOLD_300], [{"id": "f1", "名称": "5元小物", "单价": 5}])
    assert out["基线"]["到手价"] == 299.0, "基线是券前价(299 没到门槛, 无券可用)"
    assert out["基线"]["共减"] == 0.0
    assert out["engine"] == _offer_engine.LOCAL_ENGINE
    assert out["口径标签"]


def test_an_empty_rule_list_is_a_loud_failure_not_a_zero() -> None:
    out = _offer_engine.suggest_fill(_order(), [], [{"id": "f1", "名称": "x", "单价": 5}])
    assert out["ok"] is False, "没有规则可算时不许回一个 0 元的建议"


def test_non_object_candidates_are_skipped_not_crashed() -> None:
    out = _offer_engine.suggest_fill(_order(), [_THRESHOLD_300], ["不是对象", {"名称": "没单价"}])
    assert out["ok"] is True
    assert out["建议"] == []


async def test_fill_candidates_ride_through_saving_calc() -> None:
    """Fill-in candidates are a normal `saving_calc` input, not an internal hook for unit tests."""
    payload = json.loads(
        await _saving_calc.saving_calc(
            order_json=json.dumps(_order(结算价=299), ensure_ascii=False),
            rules_json=json.dumps([_THRESHOLD_300], ensure_ascii=False),
            fill_candidates_json=json.dumps([{"id": "f1", "名称": "5元小物", "单价": 5}], ensure_ascii=False),
        )
    )
    assert payload["ok"] is True
    assert payload["凑单"]["建议"][0]["结论"] == "值得"
