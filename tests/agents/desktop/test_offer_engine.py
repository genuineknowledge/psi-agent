"""Regression criteria for `_offer_engine` / `saving_calc`, the generic offer-calculation engine.

The requirement is one engine, with each scenario only filling in rules. So the first group of criteria checks
that the engine's output equals the live `subsidy_calc`, which has a golden dataset; that is what shows it is
generic and not another scenario-specific calculator.

The other three groups:

- Every rule source enters the same engine: fixed parameters are adapted from the fact card (`card=`),
  fragmented ones are arranged by the caller as JSON (`rules_json=`). Both go through the same `compute`.
- Say when a judgment is uncertain: every unusable rule must carry a reason a person can read, since the result
  is used to explain to the user and an empty reason makes the model invent one.
- Ontology seam: the engine name is a single field (`engine`); the input and output shapes do not depend on it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from agents.desktop.tools import _offer_engine
    from agents.desktop.tools import saving_calc as _saving_calc
else:
    import _offer_engine
    import saving_calc as _saving_calc


async def _calc(**kwargs: Any) -> dict[str, Any]:
    return json.loads(await _saving_calc.saving_calc(**kwargs))


def _order(**over: Any) -> str:
    base = {"结算价": 200, "品类": "餐饮", "城市": "合肥", "日期": "2026-04-30"}
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


# Three tiers of the Feixi May Day dining coupon, read from the source text in an end-to-end run.
FEIXI = [
    {"id": "f30", "名称": "满30减7.8", "类型": "满减", "门槛": 30, "面额": 7.8},
    {"id": "f100", "名称": "满100减18.8", "类型": "满减", "门槛": 100, "面额": 18.8},
    {"id": "f200", "名称": "满200减28.8", "类型": "满减", "门槛": 200, "面额": 28.8},
]


def _rules(*rules: dict[str, Any]) -> str:
    return json.dumps(list(rules), ensure_ascii=False)


# A single coupon for threshold-boundary cases.
_THRESHOLD_300 = {"id": "t300", "类型": "满减", "门槛": 300, "面额": 50}


# --------------------------------------------------------------------------- #
# 1. Generality: aligned case by case with the live subsidy_calc
# --------------------------------------------------------------------------- #

# National-subsidy values are no longer compared with subsidy_calc here: it now calls this engine, so that
# would compare it with itself. The real pin is `test_subsidy_calc_golden.py`, whose golden output was frozen
# before the switch to the engine and must match exactly. Only an engine-side check stays: rules adapted from
# the fact card compute numbers consistent with the national-subsidy definition.


async def test_the_card_params_drive_the_engine_to_the_same_numbers() -> None:
    """`saving_calc(card=...)` takes the same path as `subsidy_calc`: card rates and caps -> engine."""
    for price, category, energy, expected in (
        (3000.0, "空调", "一级", 450.0),
        (12000.0, "空调", "一级", 1500.0),
        (5000.0, "手机", "一级", 500.0),
        (100.0, "洗衣机", "一级", 15.0),
    ):
        mine = await _calc(order_json=_order(结算价=price, 品类=category, 能效等级=energy), card="guobu-2026")
        assert mine["ok"] is True
        assert mine["最优"]["共减"] == expected, (category, price)


@pytest.mark.parametrize(
    ("price", "category", "energy"),
    [(6001.0, "手机", "一级"), (1500.0, "笔记本", "2级")],
)
async def test_a_rejected_case_still_returns_a_structured_conclusion(price: float, category: str, energy: str) -> None:
    """A blocked rule must not fail the whole call; return "unusable + reason", or the model has to invent one."""
    mine = await _calc(order_json=_order(结算价=price, 品类=category, 能效等级=energy), card="guobu-2026")
    assert mine["ok"] is True, "引擎应当永远给得出结构化结论"
    assert mine["不可用"] and mine["不可用"][0]["原因"]
    assert mine["最优"]["共减"] == 0


async def test_energy_shortfall_is_reported_with_a_readable_reason() -> None:
    mine = await _calc(order_json=_order(结算价=3000, 品类="空调", 能效等级="2级"), card="guobu-2026")
    reason = mine["不可用"][0]["原因"]
    assert "不满足前提" in reason
    assert "2级" in reason
    # The whitelist has a dozen spellings; do not dump all of it on the user
    assert reason.count("/") <= 4, reason


async def test_a_category_the_card_does_not_know_fails_before_computing() -> None:
    mine = await _calc(order_json=_order(结算价=3000, 品类="电视柜"), card="guobu-2026")
    assert mine["ok"] is False
    assert "电视柜" in mine["reason"]


# --------------------------------------------------------------------------- #
# 2. Two rule sources, one engine
# --------------------------------------------------------------------------- #


async def test_extracted_rules_go_through_the_same_engine() -> None:
    """Fragmented scenarios (local vouchers) have rules arranged as JSON on the spot, via the same path as the card."""
    mine = await _calc(order_json=_order(结算价=200), rules_json=json.dumps(FEIXI, ensure_ascii=False))
    assert mine["ok"] is True
    assert mine["engine"] == _offer_engine.LOCAL_ENGINE
    assert mine["最优"]["用"] == ["f200"]
    assert mine["最优"]["共减"] == 28.8
    assert mine["最优"]["到手价"] == 171.2


async def test_card_and_inline_rules_merge() -> None:
    mine = await _calc(
        order_json=_order(结算价=3000, 品类="空调", 能效等级="一级"),
        card="guobu-2026",
        rules_json=_rules({"id": "shop", "类型": "立减", "面额": 50}),
    )
    assert {u["id"] for u in mine["可用"]} == {"guobu-2026:空调", "shop"}


async def test_no_rules_at_all_is_a_loud_failure() -> None:
    mine = await _calc(order_json=_order())
    assert mine["ok"] is False
    assert "没有规则" in mine["reason"]


# --------------------------------------------------------------------------- #
# 3. Judgment: every unusable rule must say why
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("rule", "needle"),
    [
        ({"id": "a", "类型": "满减", "门槛": 500, "面额": 50}, "未达门槛"),
        (
            {"id": "b", "类型": "满减", "门槛": 1, "面额": 5, "有效期": {"起": "2026-01-01", "止": "2026-01-31"}},
            "已过期",
        ),
        (
            {"id": "c", "类型": "满减", "门槛": 1, "面额": 5, "有效期": {"起": "2026-12-01", "止": "2026-12-31"}},
            "尚未开始",
        ),
        ({"id": "d", "类型": "满减", "门槛": 1, "面额": 5, "适用品类": ["汽车"]}, "不适用品类"),
        ({"id": "e", "类型": "满减", "门槛": 1, "面额": 5, "适用城市": ["北京"]}, "不适用城市"),
        (
            {"id": "f", "类型": "满减", "门槛": 1, "面额": 5, "前提": [{"字段": "结算价", "不高于": 100}]},
            "不高于",
        ),
    ],
)
async def test_every_rejection_says_why(rule: dict[str, Any], needle: str) -> None:
    mine = await _calc(order_json=_order(结算价=200), rules_json=_rules(rule))
    assert mine["可用"] == []
    assert len(mine["不可用"]) == 1
    reason = mine["不可用"][0]["原因"]
    assert needle in reason, reason
    assert mine["不可用"][0]["id"] == rule["id"]


async def test_an_order_missing_a_field_a_rule_needs_is_rejected_not_guessed() -> None:
    """The rule limits the category but the order gives none; it must not pass by default."""
    mine = await _calc(
        order_json=json.dumps({"结算价": 200}, ensure_ascii=False),
        rules_json=_rules({"id": "a", "类型": "满减", "门槛": 1, "面额": 5, "适用品类": ["餐饮"]}),
    )
    assert "没给品类" in mine["不可用"][0]["原因"]


# --------------------------------------------------------------------------- #
# 4. Computing the money: five forms
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ({"id": "a", "类型": "满减", "门槛": 100, "面额": 20}, 20.0),
        ({"id": "b", "类型": "立减", "面额": 15}, 15.0),
        ({"id": "c", "类型": "折扣", "折扣": 0.9}, 20.0),  # 200 at 10% off, minus 20
        ({"id": "d", "类型": "折扣", "折扣": 0.5, "封顶": 60}, 60.0),
        ({"id": "e", "类型": "比例补贴", "比例": 0.15}, 30.0),
        ({"id": "f", "类型": "比例补贴", "比例": 0.15, "封顶": 25}, 25.0),
        ({"id": "g", "类型": "阶梯", "档位": [{"满": 100, "减": 10}, {"满": 200, "减": 45}]}, 45.0),
        ({"id": "h", "类型": "阶梯", "档位": [{"满": 100, "减": 10}, {"满": 500, "减": 99}]}, 10.0),
    ],
)
async def test_amounts_per_rule_type(rule: dict[str, Any], expected: float) -> None:
    mine = await _calc(order_json=_order(结算价=200), rules_json=_rules(rule))
    assert mine["可用"][0]["减"] == expected, mine["可用"][0]
    assert "算式" in mine["可用"][0]


async def test_a_discount_never_drives_the_price_below_zero() -> None:
    mine = await _calc(
        order_json=_order(结算价=10),
        rules_json=_rules({"id": "a", "类型": "立减", "面额": 50}),
    )
    assert mine["最优"]["共减"] == 10.0
    assert mine["最优"]["到手价"] == 0.0


# --------------------------------------------------------------------------- #
# 5. Plans: non-stackable rules are single-choice, stackable ones merge
# --------------------------------------------------------------------------- #


async def test_non_stackable_coupons_are_offered_one_at_a_time() -> None:
    mine = await _calc(order_json=_order(结算价=200), rules_json=json.dumps(FEIXI, ensure_ascii=False))
    for plan in mine["方案"]:
        assert len(plan["用"]) <= 1, plan
    assert mine["方案"][0]["共减"] == 28.8


async def test_stackable_coupons_are_offered_together() -> None:
    mine = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "a", "类型": "满减", "门槛": 100, "面额": 20, "可叠加": True},
            {"id": "b", "类型": "立减", "面额": 10, "可叠加": True},
        ),
    )
    assert mine["最优"]["用"] == ["a", "b"]
    assert mine["最优"]["共减"] == 30.0


async def test_no_usable_coupon_is_a_clean_zero_plan() -> None:
    mine = await _calc(
        order_json=_order(结算价=10),
        rules_json=_rules({"id": "a", "类型": "满减", "门槛": 500, "面额": 50}),
    )
    assert mine["最优"] == {"说明": "没有可用优惠", "用": [], "共减": 0.0, "到手价": 10.0}


# --------------------------------------------------------------------------- #
# 6. Structure and seams
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("rules", "code"),
    [
        ("[]", None),
        (json.dumps([{"类型": "满减", "门槛": 1, "面额": 1}]), "E_RULE_ID_MISSING"),
        (
            json.dumps([{"id": "a", "类型": "满减", "门槛": 1, "面额": 1}, {"id": "a", "类型": "立减", "面额": 1}]),
            "E_RULE_ID_DUPLICATE",
        ),
        (json.dumps([{"id": "a", "类型": "说不清", "面额": 1}]), "E_RULE_TYPE"),
        (json.dumps([{"id": "a", "类型": "满减", "门槛": 1}]), "E_RULE_FACE"),
        (json.dumps([{"id": "a", "类型": "折扣", "折扣": 95}]), "E_RULE_RATE"),
        (json.dumps([{"id": "a", "类型": "阶梯", "档位": []}]), "E_RULE_TIERS"),
        (
            json.dumps([{"id": "a", "类型": "满减", "门槛": 1, "面额": 1, "有效期": {"起": "2026-13-99"}}]),
            "E_RULE_DATE",
        ),
        (json.dumps([{"id": "a", "类型": "满减", "门槛": 1, "面额": 1, "前提": [{"字段": "x"}]}]), "E_RULE_COND"),
    ],
)
async def test_bad_rule_shapes_return_stable_codes(rules: str, code: str | None) -> None:
    mine = await _calc(order_json=_order(), rules_json=rules)
    if code is None:
        assert mine["ok"] is False  # empty rules array: reaches "no rules to compute"
        return
    assert mine["ok"] is False
    assert code in [e["code"] for e in mine["errors"]], mine["errors"]


async def test_every_success_payload_carries_the_quota_label_and_the_ordering_caveat() -> None:
    """The scope label and the "stacking order undetermined" notice must be in every successful return; they bound the
    result."""
    mine = await _calc(order_json=_order(结算价=200), rules_json=json.dumps(FEIXI, ensure_ascii=False))
    assert "结算页" in mine["口径标签"]
    assert mine["假设"] and "顺序" in mine["假设"][0]
    assert mine["规则来源"]["card"] is None


async def test_the_engine_seam_is_visible_in_the_payload() -> None:
    """Ontology seam: the return names who computed it; that field changes once the ontology is attached, the shape does
    not."""
    mine = await _calc(order_json=_order(结算价=200), rules_json=json.dumps(FEIXI, ensure_ascii=False))
    assert mine["engine"] == "local-rules"


async def test_bad_json_is_rejected_before_touching_anything() -> None:
    assert (await _calc(order_json="{not json"))["ok"] is False
    assert (await _calc(order_json=_order(), rules_json="{not json"))["ok"] is False
    assert (await _calc(order_json=_order(), rules_json='{"a": 1}'))["ok"] is False  # not an array


# --------------------------------------------------------------------------- #
# 7. Combination optimisation: stages / exclusion / three-state stackability / threshold basis / purchase limit / scope
#
# This group covers combination optimisation: which offers stack, which exclude each other, and in what order.
# The engine used to have a single `可叠加` boolean and hard-coded "add all rules in parallel on the original
# settlement price", which conflicts with the post-coupon base in `SKILL.md` constraint 12: for the typical
# national subsidy + platform coupon it over-reports the amount, and when the subsidy is not marked stackable
# the stacked route cannot be enumerated at all, so the "best" plan is off by a lot.
# --------------------------------------------------------------------------- #


async def test_the_subsidy_base_is_post_coupon_not_the_sticker_price() -> None:
    """45-yuan deviation: coupon in stage 0, national subsidy in stage 1; the subsidy base is the post-coupon
    price.

    Settlement 10000, coupon 300 -> base 9700 -> subsidy min(9700 x 15%, 1500) = 1455.
    Correct total reduction is 1755, paid 8245; the pre-fix wrong value was 1800 / 8200 (added in parallel on the
    original price).
    """
    mine = await _calc(
        order_json=_order(结算价=10000, 品类="空调"),
        rules_json=_rules(
            {"id": "coupon", "名称": "平台券", "类型": "立减", "面额": 300, "阶段": 0, "可叠加性": "可"},
            {
                "id": "guobu",
                "名称": "国补",
                "类型": "比例补贴",
                "比例": 0.15,
                "封顶": 1500,
                "阶段": 1,
                "可叠加性": "可",
            },
        ),
    )
    assert mine["最优"]["共减"] == 1755.0, mine["最优"]
    assert mine["最优"]["到手价"] == 8245.0, mine["最优"]
    # The stage breakdown must let a reader verify how the base changes; this is the checkable form of those 45 yuan.
    detail = mine["最优"]["阶段明细"]
    assert [(d["阶段"], d["基数"], d["减"]) for d in detail] == [(0, 10000.0, 300.0), (1, 9700.0, 1455.0)]


async def test_an_unconfirmed_stackability_still_offers_the_stacked_route() -> None:
    """255-yuan "best" regression: `可叠加性=未知` must yield both routes.

    Before the fix `可叠加` defaulted to false, so the "subsidy + coupon" route did not exist and "best" reported 8500,
    255 above the true best (8245). No source ever supported "the subsidy cannot stack".
    """
    mine = await _calc(
        order_json=_order(结算价=10000, 品类="空调"),
        rules_json=_rules(
            {"id": "coupon", "名称": "平台券", "类型": "立减", "面额": 300, "阶段": 0, "可叠加性": "可"},
            {
                "id": "guobu",
                "名称": "国补",
                "类型": "比例补贴",
                "比例": 0.15,
                "封顶": 1500,
                "阶段": 1,
                "可叠加性": "未知",
            },
        ),
    )
    by_used = {tuple(p["用"]): p for p in mine["方案"]}
    assert ("coupon", "guobu") in by_used, mine["方案"]
    assert by_used[("coupon", "guobu")]["到手价"] == 8245.0
    assert ("guobu",) in by_used, "未知也必须给出「单独用」那条路线"
    assert by_used[("guobu",)]["到手价"] == 8500.0
    # The stacked route must be labelled "unconfirmed", or the model will present "unknown" as "can stack".
    assert by_used[("coupon", "guobu")]["未确认"]
    assert "未确认" not in by_used[("guobu",)] or by_used[("guobu",)]["未确认"]
    assert mine["最优"]["用"] == ["coupon", "guobu"]


async def test_order_matters_only_for_proportional_rules() -> None:
    """Order matters only for ratio rules; this decides when stages must be declared.

    discount 0.9 + ratio subsidy 0.1, settlement 200. Same stage -> 20 + 20 = 40;
        discount in stage 0 and ratio subsidy in stage 1 -> 20 + 180 x 0.1 = 38.
    with a fixed-amount reduction, whose face value does not depend on the base, both orders give 40, so it must
         not be made base-scaled.
    """
    proportional = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "disc", "类型": "折扣", "折扣": 0.9, "阶段": 0, "可叠加性": "可"},
            {"id": "rate", "类型": "比例补贴", "比例": 0.1, "阶段": 1, "可叠加性": "可"},
        ),
    )
    assert proportional["最优"]["共减"] == 38.0

    same_stage = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "disc", "类型": "折扣", "折扣": 0.9, "阶段": 0, "可叠加性": "可"},
            {"id": "rate", "类型": "比例补贴", "比例": 0.1, "阶段": 0, "可叠加性": "可"},
        ),
    )
    assert same_stage["最优"]["共减"] == 40.0

    fixed = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "disc", "类型": "折扣", "折扣": 0.9, "阶段": 0, "可叠加性": "可"},
            {"id": "mj", "类型": "满减", "门槛": 100, "面额": 20, "阶段": 1, "可叠加性": "可"},
        ),
    )
    assert fixed["最优"]["共减"] == 40.0, "满减面额与基数无关 —— 分不分阶段都该是 40"


async def test_a_threshold_one_cent_short_is_rejected() -> None:
    """Threshold boundary: one cent short is not enough."""
    short = await _calc(order_json=_order(结算价=299.99), rules_json=_rules(_THRESHOLD_300))
    assert short["可用"] == []
    assert "未达门槛" in short["不可用"][0]["原因"]

    exact = await _calc(order_json=_order(结算价=300), rules_json=_rules(_THRESHOLD_300))
    assert exact["可用"] and exact["不可用"] == []


async def test_the_threshold_can_be_judged_on_the_original_price() -> None:
    """`门槛口径`: defaults to the stage base; an explicit `原价` uses the starting price.

    Discount 0.5 (stage 0) brings 100 to 50; spend-100-save-20 in stage 1 cannot reach the threshold on the stage base
    (50) but can on the original price (100). This is the other side of the national-subsidy digital rule
    "settlement price <= 6000 after discounts".
    """
    staged = await _calc(
        order_json=_order(结算价=100),
        rules_json=_rules(
            {"id": "half", "类型": "折扣", "折扣": 0.5, "阶段": 0, "可叠加性": "可"},
            {"id": "mj", "类型": "满减", "门槛": 100, "面额": 20, "阶段": 1, "可叠加性": "可"},
        ),
    )
    assert "未达门槛" in staged["不可用"][0]["原因"], staged

    original = await _calc(
        order_json=_order(结算价=100),
        rules_json=_rules(
            {"id": "half", "类型": "折扣", "折扣": 0.5, "阶段": 0, "可叠加性": "可"},
            {
                "id": "mj",
                "类型": "满减",
                "门槛": 100,
                "面额": 20,
                "阶段": 1,
                "门槛口径": "原价",
                "可叠加性": "可",
            },
        ),
    )
    assert original["不可用"] == []
    assert original["最优"]["共减"] == 70.0, "先减 50, 再减 20"


async def test_mutually_exclusive_coupons_never_appear_together() -> None:
    """Exclusion groups: at most one per group, without blocking each from stacking with a third.

    The old `_plans()` could not express this: it had only "each alone" and "all stackable together", so "A+C" and
    "B+C" did not exist.
    """
    mine = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "a", "类型": "立减", "面额": 50, "互斥组": ["平台系"], "可叠加性": "可"},
            {"id": "b", "类型": "立减", "面额": 40, "互斥组": ["平台系"], "可叠加性": "可"},
            {"id": "c", "类型": "立减", "面额": 30, "可叠加性": "可"},
        ),
    )
    combos = {tuple(sorted(p["用"])): p["共减"] for p in mine["方案"]}
    assert combos[("a", "c")] == 80.0
    assert combos[("b", "c")] == 70.0
    assert ("a", "b") not in combos and ("a", "b", "c") not in combos, "同组两条不许同时出现"


async def test_all_mutually_exclusive_leaves_only_single_rule_plans() -> None:
    """Fully exclusive: three in one group -> only three "each alone" plans remain."""
    mine = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "a", "类型": "立减", "面额": 50, "互斥组": ["x"], "可叠加性": "可"},
            {"id": "b", "类型": "立减", "面额": 40, "互斥组": ["x"], "可叠加性": "可"},
            {"id": "c", "类型": "立减", "面额": 30, "互斥组": ["x"], "可叠加性": "可"},
        ),
    )
    assert len(mine["方案"]) == 3, mine["方案"]
    assert all(len(p["用"]) == 1 for p in mine["方案"])
    assert [p["共减"] for p in mine["方案"]] == [50.0, 40.0, 30.0]


async def test_stage_has_no_effect_on_a_single_rule() -> None:
    """With a single rule, stage 0 and stage 1 give the same result; this guarantees no regression on the subsidy
    chain."""
    for stage in (0, 1):
        mine = await _calc(
            order_json=_order(结算价=3000, 品类="空调"),
            rules_json=_rules(
                {"id": "g", "类型": "比例补贴", "比例": 0.15, "封顶": 1500, "阶段": stage, "可叠加性": "可"}
            ),
        )
        assert mine["最优"]["共减"] == 450.0, stage


async def test_truncated_enumeration_says_so() -> None:
    """Enumeration truncation must be visible; when truncated, "best" may not be the global best."""
    rules = []
    for group in range(8):  # 8 exclusion groups of 2 rules each -> 2^8 = 256 combinations > limit 200
        for option, face in (("x", 10.0), ("y", 9.0)):
            rules.append(
                {
                    "id": f"g{group}{option}",
                    "类型": "立减",
                    "面额": face,
                    "互斥组": [f"g{group}"],
                    "可叠加性": "可",
                }
            )
    mine = await _calc(order_json=_order(结算价=5000), rules_json=_rules(*rules))
    assert mine["枚举"]["是否截断"] is True, mine["枚举"]
    assert any("截断" in a for a in mine["假设"]), mine["假设"]


async def test_a_mistyped_field_is_reported_not_swallowed() -> None:
    """Unknown fields must be reported; ignoring them silently meant a misspelt field name had no effect and no
    warning."""
    mine = await _calc(
        order_json=_order(结算价=200),
        rules_json=_rules(
            {"id": "a", "类型": "立减", "面额": 20, "互斥組": ["x"]}
        ),  # traditional-character 「組」 is a typo
    )
    assert mine["ok"] is True, "笔误不该废掉整次计算"
    assert any("互斥組" in w for w in mine["警示"]), mine["警示"]


async def test_quota_blocks_the_second_unit() -> None:
    """Purchase limit: "one per person per category" is a machine value; a second item must not count the subsidy
    again."""
    rule = {"id": "g", "类型": "比例补贴", "比例": 0.15, "封顶": 1500, "限购": {"每人每类件数": 1}}
    single = await _calc(order_json=_order(结算价=3000, 品类="空调", 件数=1), rules_json=_rules(rule))
    assert single["可用"] and single["不可用"] == []

    double = await _calc(order_json=_order(结算价=3000, 品类="空调", 件数=2), rules_json=_rules(rule))
    assert double["可用"] == []
    assert "每人每类" in double["不可用"][0]["原因"], double["不可用"]


async def test_platform_scope_is_matched_literally() -> None:
    """Scope: the coupon pack page's "platform only" is intersected with the order facts; the engine does a
    literal
    match only."""
    rule = {"id": "jd", "类型": "立减", "面额": 30, "适用平台": ["京东"]}
    other = await _calc(order_json=_order(结算价=200, 平台="淘宝"), rules_json=_rules(rule))
    assert "不适用平台" in other["不可用"][0]["原因"]

    same = await _calc(order_json=_order(结算价=200, 平台="京东"), rules_json=_rules(rule))
    assert same["可用"] and same["不可用"] == []


async def test_a_rule_that_needs_the_coupon_base_is_deferred_not_dropped() -> None:
    """The national-subsidy digital rule "settlement price <= 6000" is judged on the post-coupon price: 6100 minus a
    300 coupon qualifies.

    This is not leniency: the card says "settlement price <= 6000 (after discounts)" (`guobu-2026.yaml`). The engine
    used to judge on the original price, so a coupon that could save the subsidy did not.
    """
    rules = _rules(
        {"id": "coupon", "类型": "立减", "面额": 300, "阶段": 0, "可叠加性": "可"},
        {
            "id": "guobu",
            "类型": "比例补贴",
            "比例": 0.15,
            "封顶": 500,
            "阶段": 1,
            "可叠加性": "可",
            "前提": [{"字段": "结算价", "不高于": 6000, "说明": "价格门槛"}],
        },
    )
    mine = await _calc(order_json=_order(结算价=6100, 品类="手机"), rules_json=rules)
    assert mine["不可用"] == [], mine["不可用"]
    assert mine["最优"]["用"] == ["coupon", "guobu"]
    # Base 5800 x 15% = 870, capped at 500 for the digital tier -> 6100 - 300 - 500 = 5300
    assert mine["最优"]["到手价"] == 5300.0, mine["最优"]
