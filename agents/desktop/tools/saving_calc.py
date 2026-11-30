"""saving_calc: generic offer calculation. One engine; each scenario only supplies rules.

The engine (``_offer_engine``) knows no concrete policy: the national subsidy, local vouchers and platform
coupons are all rules fed into it. This tool is its entry point.

Rule sources, one shape:

- Fixed policy: pass ``card="guobu-2026"``; parameters are read from ``fact-cards/guobu-2026.yaml`` and
  adapted into rules. No rate or cap is duplicated here.
- Fragmented offers (local/platform coupons): after searching, reading pages or screenshots, structure them
  into JSON and pass ``rules_json``. No full library is kept for these.

Both can be given and are merged into the same engine.

Ontology seam: the engine call site knows only an ``engine`` name, currently ``local-rules``. A future
ontology engine can replace it while the input (order + rules) and output (usable / unusable / plans /
basis) keep their shape.

Deliberately not done:

- Whether a coupon can finally be redeemed. The result always carries a basis label saying the checkout
  page decides.
- Guessing the stacking order. See the returned ``假设``; the order is declared, not assumed.
"""

from __future__ import annotations

# ruff: noqa: E402
import json
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import _offer_engine as _engine
from _fact_cards import category_names, load_card, params_of, supported_text
from _guobu_categories import match_category
from subsidy_calc import _ENERGY_LEVEL_1, _norm_energy


def _fail(reason: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "reason": reason}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


async def _rules_from_card(card_name: str, order: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Adapt fact-card policy parameters into engine rules (proportional subsidy + threshold/energy preconditions).

    Parameters are read only from the card, shared with ``subsidy_calc``; no rate or cap literal lives here.
    """
    card = await load_card(card_name)
    kind = match_category(str(order.get("品类") or ""), category_names(card))
    if kind is None:
        want = str(order.get("品类") or "")
        return [], f"资料卡 {card_name} 里没有品类 {want!r}; 卡里支持的是 {supported_text(card)}"

    pol: dict[str, Any] = params_of(card, kind)
    rule: dict[str, Any] = {
        "id": f"{card_name}:{kind}",
        "名称": str(pol.get("display") or kind),
        "类型": "比例补贴",
        "比例": float(pol["rate"]),
        "封顶": float(pol["cap"]),
        # Stage 1: the subsidy base is the settlement price after earlier stages (coupon, membership and
        # store discounts), so coupons deduct first and the subsidy is computed after
        # (SKILL.md constraint 12: the base is post-coupon, and the cap test is post-coupon too).
        # With a single rule the stage-1 base still equals the settlement price.
        "阶段": 1,
        # The card states "settlement price <= 6000 (after discounts)" (guobu-2026.yaml), so the price
        # gate must also apply to the post-coupon price, not the list price.
        "门槛口径": "阶段基数",
        # Deliberately set neither `可` nor `不可`: whether the subsidy stacks with coupons is for the
        # policy and coupon terms to say. Reading unset as False through `bool(None)`
        # would hide the "subsidy + coupon" route and report a best price that is too high.
        # `未知` makes the engine emit both the standalone and stacked routes, the latter marked `未确认`,
        # so the model reports [Cannot Confirm].
        "可叠加性": "未知",
        "来源": str(pol.get("source") or ""),
        "核验于": str(card.get("verified_at") or ""),
    }
    # Per-person quota comes from the card's machine value (`quota_per_category`), not the display text
    # (`quota_label`); otherwise fill suggestions would count an extra subsidy for one more item.
    quota = pol.get("quota_per_category")
    if isinstance(quota, (int, float)) and not isinstance(quota, bool):
        rule["限购"] = {"每人每类件数": float(quota)}
    # Deliberately no `适用品类`: category normalization is input-layer work (match_category above) and the
    # engine only judges. Writing the canonical name (电脑) into the rule would never match the raw wording
    # in the order (笔记本).

    conds: list[dict[str, Any]] = []
    gate = pol.get("price_gate")
    if gate is not None:
        # The card's price_gate is an upper bound (settlement price must not exceed it), opposite to a threshold.
        conds.append(
            {
                "字段": "结算价",
                "不高于": float(gate),
                "说明": str(pol.get("gate_label") or "价格门槛"),
            }
        )
    if pol.get("energy_required"):
        conds.append(
            {
                "字段": "能效等级",
                "在": sorted(_ENERGY_LEVEL_1),
                "说明": str(pol.get("energy_label") or "能效要求"),
            }
        )
    if conds:
        rule["前提"] = conds
    return [rule], ""


def _norm_order(order: dict[str, Any]) -> dict[str, Any]:
    """Input normalization (the engine does none): collapse energy-level wording to the canonical form."""
    norm = dict(order)
    if "能效等级" in norm:
        norm["能效等级"] = _norm_energy(str(norm.get("能效等级") or ""))
    return norm


def _reconcile(observed: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Compare the checkout page's "共减" (total reduction) with this prediction.

    This is not a proof the calculation is right: the checkout page is authoritative and the engine only
    predicts. So the conclusion is "consistent / inconsistent". On a mismatch both numbers and the
    difference are shown. If the page value could not be read, say so; never present the prediction as the
    checkout fact.
    """
    platform = observed.get("平台共减")
    predicted = (payload.get("最优") or {}).get("共减")
    out: dict[str, Any] = {
        "平台共减": platform,
        "本引擎预测": predicted,
        "来源": str(observed.get("来源") or ""),
    }
    numeric = (
        isinstance(platform, (int, float)) and not isinstance(platform, bool) and isinstance(predicted, (int, float))
    )
    if not numeric:
        out["结论"] = "无法核对: 结算页那一行「共减」没读到 —— 直说读不到, 不要拿预测当结算事实"
        return out
    diff = round(float(platform) - float(predicted), 2)  # type: ignore[arg-type]
    out["差异"] = diff
    out["结论"] = "一致" if abs(diff) < 0.01 else "不一致: 以结算页为准, 把差额如实告诉用户, 不要硬撑预测值"
    return out


async def saving_calc(
    order_json: str,
    rules_json: str = "",
    card: str = "",
    fill_candidates_json: str = "",
    observed_json: str = "",
    return_json: bool = True,
) -> str:
    """Compute reduction, final price and best plan under the given rules, plus the gap to a threshold.

    Deterministic; do not compute by hand.

    order_json: Order as a JSON object string. ``结算价`` is required; optional ``品类`` / ``城市`` / ``平台`` /
                ``店铺`` / ``件数`` (default 1) / ``日期`` (YYYY-MM-DD, default today), plus fields named in
                rule ``前提`` (e.g. ``能效等级``).
                ``结算价`` is the starting price of this calculation: offers passed as ``rules`` are not
                included in it. With only ``card`` it is the price after platform coupons, membership and
                store discounts; with coupon rules as well it is the price before those coupons.
    rules_json: JSON array of rules. For fragmented offers (local/platform coupons), structure what you read
                or searched on the spot; no full library is kept.
    card:       Fact card name (``<agent>/fact-cards/<name>.yaml``), e.g. ``guobu-2026``. Its policy
                parameters are adapted into rules and merged with ``rules_json``.
    fill_candidates_json: Candidates for filling up to a threshold, JSON array ``[{id, 名称, 单价, 品类?}]``.
                Adds ``凑单`` to the result. Candidates come from the user or the page.
    observed_json: Facts read from the checkout page, JSON object with at least ``平台共减`` and ``来源``.
                Adds ``核对``, comparing the platform's stacked result with this prediction.
    return_json: Return JSON text (default).

    Rule shape (``id`` and ``类型`` required):
    - ``满减``: ``门槛`` + ``面额``; ``立减``: ``面额`` (+ optional ``门槛``)
    - ``折扣``: ``折扣`` (amount paid, 0.95 = 5% off) [+ ``封顶``]; ``比例补贴``: ``比例`` [+ ``封顶``]
    - ``阶梯``: ``档位`` = ``[{满, 减}, ...]``, the highest satisfied tier applies
    Common optional: ``名称`` ``适用品类`` ``适用城市`` ``适用平台`` ``适用店铺`` ``有效期`` ({起, 止})
    ``前提`` ([{字段, 在/不高于/不低于, 说明}]) ``来源`` ``核验于``.

    Stacking fields. Order, exclusion and stackability are declared data; do not assume them:
    - ``阶段`` (int, default 0): rules in a stage run in parallel on the same base, stages run in series
      (the next stage's base is the price after the previous one). Only ``折扣`` and ``比例补贴`` depend on
      the base; ``满减`` / ``立减`` / ``阶梯`` do not, so coupon-only cases are the same without stages.
    - ``门槛口径`` (``阶段基数`` default / ``原价``): which price thresholds and price ``前提`` are judged on.
    - ``互斥组`` (string array): at most one rule per group.
    - ``可叠加性`` (``可`` / ``不可`` / ``未知``): ``可`` joins the combination pool; ``不可`` is standalone only;
      ``未知`` yields both a standalone and a stacked route, the latter with ``未确认``. Mark it
      [Cannot Confirm] to the user and report both amounts. When absent, the legacy boolean ``可叠加``
      applies (absent = not stackable).
    - ``可叠加依据`` (``{来源, 核验于, 原文}``): required when writing ``可`` / ``不可``. If the page does not
      say, write ``未知``; never use a default as a conclusion.
    - ``限购`` (``{每人每类件数: N}``): compared with the order's ``件数``; exceeding it makes the rule unusable.
    - ``适用平台`` / ``适用店铺``: compared literally with the order's ``平台`` / ``店铺``; no synonym
      normalization.

    Returns ``可用`` / ``不可用`` (with reasons) / ``方案`` (sorted by 共减) / ``最优`` / ``枚举`` /
    ``口径标签`` / ``假设`` / ``警示``.
    - Every ``不可用`` entry states why; use it to explain to the user.
    - Each plan has ``阶段明细`` (``基数`` / ``用`` / ``减`` / ``阶段后价`` / ``算式``). Show it to the user:
      stacking errors live in the base.
    - Plans with ``可叠加性=未知`` carry ``未确认``; mark them [Cannot Confirm].
    - When ``枚举.是否截断`` is true, ``最优`` may not be the global optimum; say so.
    - ``警示`` lists unused field names and the like. Check them; usually a field name is misspelled.

    With ``fill_candidates_json``, also returns ``凑单``: ``基线`` / ``差额`` (gap to the nearest threshold) /
    ``建议`` (includes options with positive net change, which are not worth it; report them too) / ``结论``.
    With ``observed_json``, also returns ``核对``: ``平台共减`` / ``本引擎预测`` / ``差异`` / ``结论``.

    Limits: this computes what the rules say should be reduced. Whether a coupon can really be redeemed is
    decided by the checkout page; pass its ``共减`` in ``observed_json`` and report any mismatch. Order is
    declared, not a platform fact. A "not worth it" fill result is part of the answer.

    中文关键词: 省钱, 能省多少, 到手价, 凑单, 优惠券, 补贴
    """
    try:
        order_raw = json.loads(order_json) if order_json.strip() else {}
    except ValueError as exc:
        return _fail("order_json 不是合法 JSON", detail=str(exc))
    if not isinstance(order_raw, dict):
        return _fail("order_json 必须是 JSON 对象")

    fill_candidates: Any = None
    if fill_candidates_json.strip():
        try:
            fill_candidates = json.loads(fill_candidates_json)
        except ValueError as exc:
            return _fail("fill_candidates_json 不是合法 JSON", detail=str(exc))
        if not isinstance(fill_candidates, list):
            return _fail("fill_candidates_json 必须是 JSON 数组")

    observed: dict[str, Any] | None = None
    if observed_json.strip():
        try:
            parsed = json.loads(observed_json)
        except ValueError as exc:
            return _fail("observed_json 不是合法 JSON", detail=str(exc))
        if not isinstance(parsed, dict):
            return _fail("observed_json 必须是 JSON 对象")
        observed = parsed

    rules: list[dict[str, Any]] = []
    notes: list[str] = []

    if card.strip():
        try:
            card_rules, why = await _rules_from_card(card.strip(), order_raw)
        except (OSError, ValueError, KeyError) as exc:
            return _fail(f"资料卡 {card!r} 读不出来", detail=str(exc))
        if why:
            return _fail(why, card=card.strip())
        rules.extend(card_rules)

    if rules_json.strip():
        try:
            extra = json.loads(rules_json)
        except ValueError as exc:
            return _fail("rules_json 不是合法 JSON", detail=str(exc))
        if not isinstance(extra, list):
            return _fail("rules_json 必须是 JSON 数组")
        rules.extend(extra)

    if not rules:
        return _fail("没有规则可算: 给 card, 或把读到的券整理成 rules_json 传进来")

    norm_order = _norm_order(order_raw)
    payload = _engine.compute(norm_order, rules)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    payload["规则来源"] = {"card": card.strip() or None, "条数": len(rules)}

    # Starting-price basis: only ambiguous when card rules and coupon rules are both present (a card alone
    # means the post-coupon price by contract). This makes "a wrong base raises no error and silently
    # miscomputes" (see saving_facts.py) visible in the result.
    staged = [r for r in rules if isinstance(r, dict) and int(r.get("阶段") or 0) == 0]
    if card.strip() and staged and len(rules) > len(staged):
        payload["起点价口径"] = (
            f"结算价按『未扣除本次传入的 {len(staged)} 条阶段 0 规则』理解; "
            f"卡规则({card.strip()})在阶段 1, 基数是这些券扣完之后的价"
        )

    if observed is not None:
        payload["核对"] = _reconcile(observed, payload)
    if fill_candidates is not None:
        payload["凑单"] = _engine.suggest_fill(norm_order, rules, fill_candidates)

    if notes:
        payload["假设"] = [*payload.get("假设", []), *notes]
    return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)
