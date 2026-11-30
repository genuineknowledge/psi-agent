"""Regression criteria for `saving_facts`, the agent-side executable form of the fact contract.

The tool decides no policy and computes no money; it only ensures the facts fed to the ontology have the right
shape. Two layers:

1. Structural validation returns stable error codes per the contract and never a half-built payload.
2. Contract invariants hold on every successful payload, pinned by one traversal assertion. The key one: `MISSING`
   must never be silently filled as `false`. "Do not know whether the user has this coupon" and "the user does not
   have it" are opposites, and a wrong fill gives a plausible wrong answer.
"""

from __future__ import annotations

import json

# Runtime and ty take different branches: at runtime a sibling conftest puts the tools directory on sys.path
# (bare-name imports); ty does not see that insertion and resolves by package path. Same pattern as
# test_fusion_memory_tools.py.
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from agents.desktop.tools import saving_facts as _saving_facts
else:
    import saving_facts as _saving_facts

# A "everything present" draft; each case below changes only one thing.
FULL_DRAFT: dict[str, Any] = {
    "as_of": "2026-09-17T15:30:00+08:00",
    "region": {"city": "合肥", "province": "安徽"},
    "product": {"category": "家电", "price": 499.0, "price_basis": "结算价"},
    "coupons": [
        {
            "id": "c1",
            "type": "满减券",
            "face": 100.0,
            "threshold": 500.0,
            "applies_to": ["家电"],
            "channel": "云闪付",
            "valid_from": "2026-09-01",
            "valid_to": "2026-09-30",
            "held": True,
            "source": "合肥市商务局公告",
        }
    ],
}


def _draft(**overrides: Any) -> str:
    draft = json.loads(json.dumps(FULL_DRAFT))  # deep copy so cases do not pollute each other
    draft.update(overrides)
    return json.dumps(draft, ensure_ascii=False)


async def _call(draft_json: str) -> dict[str, Any]:
    return json.loads(await _saving_facts.saving_facts(draft_json))


def _assert_contract_invariants(payload: dict[str, Any]) -> None:
    """Contract invariants every successful payload must satisfy."""
    assert payload["contract"] == "facts/1.0"
    assert payload["ok"] is True

    # 1. facts and missing are exclusive: the same (operator, arguments) must not appear in both
    def keys(items: list[dict[str, Any]]) -> set[tuple[str, tuple[str, ...]]]:
        return {(item["A"], tuple(item["args"])) for item in items}

    both = keys(payload["facts"]) & keys(payload["missing"])
    assert not both, f"facts 与 missing 重叠: {both}"

    # 2. Every fact has provenance, and val is never null (absence goes to missing, not a null placeholder)
    for fact in payload["facts"]:
        assert fact.get("prov"), f"事实缺 prov: {fact}"
        assert fact["val"] is not None, f"事实 val 为 null, 应改走 missing: {fact}"

    # 3. Every entity a fact refers to must be declared
    declared = set(payload["entities"])
    for fact in payload["facts"]:
        for arg in fact["args"]:
            assert arg in declared, f"事实引用了未声明的实体 {arg!r}: {fact}"

    # 4. missing must say why it is missing
    for item in payload["missing"]:
        assert item.get("why"), f"missing 没写原因: {item}"

    # 5. **MISSING must not be silently filled as false**; this is the main reason the tool exists
    for item in payload["missing"]:
        assert item["A"] != "持有券" or not any(f["A"] == "持有券" and f["val"] is False for f in payload["facts"]), (
            "缺失的持有券被静默写成了 false"
        )


# --------------------------------------------------------------------------- #
# Contract invariants
# --------------------------------------------------------------------------- #


async def test_full_draft_assembles_a_contract_payload() -> None:
    payload = await _call(_draft())
    _assert_contract_invariants(payload)

    assert payload["as_of"] == "2026-09-17T15:30:00+08:00"
    assert payload["scope"] == {"region": "合肥", "base_region": "安徽"}
    assert payload["entities"]["p"] == {"concept": "商品"}
    assert payload["entities"]["u"] == {"concept": "消费者"}
    assert payload["entities"]["c1"] == {"concept": "消费券"}
    assert payload["missing"] == []
    assert payload["assumptions"] == []

    facts = {(f["A"], tuple(f["args"])): f["val"] for f in payload["facts"]}
    assert facts[("商品品类", ("p",))] == "家电"
    assert facts[("结算价", ("p",))] == 499.0  # the base is the settlement price, so the operator is 结算价
    assert facts[("用户所在地", ("u",))] == "合肥"
    assert facts[("券面额", ("c1",))] == 100.0
    assert facts[("券门槛", ("c1",))] == 500.0
    assert facts[("券类型", ("c1",))] == "满减券"
    assert facts[("券适用品类", ("c1",))] == ["家电"]
    assert facts[("券有效期止", ("c1",))] == "2026-09-30"
    assert facts[("持有券", ("u", "c1"))] is True


async def test_unknown_holding_becomes_missing_not_false() -> None:
    """`held: null` means unknown -> goes to missing; it must never be filled as false."""
    draft = json.loads(_draft())
    draft["coupons"][0]["held"] = None

    payload = await _call(json.dumps(draft, ensure_ascii=False))
    _assert_contract_invariants(payload)

    assert ("持有券", ("u", "c1")) in {(m["A"], tuple(m["args"])) for m in payload["missing"]}
    assert not [f for f in payload["facts"] if f["A"] == "持有券"]
    why = next(m["why"] for m in payload["missing"] if m["A"] == "持有券")
    assert "券包" in why  # says the agent could not get it, instead of glossing over


async def test_negative_assertion_without_evidence_is_rejected() -> None:
    """`held: false` is a negative assertion; without provenance it fails, which is exactly "writing unknown as
    none"."""
    draft = json.loads(_draft())
    draft["coupons"][0]["held"] = False
    draft["coupons"][0].pop("source")

    payload = await _call(json.dumps(draft, ensure_ascii=False))
    assert payload["ok"] is False
    assert [e["code"] for e in payload["errors"]] == ["E_NEGATION_WITHOUT_EVIDENCE"]


async def test_negative_assertion_with_evidence_is_accepted() -> None:
    draft = json.loads(_draft())
    draft["coupons"][0]["held"] = False  # source is still kept

    payload = await _call(json.dumps(draft, ensure_ascii=False))
    _assert_contract_invariants(payload)
    facts = {(f["A"], tuple(f["args"])): f["val"] for f in payload["facts"]}
    assert facts[("持有券", ("u", "c1"))] is False


async def test_every_success_path_holds_the_invariants() -> None:
    """Run several real shapes; the invariants must hold on every successful path."""
    variants: list[dict[str, Any]] = []

    minimal = {"product": {"category": "手机", "price": 4000.0, "price_basis": "标价"}}
    variants.append(minimal)

    no_coupons = dict(FULL_DRAFT)
    no_coupons["coupons"] = []
    variants.append(no_coupons)

    unknown_hold = json.loads(_draft())
    unknown_hold["coupons"][0]["held"] = None
    variants.append(unknown_hold)

    expired = json.loads(_draft())
    expired["coupons"][0]["valid_from"] = "2026-08-01"
    expired["coupons"][0]["valid_to"] = "2026-08-31"
    variants.append(expired)

    for draft in variants:
        payload = await _call(json.dumps(draft, ensure_ascii=False))
        _assert_contract_invariants(payload)


# --------------------------------------------------------------------------- #
# Amount base: a price without its basis is rejected on the voucher path
# --------------------------------------------------------------------------- #


async def test_price_without_basis_is_rejected() -> None:
    """List price and settlement price are different; without the base the draft does not pass, since a wrong one
    computes
    silently wrong."""
    draft = json.loads(_draft())
    draft["product"].pop("price_basis")

    payload = await _call(json.dumps(draft, ensure_ascii=False))
    assert payload["ok"] is False
    assert [e["code"] for e in payload["errors"]] == ["E_PRICE_BASIS"]
    assert "结算价" in payload["errors"][0]["message"]


async def test_basis_picks_the_operator_name() -> None:
    """The base is not a note; it decides the operator: list price -> 商品价格, settlement price -> 结算价."""
    listed = json.loads(_draft())
    listed["product"]["price_basis"] = "标价"
    payload = await _call(json.dumps(listed, ensure_ascii=False))
    operators = {f["A"] for f in payload["facts"]}
    assert "商品价格" in operators
    assert "结算价" not in operators

    settled = await _call(_draft())
    operators = {f["A"] for f in settled["facts"]}
    assert "结算价" in operators
    assert "商品价格" not in operators


async def test_basis_note_survives_in_provenance() -> None:
    payload = await _call(_draft())
    fact = next(f for f in payload["facts"] if f["A"] == "结算价")
    assert "结算价" in fact["prov"].get("note", "")


# --------------------------------------------------------------------------- #
# Missing facts: go to missing with a reason, not silently one fewer
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("mutate", "operator", "keyword"),
    [
        (lambda d: d.pop("region"), "用户所在地", "地域分层"),
        (lambda d: d["product"].pop("category"), "商品品类", "品类"),
        (lambda d: d["product"].pop("price"), "商品价格", "价格"),
    ],
)
async def test_missing_facts_are_declared_with_a_reason(mutate: Any, operator: str, keyword: str) -> None:
    draft = json.loads(_draft())
    mutate(draft)

    payload = await _call(json.dumps(draft, ensure_ascii=False))
    _assert_contract_invariants(payload)
    item = next(m for m in payload["missing"] if m["A"] == operator)
    assert keyword in item["why"]
    assert not [f for f in payload["facts"] if f["A"] == operator]


# --------------------------------------------------------------------------- #
# Structural validation: stable error codes, no half-built output
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("draft_json", "code"),
    [
        ("{not json", "E_BAD_JSON"),
        ("[1, 2, 3]", "E_NOT_OBJECT"),
        ('{"coupons": "c1"}', "E_COUPONS_NOT_LIST"),
        ('{"coupons": [{"type": "满减券"}]}', "E_COUPON_ID_MISSING"),
        ('{"coupons": [{"id": "a"}]}', "E_COUPON_TYPE_MISSING"),
        ('{"coupons": [{"id": "a", "type": "满减券"}, {"id": "a", "type": "折扣券"}]}', "E_COUPON_ID_DUPLICATE"),
        ('{"coupons": [{"id": "a", "type": "满减券", "face": -1}]}', "E_MONEY_NEGATIVE"),
        ('{"coupons": [{"id": "a", "type": "满减券", "face": "一百"}]}', "E_MONEY_NOT_NUMBER"),
        (
            '{"coupons": [{"id": "a", "type": "满减券", "valid_from": "2026-09-30", "valid_to": "2026-09-01"}]}',
            "E_DATE_ORDER",
        ),
    ],
)
async def test_structural_errors_return_stable_codes(draft_json: str, code: str) -> None:
    payload = await _call(draft_json)
    assert payload["ok"] is False
    assert code in [e["code"] for e in payload["errors"]]
    assert "facts" not in payload  # a failure produces no half-built output


async def test_errors_carry_a_path_so_the_caller_can_locate_them() -> None:
    draft = json.loads(_draft())
    draft["coupons"][0]["face"] = -5
    payload = await _call(json.dumps(draft, ensure_ascii=False))
    assert payload["errors"][0]["path"] == "coupons[0].face"


# --------------------------------------------------------------------------- #
# Validity: report facts only (date comparison); do not judge "expired" on the ontology's behalf
# --------------------------------------------------------------------------- #


async def test_expired_coupon_is_reported_as_a_warning_not_a_verdict() -> None:
    draft = json.loads(_draft())
    draft["coupons"][0]["valid_from"] = "2026-08-01"
    draft["coupons"][0]["valid_to"] = "2026-08-31"  # start and end are consistent, but the whole range is before as_of

    payload = await _call(json.dumps(draft, ensure_ascii=False))
    _assert_contract_invariants(payload)
    assert any("已过期" in w for w in payload.get("warnings", []))
    # Facts still carry the validity as is; the judgment is left to the ontology
    facts = {f["A"]: f["val"] for f in payload["facts"]}
    assert facts["券有效期止"] == "2026-08-31"


async def test_as_of_defaults_to_now_when_the_draft_omits_it() -> None:
    draft = json.loads(_draft())
    draft.pop("as_of")
    payload = await _call(json.dumps(draft, ensure_ascii=False))
    _assert_contract_invariants(payload)
    assert payload["as_of"][:2] == "20"  # ISO 8601 with a year
    assert "T" in payload["as_of"]


# --------------------------------------------------------------------------- #
# The tool description is the contract: the model reads the docstring, not the validation code
# --------------------------------------------------------------------------- #


def test_the_docstring_documents_every_coupon_field() -> None:
    """A coupon field added but not documented in the docstring makes every call site stumble again.

    Failure shape: a caller writes a draft from the docstring, which omits the required `id`, and the draft is rejected
    with `E_COUPON_ID_MISSING`; that requirement exists only in the validation code.
    """
    doc = _saving_facts.saving_facts.__doc__ or ""

    for name in ("id", "type", "held"):
        assert name in doc, f"docstring 没提到必填字段 {name}"

    for field, _operator in _saving_facts._COUPON_ATTRS:
        assert field in doc, f"docstring 没提到券字段 {field}(_COUPON_ATTRS 里有)"


def test_the_docstring_says_expiry_is_a_warning_not_an_error() -> None:
    """Expiry is a freshness judgment, not a shape error.

    Without this, callers would think expired coupons get blocked and add their own check; by contract they go into
    the payload as is and the ontology decides. ``valid_from`` / ``valid_to`` are also must-read: a recent-looking
    article may carry coupons valid for only a few days.
    """
    doc = _saving_facts.saving_facts.__doc__ or ""
    assert "warnings" in doc
    assert "valid_from" in doc and "valid_to" in doc
    assert "必读项" in doc
