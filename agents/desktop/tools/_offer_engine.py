"""General offer engine: threshold discount / fixed discount / percentage discount / cap / threshold / tiers /
proportional subsidy / stacking / fill-up suggestions.

One generic engine; scenarios only supply rules. It knows no specific policy: the national subsidy, local
vouchers and platform coupons are all rule data fed in.

## Where rules come from

- Stable ones go into ``fact-cards/`` (the subsidy parameters are there; callers adapt them into rules).
- Fragmented ones (local or platform vouchers) are looked up online, read from a page or a user screenshot,
  and turned into the same rule shape on the spot. No full library is built for them.

## Rule shape

Required ``id`` (unique) and ``类型``; the rest depends on the type:

| 类型 | Required | Deduction |
|---|---|---|
| ``满减`` | ``门槛`` ``面额`` | settlement price >= ``门槛`` deducts ``面额`` |
| ``立减`` | ``面额`` | deducts ``面额`` directly (optional ``门槛``) |
| ``折扣`` | ``折扣`` (share paid, 0.95 = 5% off) | price x (1 - ``折扣``), limited by ``封顶`` |
| ``比例补贴`` | ``比例`` | price x ``比例``, limited by ``封顶`` |
| ``阶梯`` | ``档位`` | highest satisfied tier of ``[{满, 减}, ...]`` |

Common optional keys: ``名称`` ``适用品类`` ``适用城市`` ``有效期`` (``起``/``止``) ``可叠加`` ``前提`` ``来源``
``核验于``.

## Combining (stacking)

Which rules stack, which exclude each other, and in what order are all declared rule data, not engine
assumptions:

| Field | Default | Meaning |
|---|---|---|
| ``阶段`` | ``0`` | Evaluation round. The base of stage k is the price after all deductions of stages < k |
| ``门槛口径`` | ``阶段基数`` | Which price thresholds and price conditions in ``前提`` use; optionally ``原价`` |
| ``互斥组`` | none | At most one rule per group (string[]) |
| ``可叠加性`` | falls back to the ``可叠加`` boolean | Tri-state ``可`` / ``不可`` / ``未知`` |
| ``可叠加依据`` | none | Source of ``可``/``不可``: ``{来源, 核验于, 原文}`` |
| ``限购`` | none | ``{每人每类件数: N}``, compared with the order's ``件数`` |
| ``适用平台`` ``适用店铺`` | none | Literal comparison with the order's ``平台`` / ``店铺`` |

Rules in one stage run in parallel on the same base (their deductions do not affect each other, so picking
one of an exclusive group can only save more; hence no "at most k per group"). Later stages use the price
left by earlier ones. Only proportional rules (``折扣`` / ``比例补贴``) depend on the stage; fixed-amount rules
do not, so for pure vouchers parallel and serial are equivalent.

The engine evaluates what is declared and marks anything undeclared as ``未确认`` with a ``警示`` instead of
deciding for the caller: only the checkout page shows whether the platform deducts vouchers or subsidy first.

## Fill-up (``suggest_fill``)

``suggest_fill`` reruns ``compute()`` on the order with added items and reports the net change. Combinations
with a positive net change (costlier after buying) must appear, marked as not worthwhile; reporting only the
savings would suggest that adding items always pays off.

## Deliberately not done

- No category enum: ``适用品类`` / ``适用城市`` / ``适用平台`` / ``适用店铺`` are free text that either matches or
  excludes the rule. Normalization belongs to the input layer (see ``_guobu_categories``).
- No verdict on final redemption: the engine computes the deduction the declared rule implies. Only the
  checkout page decides, so results carry a fixed caveat label; callers may pass back the ``共减`` read from
  the checkout page for comparison.
- No default for stackability: when ``可叠加性`` is absent the legacy ``可叠加`` boolean applies as before. A
  conclusion such as "the national subsidy does not stack" must come from the page or a rule.
"""

from __future__ import annotations

# `×` in formulas is user-facing formula text, not prose; same handling as subsidy_calc.py.
# ruff: noqa: RUF001, RUF002, RUF003
import json
from datetime import date
from typing import Any

_RULE_TYPES = ("满减", "立减", "折扣", "比例补贴", "阶梯")

# Rule types that depend on the base; only they make `阶段` matter.
# See `test_order_matters_only_for_proportional_rules`.
_BASE_DEPENDENT_TYPES = ("折扣", "比例补贴")

# All rule keys the engine knows. Keys not listed here go into `警示` instead of being ignored silently.
_KNOWN_RULE_KEYS = frozenset(
    {
        "id",
        "名称",
        "类型",
        "门槛",
        "面额",
        "折扣",
        "比例",
        "封顶",
        "档位",
        "有效期",
        "前提",
        "适用品类",
        "适用城市",
        "适用平台",
        "适用店铺",
        "可叠加",
        "可叠加性",
        "可叠加依据",
        "阶段",
        "门槛口径",
        "互斥组",
        "限购",
        "来源",
        "核验于",
        "领取渠道",
    }
)

_STACKABILITY = ("可", "不可", "未知")
_BASE_SCOPES = ("阶段基数", "原价")

# Stacking caveat. Must be shown with the result (returned as `假设`) and its first sentence must mention `顺序`;
# pinned by `test_every_success_payload_carries_the_quota_label_and_the_ordering_caveat`.
_COMBINE_ASSUMPTION = (
    "叠加按 `阶段` 求值: 阶段内各条共用同一个基数(并行), 阶段间串行(后一阶段的基数是前一阶段扣完之后的价); "
    "未声明 `阶段` 的规则一律按 0 处理, 门槛默认按所在阶段的基数判定(可用 `门槛口径` 改成原价)。"
    "**顺序由谁定**本是个开放问题 —— 本引擎不擅自定死, "
    "顺序是**声明出来的数据**; 没声明时各条在同阶段并行相加。"
)

_QUOTA_LABEL = "按规则声明逐条计算; 券能否真正核销以下单结算页为准。"

# Cap on enumerated combinations. Beyond it the best N prefixes by current price are kept and `是否截断` is set.
_MAX_PLANS = 200

# Decision backend name: the local rule engine today; the ontology can replace it behind the same entry point.
LOCAL_ENGINE = "local-rules"


def _err(code: str, path: str, message: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message}


def _money(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 2)


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [str(v).strip() for v in value if str(v).strip()]


# --------------------------------------------------------------------------- #
# Rule validation
# --------------------------------------------------------------------------- #


def _check_rule(
    rule: Any,
    index: int,
    seen: set[str],
    errors: list[dict[str, str]],
    warnings: list[str],
) -> None:
    path = f"rules[{index}]"
    if not isinstance(rule, dict):
        errors.append(_err("E_RULE_NOT_OBJECT", path, "每条规则必须是 object"))
        return

    rid = rule.get("id")
    if not isinstance(rid, str) or not rid.strip():
        errors.append(_err("E_RULE_ID_MISSING", path, "规则必须有非空 id"))
    elif rid in seen:
        errors.append(_err("E_RULE_ID_DUPLICATE", path, f"规则 id 重复: {rid!r}"))
    else:
        seen.add(rid)

    # Unknown keys warn but do not error: an error would fail the whole calculation over a typo, while silence
    # would let the caller assume the key took effect.
    for key in rule:
        if key not in _KNOWN_RULE_KEYS:
            warnings.append(f"规则 {rid or path!r} 里的字段 {key!r} 未被引擎使用, 请核对是否写错了字段名")

    kind = rule.get("类型")
    if kind not in _RULE_TYPES:
        errors.append(_err("E_RULE_TYPE", f"{path}.类型", f"类型必须是 {' / '.join(_RULE_TYPES)} 之一, 实际 {kind!r}"))
        return

    if kind == "满减" and _money(rule.get("门槛")) is None:
        errors.append(_err("E_RULE_THRESHOLD", f"{path}.门槛", "满减必须给数值门槛"))
    if kind in ("满减", "立减") and _money(rule.get("面额")) is None:
        errors.append(_err("E_RULE_FACE", f"{path}.面额", f"{kind} 必须给数值面额"))
    if kind == "折扣":
        rate = _money(rule.get("折扣"))
        if rate is None or not 0 < rate <= 1:
            errors.append(_err("E_RULE_RATE", f"{path}.折扣", "折扣是「付多少」, 需 0 < 折扣 <= 1(0.95 = 95 折)"))
    if kind == "比例补贴":
        rate = _money(rule.get("比例"))
        if rate is None or not 0 < rate < 1:
            errors.append(_err("E_RULE_RATE", f"{path}.比例", "比例需 0 < 比例 < 1"))
    if kind == "阶梯":
        tiers = rule.get("档位")
        if not isinstance(tiers, list) or not tiers:
            errors.append(_err("E_RULE_TIERS", f"{path}.档位", "阶梯必须给非空档位列表"))
        else:
            for t_index, tier in enumerate(tiers):
                if not isinstance(tier, dict) or _money(tier.get("满")) is None or _money(tier.get("减")) is None:
                    errors.append(_err("E_RULE_TIER_ITEM", f"{path}.档位[{t_index}]", "每档需要数值 满 / 减"))

    window = rule.get("有效期")
    if window is not None:
        if not isinstance(window, dict):
            errors.append(_err("E_RULE_WINDOW", f"{path}.有效期", "有效期需要 {起: YYYY-MM-DD, 止: YYYY-MM-DD}"))
        else:
            for key in ("起", "止"):
                value = window.get(key)
                if value is None:
                    continue
                try:
                    date.fromisoformat(str(value))
                except ValueError:
                    errors.append(_err("E_RULE_DATE", f"{path}.有效期.{key}", f"日期需 YYYY-MM-DD, 实际 {value!r}"))

    for c_index, cond in enumerate(rule.get("前提") or []):
        cond_path = f"{path}.前提[{c_index}]"
        if not isinstance(cond, dict) or not str(cond.get("字段") or "").strip():
            errors.append(_err("E_RULE_COND", cond_path, "前提需要 {字段, 在/不高于/不低于, 说明}"))
            continue
        # A condition is either set membership (``在``) or a numeric bound (``不高于`` / ``不低于``). Do not require
        # `在`: the subsidy's digital price gate only has an upper bound (settlement price <= 6000).
        has_membership = isinstance(cond.get("在"), list) and bool(cond["在"])
        has_bound = _money(cond.get("不高于")) is not None or _money(cond.get("不低于")) is not None
        if not has_membership and not has_bound:
            errors.append(_err("E_RULE_COND", cond_path, "前提至少要有一条判据: 「在」非空数组, 或 不高于 / 不低于"))

    # Combination fields. All optional; only malformed values error.
    stage = rule.get("阶段")
    if stage is not None and (_int(stage) is None or int(stage) < 0):
        errors.append(_err("E_RULE_STAGE", f"{path}.阶段", f"阶段需 >= 0 的整数, 实际 {stage!r}"))

    scope = rule.get("门槛口径")
    if scope is not None and scope not in _BASE_SCOPES:
        errors.append(
            _err(
                "E_RULE_BASE_SCOPE",
                f"{path}.门槛口径",
                f"门槛口径必须是 {' / '.join(_BASE_SCOPES)} 之一, 实际 {scope!r}",
            )
        )

    stack = rule.get("可叠加性")
    if stack is not None and stack not in _STACKABILITY:
        errors.append(
            _err(
                "E_RULE_STACKABILITY",
                f"{path}.可叠加性",
                f"可叠加性必须是 {' / '.join(_STACKABILITY)} 之一, 实际 {stack!r}",
            )
        )

    if rule.get("互斥组") is not None and _str_list(rule.get("互斥组")) is None:
        errors.append(_err("E_RULE_EXCLUSIVE", f"{path}.互斥组", "互斥组需要字符串数组"))

    for key in ("适用平台", "适用店铺"):
        if rule.get(key) is not None and _str_list(rule.get(key)) is None:
            errors.append(_err("E_RULE_SCOPE", f"{path}.{key}", f"{key} 需要字符串数组"))

    quota = rule.get("限购")
    if quota is not None and (not isinstance(quota, dict) or _money(quota.get("每人每类件数")) is None):
        errors.append(_err("E_RULE_QUOTA", f"{path}.限购", "限购需要 {每人每类件数: 数值}"))


def _validate(rules: Any) -> tuple[list[dict[str, str]], list[str]]:
    errors: list[dict[str, str]] = []
    warnings: list[str] = []
    if not isinstance(rules, list):
        return [_err("E_RULES_NOT_LIST", "rules", "rules 必须是数组")], []
    seen: set[str] = set()
    for index, rule in enumerate(rules):
        _check_rule(rule, index, seen, errors, warnings)
    return errors, warnings


# --------------------------------------------------------------------------- #
# Eligibility and calculation
# --------------------------------------------------------------------------- #


def _norm_order(order: Any) -> dict[str, Any]:
    """Normalize the order. Extra fields pass through unchanged because ``前提`` reads order fields by name."""
    src = dict(order) if isinstance(order, dict) else {}
    as_of = src.get("日期")
    if not isinstance(as_of, str) or not as_of.strip():
        as_of = date.today().isoformat()
    norm: dict[str, Any] = {k: v for k, v in src.items() if isinstance(v, (str, int, float, bool))}
    count = _money(src.get("件数"))
    norm.update(
        {
            "结算价": _money(src.get("结算价")),
            "品类": str(src.get("品类") or "").strip(),
            "城市": str(src.get("城市") or "").strip(),
            "平台": str(src.get("平台") or "").strip(),
            "店铺": str(src.get("店铺") or "").strip(),
            "件数": count if count is not None else 1.0,
            "日期": as_of,
        }
    )
    return norm


def _judging_base(rule: dict[str, Any], order: dict[str, Any], base: float) -> float:
    """Price used for thresholds and price conditions: the order's starting price for ``原价``, else the stage base."""
    if str(rule.get("门槛口径") or "阶段基数") == "原价":
        start = order.get("结算价")
        return float(start) if isinstance(start, (int, float)) and not isinstance(start, bool) else base
    return base


def _eligibility(rule: dict[str, Any], order: dict[str, Any], base: float) -> str:
    """Return the reason a rule is unusable, or an empty string if usable. Judges only what the rule declares."""
    window = rule.get("有效期")
    if isinstance(window, dict):
        today = str(order["日期"])[:10]
        start, end = window.get("起"), window.get("止")
        if isinstance(end, str) and today > end[:10]:
            return f"已过期(止 {end[:10]})"
        if isinstance(start, str) and today < start[:10]:
            return f"尚未开始(起 {start[:10]})"

    categories = rule.get("适用品类")
    if isinstance(categories, list) and categories:
        want = order["品类"]
        if not want:
            return "规则限定了适用品类, 但订单没给品类"
        if not any(str(c).strip() and str(c).strip() in want for c in categories):
            return f"不适用品类 {want!r}(限 {' / '.join(str(c) for c in categories)})"

    cities = rule.get("适用城市")
    if isinstance(cities, list) and cities:
        want = order["城市"]
        if not want:
            return "规则限定了适用城市, 但订单没给城市"
        if not any(str(c).strip() and str(c).strip() in want for c in cities):
            return f"不适用城市 {want!r}(限 {' / '.join(str(c) for c in cities)})"

    # 适用平台 / 适用店铺: literal match like category and city. The data comes from the voucher page's
    # `restrictions` (see platforms/jd.yaml); normalization stays in the input layer.
    for key, label in (("适用平台", "平台"), ("适用店铺", "店铺")):
        values = rule.get(key)
        if isinstance(values, list) and values:
            want = order[label]
            if not want:
                return f"规则限定了适用{label}, 但订单没给{label}"
            if not any(str(v).strip() and str(v).strip() in want for v in values):
                return f"不适用{label} {want!r}(限 {' / '.join(str(v) for v in values)})"

    # 限购: quantity limits such as the subsidy's one item per person per category. Only checked when the rule
    # declares `限购`.
    quota = rule.get("限购")
    if isinstance(quota, dict):
        limit = _money(quota.get("每人每类件数"))
        count = order.get("件数")
        have = float(count) if isinstance(count, (int, float)) and not isinstance(count, bool) else 1.0
        if limit is not None and have > limit:
            return f"超出限购(每人每类 {limit:g} 件, 本单 {have:g} 件)"

    price = order["结算价"]
    if price is None:
        return "订单没给结算价"
    judged = _judging_base(rule, order, base)
    threshold = _money(rule.get("门槛"))
    if threshold is not None and judged < threshold:
        return f"未达门槛(需满 {threshold}, 当前 {round(judged, 2)})"

    for cond in rule.get("前提") or []:
        if not isinstance(cond, dict):
            continue
        field = str(cond.get("字段") or "").strip()
        if not field:
            continue
        label = str(cond.get("说明") or field)
        actual = str(order.get(field) or "").strip()

        allowed = cond.get("在")
        if isinstance(allowed, list) and allowed and actual not in [str(a).strip() for a in allowed]:
            # With a large allowed set (a dozen spellings of `1 级能效`), do not dump the whole allowlist on the
            # user; the description already says it in plain words.
            shown = " / ".join(str(a) for a in allowed) if len(allowed) <= 4 else ""
            tail = f"需 {shown}, " if shown else ""
            return f"不满足前提: {label}({tail}实际 {actual or '未提供'})"

        # Numeric bounds. Unlike `门槛` (a lower bound: usable from X), `不高于` is an upper bound: unusable above X.
        # Price conditions use the same base as `门槛`: the card says "settlement price <= 6000 after discounts",
        # so it applies to the post-voucher price, not the original price.
        value = order.get(field)
        if field == "结算价":
            value = judged
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            ceiling = _money(cond.get("不高于"))
            if ceiling is not None and float(value) > ceiling:
                return f"不满足前提: {label}(需 {field} 不高于 {ceiling}, 实际 {value})"
            floor = _money(cond.get("不低于"))
            if floor is not None and float(value) < floor:
                return f"不满足前提: {label}(需 {field} 不低于 {floor}, 实际 {value})"
    return ""


def _amount(rule: dict[str, Any], price: float) -> tuple[float, str]:
    """Return this rule's deduction and formula text. The rule must already be confirmed usable.

    Returns the unrounded value: rounding happens only on output, since rounding before subtracting is off by
    a cent, and ``subsidy_calc`` subtracts unrounded subsidies, so both must agree. The formula text shows
    rounded numbers.

    ``price`` is the base of the rule's stage, not the original order price.
    """
    kind = rule["类型"]
    cap = _money(rule.get("封顶"))

    if kind == "满减":
        face = _money(rule.get("面额")) or 0.0
        return face, f"满 {_money(rule.get('门槛'))} 减 {face}"

    if kind == "立减":
        face = _money(rule.get("面额")) or 0.0
        return face, f"立减 {face}"

    if kind == "折扣":
        rate = _money(rule.get("折扣")) or 1.0
        raw = price * (1 - rate)
        if cap is not None and raw > cap:
            return cap, f"min({price} × (1 - {rate}), 封顶 {cap}) = {round(cap, 2)}"
        return raw, f"{price} × (1 - {rate}) = {round(raw, 2)}"

    if kind == "比例补贴":
        rate = _money(rule.get("比例")) or 0.0
        raw = price * rate
        if cap is not None and raw > cap:
            return cap, f"min({price} × {rate}, 封顶 {cap}) = {round(cap, 2)}"
        return raw, f"{price} × {rate} = {round(raw, 2)}"

    # 阶梯: take the highest satisfied tier
    tiers = [t for t in (rule.get("档位") or []) if _money(t.get("满")) is not None]
    hit = None
    for tier in sorted(tiers, key=lambda t: float(t["满"])):
        if price >= float(tier["满"]):
            hit = tier
    if hit is None:
        return 0.0, "无一档满足"
    face = _money(hit.get("减")) or 0.0
    return face, f"满 {_money(hit.get('满'))} 减 {face}"


def _stackability(rule: dict[str, Any]) -> str:
    """Tri-state stackability. When undeclared, the legacy `可叠加` boolean applies (absent means `不可`)."""
    declared = rule.get("可叠加性")
    if declared in _STACKABILITY:
        return str(declared)
    return "可" if bool(rule.get("可叠加")) else "不可"


def _maximal_subsets(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Enumerate all maximal feasible subsets of ``items``; conflicts come from ``_groups`` (one per group).

    Only maximal subsets matter: rules in a stage share one base and each deduction is >= 0, so adding a rule
    never costs more. This relies on there being no per-group limit; if "at most k per group" is ever added,
    enumerate all subsets again.
    """
    out: list[list[dict[str, Any]]] = []

    def walk(start: int, chosen: list[dict[str, Any]], used: set[str]) -> None:
        addable = [j for j in range(start, len(items)) if not (set(items[j]["_groups"]) & used)]
        if not addable:
            out.append(list(chosen))
            return
        head = addable[0]
        # Branch on the first addable item (take it or not); each maximal subset is generated exactly once.
        walk(head + 1, [*chosen, items[head]], used | set(items[head]["_groups"]))
        walk(head + 1, chosen, used)

    walk(0, [], set())
    return out


def _order_sensitive_warning(usable: list[dict[str, Any]]) -> str:
    """Warn when 2+ proportional rules share a stage: their real order changes the amount, so declare it."""
    for stage in sorted({int(u["阶段"]) for u in usable}):
        proportional = [u for u in usable if int(u["阶段"]) == stage and u["类型"] in _BASE_DEPENDENT_TYPES]
        if len(proportional) >= 2:
            names = " / ".join(str(u["名称"]) for u in proportional)
            return (
                f"阶段 {stage} 里有 {len(proportional)} 条比例类规则({names})并行计算; "
                "比例类规则的减额依赖基数, 真实先后会改变金额 —— 若来源写明了先后, 请用 `阶段` 声明"
            )
    return ""


def _stage_detail(stage: int, base: float, chosen: list[dict[str, Any]]) -> dict[str, Any]:
    """Detail of one stage. ``_raw`` / ``_after`` are unrounded internal values; rounding happens only on output.

    Rounding first is off by a cent: price 299.5 minus min(299.5 × 15%, 1500) = 44.925 gives 254.57, but
    subtracting the rounded 44.92 gives 254.58. Pinned byte for byte by ``test_subsidy_calc_golden.py``.
    """
    formulas: list[str] = []
    total = 0.0
    for item in chosen:
        amount, formula = _amount(item["_rule"], base)
        total += amount
        formulas.append(formula)
    return {
        "阶段": stage,
        "基数": round(base, 2),
        "用": [item["id"] for item in chosen],
        "减": round(total, 2),
        "阶段后价": round(base - total, 2),
        "算式": formulas,
        "_raw": total,
        "_after": base - total,
    }


def _strip_private(detail: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in detail.items() if not k.startswith("_")}


def _plan(
    price: float, steps: list[dict[str, Any]], used: list[str], names: list[str], unconfirmed: list[str]
) -> dict[str, Any]:
    total = min(sum(step["_raw"] for step in steps), price)
    plan: dict[str, Any] = {
        "说明": f"叠加 {len(used)} 张: {' + '.join(names)}" if len(used) > 1 else f"只用 {names[0] if names else '无'}",
        "用": used,
        "共减": round(total, 2),
        "到手价": round(price - total, 2),
        "阶段明细": [_strip_private(step) for step in steps],
    }
    if unconfirmed:
        plan["未确认"] = unconfirmed
    return plan


def _enumerate_plans(
    usable: list[dict[str, Any]],
    price: float,
    order: dict[str, Any],
    rejected: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """Enumerate candidate plans by stage. Returns (plans, enumeration info, truncated); ``rejected`` collects reasons.

    - Stages run serially: a stage's base is the price after the earlier stages.
    - Within a stage rules run in parallel: the free pool is taken whole, with at most one rule per exclusive group.
    - Stackability: ``可`` joins the pool, ``不可`` is used alone, ``未知`` is offered both ways and the plans
      containing it are marked ``未确认``.
    """
    pool = [u for u in usable if u["可叠加性"] in ("可", "未知")]
    solo = [u for u in usable if u["可叠加性"] in ("不可", "未知")]

    groups: dict[str, set[str]] = {}
    for item in pool:
        for group in item["_groups"]:
            groups.setdefault(group, set()).add(item["id"])

    truncated = False
    prefixes: list[dict[str, Any]] = [{"用": [], "名称": [], "价": price, "明细": [], "未确认": []}]
    for stage in sorted({int(u["阶段"]) for u in pool}):
        stage_rules = [u for u in pool if int(u["阶段"]) == stage]
        nxt: list[dict[str, Any]] = []
        for prefix in prefixes:
            base = prefix["价"]
            eligible: list[dict[str, Any]] = []
            for u in stage_rules:
                why = _eligibility(u["_rule"], order, base)
                if why:
                    # Record why: otherwise the rule would be in neither `可用` nor `不可用`, and the model
                    # explains from those two lists.
                    rejected.setdefault(u["id"], f"在阶段 {stage}(基数 {round(base, 2)})下不可用: {why}")
                else:
                    eligible.append(u)
            free = [u for u in eligible if not u["_groups"]]
            grouped = [u for u in eligible if u["_groups"]]
            for chosen in _maximal_subsets(grouped):
                picked = [*free, *chosen]
                if not picked:
                    nxt.append(prefix)
                    continue
                detail = _stage_detail(stage, base, picked)
                nxt.append(
                    {
                        "用": [*prefix["用"], *detail["用"]],
                        "名称": [*prefix["名称"], *(str(u["名称"]) for u in picked)],
                        "价": max(detail["_after"], 0.0),
                        "明细": [*prefix["明细"], detail],
                        "未确认": [
                            *prefix["未确认"],
                            *(f"{u['名称']} 的叠加性未确认" for u in picked if u["可叠加性"] == "未知"),
                        ],
                    }
                )
        if len(nxt) > _MAX_PLANS:
            nxt.sort(key=lambda p: p["价"])
            nxt = nxt[:_MAX_PLANS]
            truncated = True
        prefixes = nxt

    plans: list[dict[str, Any]] = [
        _plan(price, p["明细"], p["用"], p["名称"], p["未确认"]) for p in prefixes if p["用"]
    ]

    # Solo use: `不可` rules and `未知` rules (which are offered both ways). The base when used alone is the
    # starting price (no earlier stage), so eligibility is judged on it.
    for item in solo:
        if _eligibility(item["_rule"], order, price):
            continue
        amount, formula = _amount(item["_rule"], price)
        steps = [
            {
                "阶段": int(item["阶段"]),
                "基数": round(price, 2),
                "用": [item["id"]],
                "减": round(amount, 2),
                "阶段后价": round(max(price - amount, 0.0), 2),
                "算式": [formula],
                "_raw": amount,
                "_after": max(price - amount, 0.0),
            }
        ]
        unconfirmed = [f"{item['名称']} 的叠加性未确认"] if item["可叠加性"] == "未知" else []
        plans.append(_plan(price, steps, [item["id"]], [str(item["名称"])], unconfirmed))

    # Deduplicate (the same `用` combination can arrive via both `未知` routes), then sort.
    unique: dict[tuple[str, ...], dict[str, Any]] = {}
    for plan in plans:
        unique.setdefault(tuple(plan["用"]), plan)
    plans = sorted(unique.values(), key=lambda p: (-p["共减"], len(p["用"])))

    upper = 1
    for members in groups.values():
        upper *= len(members) + 1
    if not groups:
        upper = 1 if pool else 0
    info = {
        "规则数": len(usable),
        "互斥组数": len(groups),
        "方案上界": upper + len(solo),
        "实际枚举": len(plans),
        "是否截断": truncated,
    }
    return plans, info, truncated


def compute(order: Any, rules: Any, *, engine: str = LOCAL_ENGINE) -> dict[str, Any]:
    """Compute how much is deducted, the final price, and the cheapest plan for an order under the rules.

    ``engine`` is the ontology seam: only ``local-rules`` is accepted today, and a later engine keeps the same
    input (order + rules) and output (plans + caveat) shapes.
    """
    errors, warnings = _validate(rules)
    if errors:
        return {"ok": False, "engine": engine, "errors": errors}

    norm = _norm_order(order)
    price = norm["结算价"]
    if price is None:
        return {
            "ok": False,
            "engine": engine,
            "errors": [_err("E_ORDER_PRICE", "order.结算价", "订单必须给数值结算价")],
        }

    usable: list[dict[str, Any]] = []
    unusable: list[dict[str, Any]] = []
    for rule in rules:
        name = str(rule.get("名称") or rule.get("id"))
        stage = int(rule.get("阶段") or 0)
        stack = _stackability(rule)
        reason = _eligibility(rule, norm, price)
        # A pooled rule at stage > 0 that fails on the starting price may still apply: earlier stages shrink
        # its base, so a threshold or price cap can pass (the digital subsidy's "settlement price <= 6000":
        # 6100 minus a 300 voucher is 5800). Defer it and recheck on the stage base during enumeration.
        # `不可` rules only run alone, on the starting price, so they are judged on it directly.
        defer = bool(reason) and stage > 0 and stack in ("可", "未知")
        entry = {
            "id": rule.get("id"),
            "名称": name,
            "类型": rule.get("类型"),
            "阶段": stage,
            "减": _amount(rule, price)[0],
            "算式": _amount(rule, price)[1],
            "可叠加": bool(rule.get("可叠加")),
            "可叠加性": stack,
            "来源": str(rule.get("来源") or ""),
            "核验于": str(rule.get("核验于") or ""),
            "_rule": rule,
            "_groups": _str_list(rule.get("互斥组")) or [],
            "_defer": defer,
            "_reason": reason,
        }
        if reason and not defer:
            unusable.append({"id": rule.get("id"), "名称": name, "原因": reason})
        else:
            usable.append(entry)

    rejected: dict[str, str] = {}
    plans, info, truncated = _enumerate_plans(usable, price, norm, rejected)

    # Rules used by no plan are moved into `不可用` with a reason. The model explains from those two lists, and
    # a rule in neither goes unnoticed, even though it often fails because an earlier discount changed its base.
    used_ids = {rid for plan in plans for rid in plan["用"]}
    kept: list[dict[str, Any]] = []
    for entry in usable:
        if entry["id"] in used_ids:
            kept.append(entry)
            continue
        unusable.append(
            {
                "id": entry["id"],
                "名称": entry["名称"],
                "原因": entry["_reason"]
                or rejected.get(str(entry["id"]))
                or "未参与任何方案(前序优惠改变了它的基数后不再满足条件)",
            }
        )
    usable = kept

    if not plans:
        plans = [{"说明": "没有可用优惠", "用": [], "共减": 0.0, "到手价": round(price, 2)}]

    # Rounding happens only on output (see _amount). Sort on unrounded values so deductions within a cent do not swap.
    ranked = sorted(usable, key=lambda u: -u["减"])
    for item in ranked:
        item["减"] = round(item["减"], 2)
        for private in ("_rule", "_groups", "_defer", "_reason"):
            item.pop(private, None)

    assumptions = [_COMBINE_ASSUMPTION]
    if truncated:
        assumptions.append(
            f"本结果在枚举上限({_MAX_PLANS})处截断, `最优` 可能不是全局最优; 请减少同阶段规则数或拆分 `互斥组` 后重算"
        )
    sensitive = _order_sensitive_warning(usable)
    if sensitive:
        warnings.append(sensitive)

    return {
        "ok": True,
        "engine": engine,
        "订单": norm,
        "可用": ranked,
        "不可用": unusable,
        "方案": plans,
        "最优": plans[0],
        "枚举": info,
        "口径标签": _QUOTA_LABEL,
        "假设": assumptions,
        "警示": warnings,
    }


# --------------------------------------------------------------------------- #
# Fill-up
# --------------------------------------------------------------------------- #


def _threshold_gap(rules: list[dict[str, Any]], unusable: list[dict[str, Any]], price: float) -> dict[str, Any] | None:
    """Gap to the nearest reachable threshold.

    Only rules excluded solely for missing their threshold count. Rules blocked by city, category or validity
    cannot be fixed by spending more.

    Look in `不可用`, not `可用`: a rule below its threshold is never in `可用`, yet it is the one filling up must fix.
    """
    blocked = {e.get("id") for e in unusable if "未达门槛" in str(e.get("原因") or "")}
    best: dict[str, Any] | None = None
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("id") not in blocked:
            continue
        threshold = _money(rule.get("门槛"))
        if threshold is None:
            continue
        gap = threshold - price
        if gap <= 0:
            continue
        if best is None or gap < best["差额"]:
            best = {
                "规则": rule.get("id"),
                "名称": str(rule.get("名称") or rule.get("id")),
                "门槛": threshold,
                "差额": round(gap, 2),
            }
    return best


def suggest_fill(
    order: Any,
    rules: Any,
    candidates: Any,
    *,
    max_candidates: int = 20,
    top_k: int = 5,
) -> dict[str, Any]:
    """Fill-up suggestions: how far from the threshold and what is worth adding.

    Combinations with a positive net change (costlier after buying) must appear in the result, marked as not
    worthwhile; reporting only savings would suggest adding is always worth it. The subsidy's one item per
    category is typical: a second item adds spending but no subsidy.

    ``candidates``: ``[{id, 名称, 单价, 品类?}]``, supplied by the user or a page, not by our own library.
    """
    errors, _ = _validate(rules)
    if errors:
        return {"ok": False, "errors": errors}
    if not isinstance(candidates, list):
        return {"ok": False, "errors": [_err("E_FILL_CANDIDATES", "candidates", "凑单候选必须是数组")]}
    if not rules:
        # Same rule as `saving_calc`: with no rules, never answer "no way to save"; that would turn "you gave
        # me no rules" into "filling up is pointless".
        return {"ok": False, "errors": [_err("E_FILL_NO_RULES", "rules", "没有规则可算, 无法判断凑单是否划算")]}

    base = compute(order, rules)
    if not base.get("ok"):
        return base
    norm = base["订单"]
    price = float(norm["结算价"])
    floor = float(base["最优"]["到手价"])
    current = float(base["最优"]["共减"])

    # Optimistic bound: extra savings from adding items cannot exceed the sum of all rules' deductions at the
    # new price. Used for provable pruning: pruned combinations skip compute() but are still reported.
    optimistic = 0.0
    for rule in rules:
        if isinstance(rule, dict) and rule.get("类型") in _RULE_TYPES:
            optimistic += _amount(rule, price)[0]

    entries: list[dict[str, Any]] = []
    pruned = 0
    for raw in candidates[:max_candidates]:
        if not isinstance(raw, dict):
            continue
        unit = _money(raw.get("单价"))
        if unit is None or unit <= 0:
            continue
        label = str(raw.get("名称") or raw.get("id") or "")
        # Lower-bound pruning: added spend - (total rule face value - current deduction) > 0 means costlier.
        # This prunes the recomputation, not the conclusion: the "not worthwhile" result is still reported, or
        # the user sees no suggestion and may read it as "add a bit more".
        bound_gain = optimistic - current
        if unit - bound_gain > 0:
            entries.append(
                {
                    "加购": label,
                    "加购金额": round(unit, 2),
                    "净变化下界": round(unit - bound_gain, 2),
                    "结论": "不划算",
                    "依据": "下界剪枝: 即使所有优惠全部命中, 也多花这么多",
                }
            )
            pruned += 1
            continue

        bumped = dict(norm)
        # Adding an item means one more unit, so 件数 must be +1; otherwise per-person-per-category limits go
        # undetected, and "another unit earns another subsidy" is the easiest fill-up mistake.
        bumped["件数"] = float(norm.get("件数") or 1) + 1
        bumped["结算价"] = price + unit
        if raw.get("品类"):
            bumped["品类"] = str(raw["品类"])
        after = compute(bumped, rules)
        if not after.get("ok"):
            continue
        final = float(after["最优"]["到手价"])
        delta = round(final - floor, 2)
        entries.append(
            {
                "加购": label,
                "加购金额": round(unit, 2),
                "新到手价": round(final, 2),
                "净变化": delta,
                "结论": "值得" if delta < 0 else ("不划算" if delta > 0 else "持平"),
            }
        )

    entries.sort(key=lambda e: e.get("净变化", e.get("净变化下界", 0.0)))
    worth = [e for e in entries if e["结论"] == "值得"]
    return {
        "ok": True,
        "engine": base["engine"],
        "基线": {"到手价": floor, "共减": current},
        "差额": _threshold_gap(rules, base["不可用"], price),
        "建议": entries[:top_k],
        "剪枝数": pruned,
        "结论": "可以凑单" if worth else "没有能省钱的凑法",
        "口径标签": _QUOTA_LABEL,
        "假设": [
            "凑单只枚举**单件**加购(v1); 加购后按同一套规则重算, 净变化 = 新到手价 - 基线到手价。",
            "「不划算」是答案的一部分: 净变化为正说明买了反而更贵, 必须一起给出。",
        ],
    }


def render(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)
