"""Cross-layer criteria: clues -> rules -> money, the two seams must fit.

`voucher_clues` / `voucher_rules` / `saving_calc` / `_offer_engine` each have criteria (around 200 in all), but none
judges that they connect. Every layer can be green while a seam is wrong; a typical failure is `voucher_rules`
appearing nowhere in SKILL so it is never called: each layer is fine and nobody checks the middle.

So this file pins only what is visible across layers:

1. Shapes fit: the `rules` from `voucher_rules` can be `json.dumps`-ed straight into `saving_calc`'s `rules_json`.
   One returns `{ok, rules, missing, ...}` and the other wants a bare array, the easiest place to mis-wire.
2. The gate works across layers: a coupon with unreadable validity never enters `rules`, so it never appears under
   `可用`; it is not marked unusable, it never reaches the engine. This must be seen at the farthest downstream.
3. Mis-wiring is loud: passing the whole payload as `rules_json` must give `ok=false`. An interface that computes
   anyway would drop coupons yet stay green, the costliest error in this scenario.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion and resolves by package path. Same pattern as test_voucher_clues.py.
if TYPE_CHECKING:
    from agents.desktop.tools import saving_calc as _saving_calc
    from agents.desktop.tools import voucher_rules as _voucher_rules
else:
    import saving_calc as _saving_calc
    import voucher_rules as _voucher_rules

#: Drafts copied from the page. Shape follows the `voucher_rules` docs; `原文` is the page wording.
_DRAFTS: list[dict[str, Any]] = [
    {
        "id": "wh-canyin-30",
        "原文": "满30减7.8元",
        "来源": "https://m.wh.bendibao.com/news/123/2026/9/a.html",
        "核验于": "2026-09-21",
        "有效期": {"起": "2026-09-01", "止": "2026-12-31"},
        "适用品类": ["餐饮"],
        "适用城市": ["武汉"],
    },
    {
        "id": "wh-jiadian-1000",
        "原文": "满1000减100元",
        "来源": "https://m.wh.bendibao.com/news/123/2026/9/b.html",
        "核验于": "2026-09-21",
        "有效期": {"起": "2026-09-01", "止": "2026-12-31"},
        "适用品类": ["家电"],
        "适用城市": ["武汉"],
    },
    {
        "id": "wh-no-window",
        "原文": "满50减20元",
        "来源": "https://m.wh.bendibao.com/news/123/2026/9/c.html",
        "核验于": "2026-09-21",
        # Validity unreadable: one of the three hard gates. In the engine "no window" means always valid, so this one
        # must not enter rules, or an expired coupon would be treated as claimable.
        "有效期": {},
    },
]

#: A dining order. Both coupons clear the threshold (1200 > 30 / 1200 > 1000), so only the category can block one.
_ORDER = {"结算价": 1200, "品类": "餐饮", "城市": "武汉", "日期": "2026-09-21"}


async def _rules_payload() -> dict[str, Any]:
    return json.loads(await _voucher_rules.voucher_rules(json.dumps(_DRAFTS, ensure_ascii=False)))


async def _calc(rules_json: str) -> dict[str, Any]:
    return json.loads(await _saving_calc.saving_calc(json.dumps(_ORDER, ensure_ascii=False), rules_json))


async def test_drafts_become_rules_the_engine_accepts() -> None:
    """Cross-layer shape: `rules` from `voucher_rules` feeds `saving_calc` directly and computes.

    The minimal proof the chain is connected; no single layer's criteria can give it.
    """
    payload = await _rules_payload()
    assert payload["ok"] is True
    assert payload["rules"], "夹子该至少产出一条规则"

    calc = await _calc(json.dumps(payload["rules"], ensure_ascii=False))

    assert calc["ok"] is True, calc
    assert calc["engine"] == "local-rules"
    # Threshold and face value were extracted by `voucher_rules` from `原文` and carried to the final result
    available = {r["id"]: r for r in calc["可用"]}
    assert available["wh-canyin-30"]["减"] == 7.8
    assert calc["最优"]["到手价"] == 1192.2


async def test_terms_are_parsed_from_the_page_wording() -> None:
    """Face value and threshold come from the page text, not the model; the cross-layer evidence is in the later
    half."""
    payload = await _rules_payload()
    by_id = {r["id"]: r for r in payload["rules"]}

    assert by_id["wh-canyin-30"]["门槛"] == 30.0
    assert by_id["wh-canyin-30"]["面额"] == 7.8
    assert by_id["wh-jiadian-1000"]["门槛"] == 1000.0
    assert by_id["wh-jiadian-1000"]["面额"] == 100


async def test_a_voucher_without_a_window_never_reaches_the_engine() -> None:
    """Hard gate across layers: a coupon with unreadable validity is not in rules and so not in `可用`.

    The criterion is that it never appears downstream, not that downstream marks it unusable: the latter means it
    entered the engine with an invented validity, which is what must be prevented.
    """
    payload = await _rules_payload()

    assert "wh-no-window" not in {r["id"] for r in payload["rules"]}
    missing = {m["id"]: m for m in payload["missing"]}
    assert "wh-no-window" in missing, "被闸门挡下的券必须**带着原因**出现, 不能悄悄消失"
    assert "有效期" in missing["wh-no-window"]["why"]

    calc = await _calc(json.dumps(payload["rules"], ensure_ascii=False))
    everywhere = {r["id"] for r in calc["可用"]} | {r["id"] for r in calc["不可用"]}
    assert "wh-no-window" not in everywhere


async def test_the_engine_still_gates_on_category_across_the_seam() -> None:
    """Gates of both layers stack: a coupon can pass the three `voucher_rules` gates and still be blocked by the
    engine's category gate.

    This order is dining and the appliance coupon clears the threshold too, so only the category can block it. It
    shows both that no gate was bypassed and that passing the rules layer does not mean usable.
    """
    payload = await _rules_payload()
    calc = await _calc(json.dumps(payload["rules"], ensure_ascii=False))

    unavailable = {r["id"]: r for r in calc["不可用"]}
    assert "wh-jiadian-1000" in unavailable
    assert "品类" in unavailable["wh-jiadian-1000"]["原因"]


async def test_wiring_the_whole_payload_instead_of_rules_fails_loudly() -> None:
    """Mis-wiring must be loud: `rules_json` wants a bare array, not the whole `voucher_rules` return.

    This is the easiest mistake in the chain (the shapes differ by one layer), and an interface that computes anyway
    would drop coupons while staying green, so wrong input must fail loudly.
    """
    payload = await _rules_payload()
    calc = await _calc(json.dumps(payload, ensure_ascii=False))

    assert calc["ok"] is False
    assert "数组" in calc["reason"]


async def test_missing_rules_say_how_to_fix_instead_of_guessing() -> None:
    """The `missing` note must give a way out (go back to the page) and say why a value must not be made up.

    "This coupon is unusable" is not enough: the model has plausible defaults at hand (such as the article date as the
    validity), and the note must close that tempting wrong answer or it will fill one in.
    """
    payload = await _rules_payload()
    why = payload["missing"][0]["why"]

    assert "页面" in why, f"没给出路: {why}"
    # In the engine "no window" means always valid, which is why no default may be filled; the note must say so
    assert "一直有效" in why, f"没说清为什么要挡: {why}"


# --------------------------------------------------------------------------- #
# Cross-layer criteria for the stacking fields
#
# This group watches the seam of the combination-optimisation chain: the stackability / exclusion / ordering
# read on the page must pass through `voucher_rules` to the engine unchanged. The `voucher_rules` field
# whitelist used to allow only `可叠加`, so `互斥组` / `阶段` written by the model were silently dropped: it
# thought they applied but the rules never had them (plan appendix A.6). Silent drops are the hardest errors
# in this chain, since every layer's own criteria stay green.
# --------------------------------------------------------------------------- #

#: Two coupons read from a coupon-pack page: one says stackable (with basis), one says stackable but gives **no
#: source**.
_STACKING_DRAFTS: list[dict[str, Any]] = [
    {
        "id": "jd-plat-300",
        "原文": "立减300元",
        "来源": "https://quan.jd.com/user_quan.action",
        "核验于": "2026-09-30",
        "有效期": {"起": "2026-09-01", "止": "2026-10-31"},
        "阶段": 0,
        "可叠加性": "可",
        "可叠加依据": {
            "来源": "https://quan.jd.com/user_quan.action",
            "核验于": "2026-09-30",
            "原文": "可叠加",
        },
        "适用平台": ["京东"],
        "互斥组": ["平台系"],
    },
    {
        "id": "jd-shop-40",
        "原文": "满300减40元",
        "来源": "https://quan.jd.com/user_quan.action",
        "核验于": "2026-09-30",
        "有效期": {"起": "2026-09-01", "止": "2026-10-31"},
        # An assertion ("不可") without basis must degrade to `未知` and not be treated as fact.
        "可叠加性": "不可",
        # Declares exclusion with the platform coupon. Exclusion is a "both sides declare" relation: if only one side
        # names the group, the other is not in it and the two can still be used
        # together, as the end-to-end test pins.
        "互斥组": ["平台系"],
    },
]

#: The national-subsidy order: air conditioner, grade-1 efficiency, 10000 before coupons.
_STACKING_ORDER = {"结算价": 10000, "品类": "空调", "能效等级": "一级", "日期": "2026-09-30", "平台": "京东"}


async def _payload_for(drafts: list[dict[str, Any]]) -> dict[str, Any]:
    return json.loads(await _voucher_rules.voucher_rules(json.dumps(drafts, ensure_ascii=False)))


async def test_combination_fields_survive_the_guard_layer() -> None:
    """`阶段` / `互斥组` / `可叠加性` / `可叠加依据` / `适用平台` must reach the engine unchanged."""
    payload = await _payload_for(_STACKING_DRAFTS)
    rule = {r["id"]: r for r in payload["rules"]}["jd-plat-300"]

    assert rule["阶段"] == 0
    assert rule["互斥组"] == ["平台系"]
    assert rule["可叠加性"] == "可"
    assert rule["可叠加依据"]["原文"] == "可叠加"
    assert rule["适用平台"] == ["京东"]


async def test_a_stackability_claim_without_evidence_is_downgraded() -> None:
    """Assertions need provenance: `不可` without `可叠加依据` -> degraded to `未知` and recorded in `downgraded`.

    It does not go to `missing`: `missing` means the coupon did not enter rules, whereas here it did and only the
    stackability became "unknown"; mixing them would make the model tell the user the coupon is unusable.
    """
    payload = await _payload_for(_STACKING_DRAFTS)
    rule = {r["id"]: r for r in payload["rules"]}["jd-shop-40"]

    assert rule["可叠加性"] == "未知", "没依据的断言不许当事实"
    assert "jd-shop-40" in {d["id"] for d in payload["downgraded"]}
    assert "jd-shop-40" not in {m["id"] for m in payload["missing"]}, "券本身是好的, 不该被说成「没进来」"


async def test_an_unknown_draft_field_is_reported_not_dropped() -> None:
    """A misspelt field name must be reported; a silent drop would make people think it took effect."""
    payload = await _payload_for(
        [{**_STACKING_DRAFTS[0], "適用平台": ["京东"]}]
    )  # traditional-character 「適」 is a typo
    assert payload["未使用字段"], payload["未使用字段"]
    assert "適用平台" in payload["未使用字段"][0]["fields"]


async def test_stacking_survives_the_whole_chain_with_the_fact_card() -> None:
    """End to end: coupon draft (stage 0) + national-subsidy card (stage 1) -> the base is the post-coupon price.

    The full combination-optimisation chain and the criterion for computing the subsidy on the wrong base:
    settlement 10000 -> coupon 300 -> base 9700 -> subsidy min(9700 x 15%, 1500) = 1455 -> paid 8245.
    """
    payload = await _payload_for(_STACKING_DRAFTS)
    calc = json.loads(
        await _saving_calc.saving_calc(
            json.dumps(_STACKING_ORDER, ensure_ascii=False),
            json.dumps(payload["rules"], ensure_ascii=False),
            card="guobu-2026",
        )
    )

    assert calc["ok"] is True, calc
    assert calc["最优"]["用"] == ["jd-plat-300", "guobu-2026:空调"]
    assert calc["最优"]["共减"] == 1755.0, calc["最优"]
    assert calc["最优"]["到手价"] == 8245.0, calc["最优"]
    # The stage breakdown must let a reader verify how the base changes
    assert [(d["阶段"], d["基数"]) for d in calc["最优"]["阶段明细"]] == [(0, 10000.0), (1, 9700.0)]
    # The base basis must be in the result; this is the antidote to "a wrong base only computes silently wrong"
    assert calc["起点价口径"]


async def test_the_settlement_page_total_is_reconciled_not_trusted_blindly() -> None:
    """The checkout page's "total reduction" is authoritative and ours is a prediction; report differences instead of
    insisting."""
    rules = json.dumps(
        [{"id": "c", "类型": "立减", "面额": 300, "阶段": 0, "可叠加性": "可"}],
        ensure_ascii=False,
    )
    agree = json.loads(
        await _saving_calc.saving_calc(
            json.dumps({"结算价": 1000}, ensure_ascii=False),
            rules,
            observed_json=json.dumps({"平台共减": 300.0, "来源": "https://trade.jd.com/x"}, ensure_ascii=False),
        )
    )
    assert agree["核对"]["结论"] == "一致"
    assert agree["核对"]["差异"] == 0.0

    differ = json.loads(
        await _saving_calc.saving_calc(
            json.dumps({"结算价": 1000}, ensure_ascii=False),
            rules,
            observed_json=json.dumps({"平台共减": 250.0, "来源": "https://trade.jd.com/x"}, ensure_ascii=False),
        )
    )
    assert differ["核对"]["差异"] == -50.0
    assert "不一致" in differ["核对"]["结论"]
    assert "结算页" in differ["核对"]["结论"], "不一致时要指明以谁为准"

    unread = json.loads(
        await _saving_calc.saving_calc(json.dumps({"结算价": 1000}, ensure_ascii=False), rules, observed_json="{}")
    )
    assert "无法核对" in unread["核对"]["结论"], "读不到就说读不到, 不许拿预测冒充结算事实"
