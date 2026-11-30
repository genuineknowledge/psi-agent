"""subsidy_calc: deterministic subsidy calculation (exact arithmetic; the model does not compute by hand).

Input: price and price basis / category / energy level (required for appliances) / region (optional) /
quantity / quota already used this year (optional).
Output: status (eligible / ineligible / unknown) / subsidy / final price / formula / basis labels / quota note.

All parameters come from the fact card ``fact-cards/guobu-2026.yaml`` (the same card as ``policy_query``);
this file holds no rate, cap, threshold or quantity literal. Tier fields on the card:

- ``rate`` / ``cap``: rate and per-item cap;
- ``price_gate``: settlement-price threshold, ``null`` for none;
- ``energy_required``: whether level-1 energy/water efficiency is required;
- ``quota_per_category``: items allowed per person per category.

Say "cannot tell" when it cannot be told. ``unknown`` and ``ineligible`` are different answers: an
unrecognized energy wording or category, only a list price given, or a price above the national threshold
with local rules not covered are all ``unknown``. Only definite negative facts (level-2 energy, quota used
up) are ``ineligible``.
"""

# RUF001: the full-width brackets, colon and semicolons below are user input to strip and Chinese output text.
# ruff: noqa: RUF001

import json
import re
from typing import Any, Literal

import _offer_engine
from _fact_cards import category_names, load_card, params_of, supported_text
from _guobu_categories import match_category

# Fact card name (``<agent>/fact-cards/<name>.yaml``). Change policy on the card, not in this file.
_CARD = "guobu-2026"

# Filler words in energy wording; after stripping them only a grade digit should remain, else it is unrecognized.
_ENERGY_FILLER = re.compile(r"国家|国标|中国|新|能效|水效|能耗|等级|标准|标识|级|或|和|[\s/、()（）:：=]")
_GRADES = {"1": 1, "一": 1, "2": 2, "二": 2, "3": 3, "三": 3, "4": 4, "四": 4, "5": 5, "五": 5}

# saving_calc compares energy preconditions against this form; _norm_energy normalizes, the engine matches literally.
_ENERGY_LEVEL_1 = {"1级"}


def _energy_grade(energy_level: str) -> int | None:
    return _GRADES.get(_ENERGY_FILLER.sub("", (energy_level or "").casefold()))


def _norm_energy(energy_level: str) -> str:
    grade = _energy_grade(energy_level)
    return f"{grade}级" if grade else (energy_level or "").strip()


def _answer(status: str, reason: str, price: float, labels: dict[str, Any], **extra: Any) -> str:
    payload: dict[str, Any] = {
        "ok": False,
        "status": status,
        "reason": reason,
        **extra,
        "subsidy": 0,
        "final_price": round(price, 2),
        "quota_label": labels["current"],
    }
    return json.dumps(payload, ensure_ascii=False)


def _local_policy(notes: dict[str, Any], region: str) -> str:
    return str(notes["local_policy_tpl"]).format(region=region) if region else str(notes["local_policy_none"])


async def subsidy_calc(
    price: float,
    price_basis: Literal["结算价", "标价"],
    category: str = "手机",
    energy_level: str = "",
    region: str = "",
    quantity: int = 1,
    quota_used: int | None = None,
    return_json: bool = True,
) -> str:
    """Deterministically compute the national subsidy and final price.

    status is eligible / ineligible / unknown; unknown means the tool cannot tell, not "ineligible".

    Args:
        price: Price per item.
        price_basis: Whether price is the settlement price (after platform coupons, membership and store
            discounts) or the list price. With only a list price nothing is computed.
        category: Category, e.g. 冰箱 / 笔记本 / iPad.
        energy_level: Energy level, required for appliances, e.g. 一级 / 1级能效 / 一级能效/水效.
        region: Province (optional). Only the national scheme is computed; local rules are not included.
        quantity: Number of items in this purchase, default 1.
        quota_used: Items of this category already subsidized this year; omit if unknown.

    中文关键词: 国补, 补贴, 到手价, 能效, 以旧换新
    """
    card = await load_card(_CARD)
    notes = card["notes"]
    labels = card["labels"]
    cat = (category or "").strip()
    price = float(price)

    if price_basis != "结算价":
        return _answer("unknown", notes["list_price_reason"], price, labels, need_settlement_price=True)
    if quantity < 1 or (quota_used is not None and quota_used < 0):
        return _answer("unknown", notes["bad_quantity_reason"], price, labels)

    kind = match_category(cat, category_names(card))
    if kind is None:
        reason = str(notes["unknown_category_tpl"]).format(category=cat, supported=supported_text(card))
        return _answer("unknown", reason, price, labels, suggest_search=True)

    # Category is registered, so params_of returns all parameters; a bad tier on the card raises (config error).
    pol: dict[str, Any] = params_of(card, kind)
    pct = float(pol["rate"])
    cap = float(pol["cap"])
    gate = pol["price_gate"]
    quota = int(pol["quota_per_category"])

    if pol["energy_required"]:
        grade = _energy_grade(energy_level)
        if not energy_level:
            return _answer("unknown", notes["need_energy_reason"], price, labels, need_energy_level=True)
        if grade is None:
            reason = str(notes["unknown_energy_tpl"]).format(energy_level=energy_level)
            return _answer("unknown", reason, price, labels, need_energy_level=True)
        if grade != 1:
            return _answer("ineligible", str(notes["bad_energy_tpl"]).format(energy_level=energy_level), price, labels)
    if gate is not None and price > float(gate):
        reason = str(notes["over_gate_tpl"]).format(price=round(price, 2), hint=notes["over_gate_hint"])
        return _answer("unknown", reason, price, labels, local_policy=_local_policy(notes, region))

    covered = max(0, min(quantity, quota - (quota_used or 0)))
    if covered == 0:
        return _answer("ineligible", str(notes["quota_used_tpl"]).format(quota=quota, used=quota_used), price, labels)

    # Arithmetic goes through the generic engine: compute per item, then multiply by the subsidized count.
    engine_result = _offer_engine.compute(
        {"结算价": price},
        [{"id": f"{_CARD}:{kind}", "类型": "比例补贴", "比例": pct, "封顶": cap}],
    )
    if not engine_result.get("ok") or not engine_result.get("可用"):
        return json.dumps(
            {"ok": False, "status": "unknown", "reason": "通用引擎没能给出结果", "detail": engine_result},
            ensure_ascii=False,
        )
    unit_subsidy = engine_result["最优"]["共减"]
    subsidy = round(unit_subsidy * covered, 2)
    # Anchor on the engine's own final price so one unit rounds exactly as before.
    final_price = round(engine_result["最优"]["到手价"] + price * (quantity - 1) - unit_subsidy * (covered - 1), 2)
    rate_label = pol["rate_label"]
    formula = (
        f"补贴 = min(结算价 × {rate_label}, 上限 {cap}) = "
        f"min({round(price, 2)} × {pct}, {cap}) = {round(unit_subsidy, 2)}"
    )
    if quantity > 1:
        formula += (
            f"；{quantity} 件里 {covered} 件有补贴，合计补贴 {subsidy}，"
            f"到手价 = {round(price, 2)} × {quantity} - {subsidy}"
        )
    if quota_used is None:
        assumption = notes["quota_assumption"]
    else:
        assumption = str(notes["quota_declared_tpl"]).format(used=quota_used, quota=quota)
    if covered < quantity:
        assumption += "；" + str(notes["quota_partial_tpl"]).format(quota=quota, quantity=quantity, covered=covered)
    result = {
        "ok": True,
        "status": "eligible",
        "category": pol["tier_label"],
        "kind": kind,
        "结算价": round(price, 2),
        "件数": quantity,
        "补贴件数": covered,
        "补贴比例": rate_label,
        "单件上限": cap,
        "补贴": subsidy,
        "到手价": final_price,
        "公式": formula,
        "region": region or notes["region_none"],
        "region_basis": str(notes["region_basis_tpl"]).format(region=region) if region else notes["region_basis_none"],
        "assumption": assumption,
        "口径标签": labels["quota"],
        "note": notes["eligibility_note"],
    }
    return json.dumps(result, ensure_ascii=False) if return_json else str(result)
