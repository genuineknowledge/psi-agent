"""saving_facts: validate a savings-facts draft and assemble the fact-contract payload.

Validates and assembles only. It does not judge, compute, or use the network.

Two rules are easy to lose when a model writes the payload by hand:

1. `MISSING` must never be silently filled as `false`. A null `held` means "unknown" and goes to
   `missing[]`; `false` is a negative assertion and needs evidence.
2. The price basis must be stated. `标价` (list price) and `结算价` (settlement price) differ,
   and subsidies/coupons are computed on the settlement price. A wrong basis raises no error and
   silently yields a wrong result.

Contract details (provenance `prov`, facts/missing exclusivity, money and date formats) are
normalized here once. No policy parameters live here; callers supply rates, caps, thresholds and
category enums, and this module only checks their shape.

Coupon fields are documented in the `saving_facts` tool docstring, which is what the model reads.
Two pitfalls:

- `id` is required. Coupons are referenced by id in the contract, so a missing id is rejected with
  `E_COUPON_ID_MISSING`.
- An expired coupon is not a shape error. `valid_to` before `as_of` only adds a warning. Only date
  order (`E_DATE_ORDER`) and format raise errors.

Leave `valid_from` / `valid_to` empty when the source does not state them. A recent article can
describe a coupon window that already ended, so never fill them from the article date.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

CONTRACT = "facts/1.0"

# Price basis: only these two values are accepted.
PRICE_BASES = ("标价", "结算价")

# Coupon attribute -> fact name in the contract.
_COUPON_ATTRS = (
    ("type", "券类型"),
    ("face", "券面额"),
    ("threshold", "券门槛"),
    ("applies_to", "券适用品类"),
    ("channel", "券领取渠道"),
    ("valid_from", "券有效期起"),
    ("valid_to", "券有效期止"),
)

_MONEY_FIELDS = ("face", "threshold")


def _err(code: str, path: str, message: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_money(value: Any, path: str, errors: list[dict[str, str]]) -> float | None:
    if value is None or value == "":
        return None
    if not _is_number(value):
        errors.append(_err("E_MONEY_NOT_NUMBER", path, f"{path} 必须是数值, 实际是 {type(value).__name__}"))
        return None
    if value < 0:
        errors.append(_err("E_MONEY_NEGATIVE", path, f"{path} 不能为负: {value}"))
        return None
    return round(float(value), 2)


def _check_dates(start: Any, end: Any, path: str, errors: list[dict[str, str]]) -> None:
    """Validate that start/end dates are consistent. Expiry itself is not checked here."""
    if not isinstance(start, str) or not isinstance(end, str):
        return
    try:
        if date.fromisoformat(end) < date.fromisoformat(start):
            errors.append(_err("E_DATE_ORDER", path, f"券有效期止({end}) 早于 起({start})"))
    except ValueError:
        errors.append(_err("E_DATE_FORMAT", path, f"券有效期必须是 YYYY-MM-DD: {start!r} / {end!r}"))


def _validate_coupons(coupons: Any, errors: list[dict[str, str]]) -> list[dict[str, Any]]:
    if coupons is None:
        return []
    if not isinstance(coupons, list):
        errors.append(_err("E_COUPONS_NOT_LIST", "coupons", "coupons 必须是数组"))
        return []
    seen: set[str] = set()
    for index, coupon in enumerate(coupons):
        path = f"coupons[{index}]"
        if not isinstance(coupon, dict):
            errors.append(_err("E_COUPON_NOT_OBJECT", path, "每张券必须是 object"))
            continue
        cid = coupon.get("id")
        if not isinstance(cid, str) or not cid.strip():
            errors.append(_err("E_COUPON_ID_MISSING", path, "券必须有非空 id"))
        elif cid in seen:
            errors.append(_err("E_COUPON_ID_DUPLICATE", path, f"券 id 重复: {cid!r}"))
        else:
            seen.add(cid)
        if not isinstance(coupon.get("type"), str) or not str(coupon.get("type")).strip():
            errors.append(_err("E_COUPON_TYPE_MISSING", path, "券必须有 type(满减券/折扣券/...)"))

        for field in _MONEY_FIELDS:
            _check_money(coupon.get(field), f"{path}.{field}", errors)

        # `false` is a negative assertion and needs evidence; unknown stays null and goes to missing.
        if coupon.get("held") is False and not str(coupon.get("source") or "").strip():
            errors.append(
                _err(
                    "E_NEGATION_WITHOUT_EVIDENCE",
                    f"{path}.held",
                    "held=false 是否定断言, 必须给 source; 不确定请留 null(进 missing[], 不得填 false)",
                )
            )
        _check_dates(coupon.get("valid_from"), coupon.get("valid_to"), path, errors)
    return [c for c in coupons if isinstance(c, dict)]


def _coupon_facts(cid: str, coupon: dict[str, Any], prov: dict[str, Any]) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    for field, operator in _COUPON_ATTRS:
        value = coupon.get(field)
        if value is None or value == "":
            continue
        if field in _MONEY_FIELDS:
            value = round(float(value), 2)
        facts.append({"A": operator, "args": [cid], "val": value, "prov": dict(prov)})
    return facts


async def saving_facts(draft_json: str, return_json: bool = True) -> str:
    """Validate a savings-facts draft and assemble the fact-contract payload.

    The draft is supplied by the caller (usually the model, from retrieved clues):
    {"region": {"city": "合肥", "province": "安徽"},
     "product": {"category": "家电", "price": 499.0, "price_basis": "结算价"},
     "coupons": [{"id": "c1", "type": "满减券", "face": 100.0, "threshold": 500.0,
                  "applies_to": ["家电"], "valid_from": "2026-09-01", "valid_to": "2026-09-30",
                  "held": null, "source": "合肥市商务局公告"}]}

    Returns the payload (contract/as_of/scope/entities/facts/missing/assumptions/warnings).
    On validation failure returns {"ok": false, "errors": [...]} and no partial payload.

    Coupon fields (a missing required field is rejected with a stable error code):
    - `id`: required and unique. Coupons are referenced by id in the contract.
    - `type`: required (满减券 / 折扣券 / ...).
    - `held`: null means unknown and goes to missing[]; false requires `source`.
    - Optional: `face` / `threshold` / `applies_to` / `channel` / `valid_from` / `valid_to`.

    Also:
    - `price_basis` is required and must be `标价` or `结算价`.
    - `valid_from` / `valid_to` are 必读项 (required reads): leave them empty when unknown; do not use the
      clue's publish date.
      Expired coupons only add a warning.

    中文关键词: 省钱事实, 优惠信息, 价格事实, 券信息
    """
    try:
        draft = json.loads(draft_json)
    except (TypeError, ValueError) as exc:
        return json.dumps(
            {"ok": False, "contract": CONTRACT, "errors": [_err("E_BAD_JSON", "draft", f"草稿不是合法 JSON: {exc}")]},
            ensure_ascii=False,
        )
    if not isinstance(draft, dict):
        return json.dumps(
            {
                "ok": False,
                "contract": CONTRACT,
                "errors": [_err("E_NOT_OBJECT", "draft", "草稿顶层必须是 object")],
            },
            ensure_ascii=False,
        )

    errors: list[dict[str, str]] = []
    warnings: list[str] = []

    product = draft.get("product") if isinstance(draft.get("product"), dict) else {}
    region = draft.get("region") if isinstance(draft.get("region"), dict) else {}

    price = _check_money(product.get("price"), "product.price", errors)
    basis = product.get("price_basis")
    if price is not None and basis not in PRICE_BASES:
        errors.append(
            _err(
                "E_PRICE_BASIS",
                "product.price_basis",
                f"给了 price 就必须标明基数, 只能是 {' / '.join(PRICE_BASES)}; 实际 {basis!r}",
            )
        )

    coupons = _validate_coupons(draft.get("coupons"), errors)
    if errors:
        return json.dumps({"ok": False, "contract": CONTRACT, "errors": errors}, ensure_ascii=False)

    as_of = draft.get("as_of") if isinstance(draft.get("as_of"), str) and draft["as_of"].strip() else _now()
    city = str(region.get("city") or "").strip()
    province = str(region.get("province") or "").strip()

    entities: dict[str, dict[str, str]] = {"p": {"concept": "商品"}, "u": {"concept": "消费者"}}
    usr_prov: dict[str, Any] = {"src": "user", "at": as_of}
    prod_prov: dict[str, Any] = {"src": str(product.get("source") or "user"), "at": as_of}

    facts: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []

    category = str(product.get("category") or "").strip()
    if category:
        facts.append({"A": "商品品类", "args": ["p"], "val": category, "prov": dict(prod_prov)})
    else:
        missing.append({"A": "商品品类", "args": ["p"], "why": "未识别出商品品类, 需向用户确认"})

    if price is not None:
        facts.append(
            {
                "A": "结算价" if basis == "结算价" else "商品价格",
                "args": ["p"],
                "val": price,
                "prov": {**prod_prov, "note": f"基数={basis}"},
            }
        )
    else:
        missing.append({"A": "商品价格", "args": ["p"], "why": "未提供价格, 需向用户确认"})

    energy = str(product.get("energy_level") or "").strip()
    if energy:
        facts.append({"A": "能效等级", "args": ["p"], "val": energy, "prov": dict(prod_prov)})

    if city:
        facts.append({"A": "用户所在地", "args": ["u"], "val": city, "prov": dict(usr_prov)})
    else:
        missing.append({"A": "用户所在地", "args": ["u"], "why": "未提供所在城市; 补贴按地域分层, 需向用户确认"})

    for index, coupon in enumerate(coupons, start=1):
        cid = f"c{index}"
        entities[cid] = {"concept": "消费券"}
        coupon_prov: dict[str, Any] = {
            "src": "search" if coupon.get("source") else "user",
            "ref": coupon.get("source") or "",
            "at": str(coupon.get("verified_at") or as_of),
        }
        facts.extend(_coupon_facts(cid, coupon, coupon_prov))

        held = coupon.get("held")
        if isinstance(held, bool):
            facts.append({"A": "持有券", "args": ["u", cid], "val": held, "prov": dict(coupon_prov)})
        else:
            missing.append(
                {
                    "A": "持有券",
                    "args": ["u", cid],
                    "why": "用户未说明是否持有该券; agent 无法查询用户券包, 需向用户确认",
                }
            )

        valid_to = coupon.get("valid_to")
        if isinstance(valid_to, str) and valid_to < as_of[:10]:
            warnings.append(f"券 {cid} 有效期止 {valid_to}, 相对 as_of({as_of[:10]}) 已过期")

    payload: dict[str, Any] = {
        "ok": True,
        "contract": CONTRACT,
        "as_of": as_of,
        "scope": {"region": city or "", "base_region": province or "全国"},
        "entities": entities,
        "facts": facts,
        "missing": missing,
        "assumptions": [],
    }
    if warnings:
        payload["warnings"] = warnings
    return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)
