"""voucher_rules: the guard rail between page text and engine rules.

Between ``voucher_clues`` (clues) and ``saving_calc`` (the arithmetic), reading a page into rules used to
be pure model behavior, the easiest step to invent: numbers come out of Chinese text, validity gets
skipped and sources get lost. The model copies what the page says; this tool then:

1. extracts the numbers from the source text (``满100减18.8`` / ``打9.5折`` / ``立减20``) instead of
   letting the model convert them;
2. separates "could not read" from "none": unreadable fields go to ``missing[]``;
3. requires ``来源`` (source), ``核验于`` (verified on) and ``有效期`` (validity). Without validity the rule
   is not emitted, because in ``_offer_engine`` a rule with no window is valid forever, which is how an
   expired voucher gets presented as claimable.

Like ``saving_facts``, it never fills ``MISSING`` with ``false``; that tool guards facts, this one rules.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

# Voucher type -> engine rule type (the five _offer_engine knows)
_ENGINE_TYPES = ("满减", "立减", "折扣", "比例补贴", "阶梯")

# Chinese face-value spellings. Only common forms; no guessing at site-specific layouts.
_MAN_JIAN_RE = re.compile(r"满\s*([0-9]+(?:\.[0-9]+)?)\s*元?\s*减\s*([0-9]+(?:\.[0-9]+)?)")
_LI_JIAN_RE = re.compile(r"立减\s*([0-9]+(?:\.[0-9]+)?)")
_ZHE_RE = re.compile(r"(?:打)?\s*([0-9]+(?:\.[0-9]+)?)\s*折")
_CAP_RE = re.compile(r"最多减\s*[￥¥]?\s*([0-9]+(?:\.[0-9]+)?)")
_THRESHOLD_RE = re.compile(r"满\s*([0-9]+(?:\.[0-9]+)?)\s*元?\s*可用")


def _err(code: str, path: str, message: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 2)


def _parse_original(text: str) -> dict[str, Any]:
    """Extract only what the source text makes certain; return nothing rather than guess."""
    out: dict[str, Any] = {}
    if not isinstance(text, str) or not text.strip():
        return out

    man_jian = _MAN_JIAN_RE.search(text)
    if man_jian:
        out["类型"] = "满减"
        out["门槛"] = round(float(man_jian.group(1)), 2)
        out["面额"] = round(float(man_jian.group(2)), 2)
    else:
        li_jian = _LI_JIAN_RE.search(text)
        if li_jian:
            out["类型"] = "立减"
            out["面额"] = round(float(li_jian.group(1)), 2)

    zhe = _ZHE_RE.search(text)
    if zhe:
        # "打9.5折" means paying 95%; the engine's ``折扣`` is also the fraction paid.
        rate = round(float(zhe.group(1)) / 10, 4)
        if 0 < rate <= 1:
            out["类型"] = "折扣"
            out["折扣"] = rate

    cap = _CAP_RE.search(text)
    if cap:
        out["封顶"] = round(float(cap.group(1)), 2)
    elif "门槛" not in out:
        threshold = _THRESHOLD_RE.search(text)
        if threshold:
            out["门槛"] = round(float(threshold.group(1)), 2)
    return out


def _window_ok(window: Any) -> bool:
    if not isinstance(window, dict):
        return False
    start, end = window.get("起"), window.get("止")
    if not isinstance(start, str) or not isinstance(end, str):
        return False
    try:
        date.fromisoformat(start)
        date.fromisoformat(end)
    except ValueError:
        return False
    return True


# Stacking fields carried into engine rules unchanged. This is an allowlist kept in sync with
# ``_offer_engine._KNOWN_RULE_KEYS``: a draft key missing from it is dropped, and the model
# would wrongly believe fields such as ``互斥组`` or ``阶段`` applied.
_COMBINATION_KEYS = (
    "可叠加",
    "可叠加性",
    "可叠加依据",
    "阶段",
    "门槛口径",
    "互斥组",
    "限购",
    "适用品类",
    "适用城市",
    "适用平台",
    "适用店铺",
)

# Keys a draft may carry: the above, plus face-value and provenance keys. Others go to ``未使用字段``.
_NUMERIC_DRAFT_KEYS = ("类型", "门槛", "面额", "折扣", "封顶", "比例", "档位")
_META_DRAFT_KEYS = ("id", "名称", "原文", "来源", "核验于", "有效期", "领取渠道")
_KNOWN_DRAFT_KEYS = frozenset((*_NUMERIC_DRAFT_KEYS, *_META_DRAFT_KEYS, *_COMBINATION_KEYS))


def _build_rule(
    draft: Any,
    index: int,
    errors: list[dict[str, str]],
    missing: list[dict[str, Any]],
    downgraded: list[dict[str, Any]],
    unused: list[dict[str, Any]],
) -> dict[str, Any] | None:
    path = f"drafts[{index}]"
    if not isinstance(draft, dict):
        errors.append(_err("E_DRAFT_NOT_OBJECT", path, "每条草稿必须是 object"))
        return None

    rid = str(draft.get("id") or "").strip()
    if not rid:
        errors.append(_err("E_RULE_ID_MISSING", path, "券必须有非空 id"))
        return None

    source = str(draft.get("来源") or "").strip()
    if not source:
        errors.append(_err("E_SOURCE_MISSING", f"{path}.来源", "必须给来源 URL —— 没有出处的券不许进链路"))
    verified = str(draft.get("核验于") or "").strip()
    if not verified:
        errors.append(_err("E_VERIFIED_MISSING", f"{path}.核验于", "必须给核验日期(YYYY-MM-DD)"))

    window = draft.get("有效期")
    if not _window_ok(window):
        # Hard gate: no rule without validity, since no window means valid forever in the engine.
        missing.append(
            {
                "id": rid,
                "why": "有效期读不到(需要 有效期.起 / 有效期.止 两个 YYYY-MM-DD); "
                "**不能当作一直有效** —— 请回到页面确认, 或明确说这张券的有效期没写出来",
            }
        )
        return None

    # Use what the draft states explicitly; extract the rest from the source text.
    rule: dict[str, Any] = {
        "id": rid,
        "名称": str(draft.get("名称") or draft.get("原文") or rid)[:120],
        "来源": source,
        "核验于": verified,
        "有效期": {"起": window["起"], "止": window["止"]},
    }
    for key in _NUMERIC_DRAFT_KEYS:
        value = draft.get(key)
        if value is not None and value != "":
            rule[key] = value

    derived = _parse_original(str(draft.get("原文") or ""))
    for key, value in derived.items():
        rule.setdefault(key, value)

    for key in _COMBINATION_KEYS:
        value = draft.get(key)
        if value is not None and value != "":
            rule[key] = value
    if draft.get("领取渠道"):
        rule["领取渠道"] = str(draft["领取渠道"])[:120]

    # Report unknown keys. Dropping them silently lets the model think a field such as ``互斥组`` took
    # effect when it never reached the engine.
    strays = sorted(k for k in draft if k not in _KNOWN_DRAFT_KEYS)
    if strays:
        unused.append(
            {
                "id": rid,
                "fields": strays,
                "why": "这些字段没有被带进规则(不在本工具的字段表里); 若确有必要, 请核对字段名或改走 "
                "`saving_calc` 的 `rules_json` 直接传",
            }
        )

    # ``可叠加性`` of ``可`` / ``不可`` is a claim and needs a source; without one it becomes ``未知``.
    # It does not go to ``missing``: the voucher is in the rules, only its stacking is unknown, and mixing
    # the two would make the model tell the user the voucher cannot be used.
    stack = rule.get("可叠加性")
    if stack in ("可", "不可") and not rule.get("可叠加依据"):
        rule["可叠加性"] = "未知"
        downgraded.append(
            {
                "id": rid,
                "why": f"`可叠加性` 写了 {stack!r} 但没给 `可叠加依据` —— 已降级为 `未知` "
                "(券本身仍在 rules 里, 只是叠加性不作断言)。请回页面读原文, 或对用户标 [Cannot Confirm]",
            }
        )

    if rule.get("类型") not in _ENGINE_TYPES:
        missing.append(
            {
                "id": rid,
                "why": f"认不出券的类型(引擎认 {' / '.join(_ENGINE_TYPES)}); "
                "请把页面上的面额写法原样填进 `原文`, 或直接给 `类型` + 面额/折扣",
            }
        )
        return None
    return rule


async def voucher_rules(drafts_json: str, return_json: bool = True) -> str:
    """Validate voucher drafts copied from a page into rules the engine can compute.

    Deterministic; do not convert numbers yourself.

    This is the bridge between ``voucher_clues`` (clues) and ``saving_calc`` (the arithmetic).

    drafts_json: JSON array of drafts. Each voucher::

        {"id": "hf-feixi-30",
         "原文": "满30减7.8元",          # the face value as written on the page
         "来源": "http://...",           # required: source
         "核验于": "2026-09-18",         # required: verification date
         "有效期": {"起": "...", "止": "..."},   # required: see below
         "适用品类": ["餐饮"], "适用城市": ["合肥"],
         "领取渠道": "中国银行APP", "可叠加": false}

    Optional ``类型`` / ``门槛`` / ``面额`` / ``折扣`` / ``封顶``; when absent they are extracted from ``原文``
    (``满100减18.8`` / ``打9.5折`` / ``立减20`` / ``最多减￥100``).

    Stacking fields: fill them only when the page states them; otherwise leave them empty.

    - ``阶段`` (integer) / ``门槛口径``: order of application, only when the page states it.
    - ``互斥组`` (array of strings): when the page says "cannot be used with X", put those under one group name.
    - ``可叠加性`` (``可`` / ``不可`` / ``未知``) with ``可叠加依据`` (``{来源, 核验于, 原文}``): ``可`` / ``不可``
      is a claim and needs evidence; without it the value becomes ``未知`` and is listed in ``downgraded``.
      Use ``未知`` when the page says nothing. A ``stackable`` mark can be evidence, but it only means the
      voucher stacks with other vouchers, not with the national subsidy.
    - ``适用平台`` / ``适用店铺``: the page's platform or store restriction as written.
    - ``限购`` (``{每人每类件数: N}``): only when the page states a purchase limit.

    Keys outside this table go to ``未使用字段`` rather than being dropped silently.

    Three hard gates; without them the rule is not emitted:
    - ``来源`` and ``核验于``: a voucher with no source does not enter the chain.
    - ``有效期``: no window means valid forever in the engine, so an unreadable validity stops here;
      otherwise an expired voucher looks claimable, the most expensive mistake in this flow.

    Returns ``rules`` (ready for ``saving_calc``'s ``rules_json``), ``missing`` (unreadable, with reasons)
    and ``errors`` (malformed). A voucher in ``missing`` is not in ``rules``: it is not usable yet and what
    is missing is stated. Go back to the page to fill it; never substitute a default.

    中文关键词: 券规则, 优惠规则, 满减, 折扣, 叠加, 门槛
    """
    try:
        drafts = json.loads(drafts_json)
    except ValueError as exc:
        return _fail("drafts_json 不是合法 JSON", detail=str(exc))
    if not isinstance(drafts, list):
        return _fail("drafts_json 必须是 JSON 数组")

    errors: list[dict[str, str]] = []
    missing: list[dict[str, Any]] = []
    downgraded: list[dict[str, Any]] = []
    unused: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, draft in enumerate(drafts):
        rule = _build_rule(draft, index, errors, missing, downgraded, unused)
        if rule is None:
            continue
        if rule["id"] in seen:
            errors.append(_err("E_RULE_ID_DUPLICATE", f"drafts[{index}].id", f"券 id 重复: {rule['id']!r}"))
            continue
        seen.add(rule["id"])
        rules.append(rule)

    if errors:
        return json.dumps({"ok": False, "errors": errors}, ensure_ascii=False)

    payload = {
        "ok": True,
        "rules": rules,
        "missing": missing,
        "downgraded": downgraded,
        "未使用字段": unused,
        "note": (
            "`rules` 可直接作为 `saving_calc` 的 `rules_json`。"
            "`missing` 里的券**没有进 rules**: 它们不是「没有这张券」, 而是「还读不出必要信息」 —— "
            "回到页面补齐即可, **不要替它填默认值**(尤其不要替它填有效期)。"
            "`downgraded` 里的券**在 rules 里**, 只是某个断言(如 `可叠加性`)因缺依据被降级为 `未知` —— "
            "对用户要标 `[Cannot Confirm]`, 不要说成「能叠」或「不能叠」。"
            "`未使用字段` 非空说明草稿里有字段没被带进规则(通常是字段名写错了), **先核对再往下走**。"
        ),
    }
    return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)


def _fail(reason: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "reason": reason}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)
