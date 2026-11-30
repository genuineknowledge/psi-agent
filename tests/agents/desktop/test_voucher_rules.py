# ruff: noqa: RUF001, RUF002  # The strings below are verbatim page text; full-width punctuation is data.
"""Regression criteria for `voucher_rules`, the guardrail from page text to engine rules.

In order of importance:

1. Validity is a hard gate. In the engine a rule without validity means no window, i.e. always valid, so an
   unread validity must never flow through as "always valid". Without a readable validity no rule is emitted.
2. No provenance, no entry: source and verification date are both required.
3. Numbers are extracted from the source text, never converted by the model: `满100减18.8`, `打9.5折`,
   `最多减￥100`. If extraction fails the field goes to `missing`; never guess.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from agents.desktop.tools import voucher_rules as _voucher_rules
else:
    import voucher_rules as _voucher_rules

_URL = "http://m.hf.bendibao.com/live/104831.shtm"


def _draft(**over: Any) -> dict[str, Any]:
    base = {
        "id": "hf-feixi-30",
        "原文": "满30减7.8元",
        "来源": _URL,
        "核验于": "2026-09-18",
        "有效期": {"起": "2026-04-24", "止": "2026-05-05"},
    }
    base.update(over)
    return base


async def _call(*drafts: dict[str, Any]) -> dict[str, Any]:
    return json.loads(await _voucher_rules.voucher_rules(drafts_json=json.dumps(list(drafts), ensure_ascii=False)))


# --------------------------------------------------------------------------- #
# 1. Validity is a hard gate
# --------------------------------------------------------------------------- #


async def test_a_rule_without_a_validity_window_is_not_emitted() -> None:
    """Most important: no validity means no rule, since the engine reads it as "always valid"."""
    draft = _draft()
    draft.pop("有效期")

    out = await _call(draft)
    assert out["ok"] is True
    assert out["rules"] == [], "没有有效期的券不许进 rules"
    assert out["missing"][0]["id"] == "hf-feixi-30"
    assert "不能当作一直有效" in out["missing"][0]["why"]


@pytest.mark.parametrize("window", [None, {}, {"起": "2026-04-24"}, {"止": "2026-05-05"}, {"起": "x", "止": "y"}])
async def test_a_partial_or_malformed_window_is_also_refused(window: Any) -> None:
    out = await _call(_draft(有效期=window))
    assert out["rules"] == []
    assert out["missing"]


async def test_a_missing_window_does_not_take_the_other_rules_down_with_it() -> None:
    """One coupon with unreadable validity must not affect other coupons in the same batch."""
    bad = _draft(id="bad")
    bad.pop("有效期")
    out = await _call(bad, _draft(id="good"))
    assert [r["id"] for r in out["rules"]] == ["good"]
    assert [m["id"] for m in out["missing"]] == ["bad"]


# --------------------------------------------------------------------------- #
# 2. No provenance, no entry into the chain
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("field", "code"),
    [("来源", "E_SOURCE_MISSING"), ("核验于", "E_VERIFIED_MISSING")],
)
async def test_provenance_is_mandatory(field: str, code: str) -> None:
    draft = _draft()
    draft.pop(field)
    out = await _call(draft)
    assert out["ok"] is False
    assert code in [e["code"] for e in out["errors"]]


async def test_an_id_is_mandatory() -> None:
    draft = _draft()
    draft.pop("id")
    out = await _call(draft)
    assert "E_RULE_ID_MISSING" in [e["code"] for e in out["errors"]]


async def test_duplicate_ids_are_refused() -> None:
    out = await _call(_draft(), _draft())
    assert "E_RULE_ID_DUPLICATE" in [e["code"] for e in out["errors"]]


# --------------------------------------------------------------------------- #
# 3. Numbers come from the source text
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("满30减7.8元", {"类型": "满减", "门槛": 30.0, "面额": 7.8}),
        ("满100减18.8元", {"类型": "满减", "门槛": 100.0, "面额": 18.8}),
        ("立减20", {"类型": "立减", "面额": 20.0}),
    ],
)
async def test_amounts_are_parsed_from_the_page_text(original: str, expected: dict[str, Any]) -> None:
    out = await _call(_draft(原文=original))
    rule = out["rules"][0]
    for key, value in expected.items():
        assert rule[key] == value, (original, key, rule)


async def test_a_discount_is_converted_to_what_you_pay() -> None:
    """`打9.5折` means paying 95%; the engine's `折扣` also means the paid fraction, so both must agree."""
    out = await _call(_draft(原文="打9.5折"))
    assert out["rules"][0]["类型"] == "折扣"
    assert out["rules"][0]["折扣"] == 0.95


async def test_a_cap_inside_the_threshold_text_is_lifted_out() -> None:
    """A discount coupon's cap is mixed into the threshold text (e.g. `满1可用，最多减￥100`) and must be split out."""
    out = await _call(_draft(原文="打6折，满180可用，最多减￥400"))
    rule = out["rules"][0]
    assert rule["折扣"] == 0.6
    assert rule["封顶"] == 400.0


async def test_explicit_values_win_over_the_parsed_ones() -> None:
    out = await _call(_draft(原文="满30减7.8元", 门槛=50, 面额=10))
    assert out["rules"][0]["门槛"] == 50
    assert out["rules"][0]["面额"] == 10


async def test_an_unrecognisable_amount_goes_to_missing_rather_than_being_guessed() -> None:
    out = await _call(_draft(原文="具体以页面为准"))
    assert out["rules"] == []
    assert "类型" in out["missing"][0]["why"]


# --------------------------------------------------------------------------- #
# 4. Shape and seams
# --------------------------------------------------------------------------- #


async def test_engine_fields_are_carried_through() -> None:
    out = await _call(_draft(适用品类=["餐饮"], 适用城市=["合肥"], 可叠加=False, 领取渠道="中国银行APP"))
    rule = out["rules"][0]
    assert rule["适用品类"] == ["餐饮"]
    assert rule["适用城市"] == ["合肥"]
    assert rule["可叠加"] is False
    assert rule["领取渠道"] == "中国银行APP"
    assert rule["来源"] == _URL
    assert rule["核验于"] == "2026-09-18"


async def test_bad_json_is_rejected_before_anything_else() -> None:
    assert (json.loads(await _voucher_rules.voucher_rules(drafts_json="{not json")))["ok"] is False
    assert (json.loads(await _voucher_rules.voucher_rules(drafts_json='{"a": 1}')))["ok"] is False


async def test_the_note_warns_against_filling_defaults() -> None:
    out = await _call(_draft(原文="具体以页面为准"))
    assert "不要替它填默认值" in out["note"]
