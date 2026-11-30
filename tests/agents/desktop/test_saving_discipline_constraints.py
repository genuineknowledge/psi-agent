"""The tool fields, parameters and worked examples cited by the saving-decision rule set match the code.

Field names the rules tell the model to report (``阶段明细`` / ``核对`` / ``净变化`` ...) must appear in the
``saving_calc`` return; named ``*_json`` parameters must be its parameters; the written stacking example
(``结算价 -> 券后基数 -> 到手价``) must give the same numbers when run through the engine; named categories must
agree with the enum; the annotation vocabulary must agree with the system prompt and the outbound stripping rules.

The meaning of the rules (such as "state it plainly when over budget") has no code to compare against and is not
pinned with keywords here: equivalent rewording would false-alarm while an inverted meaning would still pass.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psi_agent.session.history_display import EVIDENCE_MARKER_WORDS
from tests._agent_trees import require

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion and resolves by package path. Same pattern as test_voucher_chain.py.
if TYPE_CHECKING:
    from agents.desktop.tools import _category_enum, _offer_engine, saving_calc
else:
    import _category_enum
    import _offer_engine
    import saving_calc

_REPO = Path(__file__).resolve().parents[3]
_SKILL = _REPO / "agents" / "desktop" / "skills" / "saving-decision" / "SKILL.md"


def _skill_text() -> str:
    return _SKILL.read_text(encoding="utf-8")


def _slide(text: str, start_marker: str, end_marker: str) -> str:
    """Content between two markers; a missing marker makes ``index`` raise instead of silently returning an empty
    string."""
    return text[text.index(start_marker) : text.index(end_marker)]


def _constraints_block() -> str:
    return _slide(_skill_text(), "[Mandatory Constraints]", "[Execution Strategy]")


# --------------------------------------------------------------------------- #
# What the constraint block cites must match the code
#
# The rules tell the model to report a field from the tool return, pass something into a parameter, or read
# the base from a worked example. The other end is code: if a field is renamed, a parameter dropped or the
# algorithm changed, the rules teach something that does not exist and the model invents the field. So run the
# real ``saving_calc`` and the category enum and compare against what the rules name.
# --------------------------------------------------------------------------- #

_TOOLS = _REPO / "agents" / "desktop" / "tools"
_SYSTEM_PY = _REPO / "agents" / "desktop" / "systems" / "system.py"

#: Shape of the stacking example: ``<settlement> then deduct <coupon> coupon -> base <post-coupon base> -> ... -> paid
#: <price>``.
_WORKED_EXAMPLE = re.compile(r"(\d+) 先扣 (\d+) 券 -> 基数 (\d+) -> .*?-> 到手 (\d+)")


async def _saving_calc(
    *, order_json: str, rules_json: str = "", card: str = "", fill_candidates_json: str = "", observed_json: str = ""
) -> dict[str, Any]:
    return json.loads(
        await saving_calc.saving_calc(
            order_json=order_json,
            rules_json=rules_json,
            card=card,
            fill_candidates_json=fill_candidates_json,
            observed_json=observed_json,
        )
    )


def _stacking_case() -> dict[str, str]:
    """Input for the rule-set example: one stage-0 coupon plus the national-subsidy card, with a home-appliance-tier
    category."""
    match = _WORKED_EXAMPLE.search(_constraints_block())
    assert match is not None, "约束块里找不到叠加算例 —— 它是规则里唯一能让人复核基数的地方"
    price, coupon = match.group(1), match.group(2)
    order = {"结算价": float(price), "品类": "空调", "能效等级": "一级", "日期": "2026-09-30"}
    rules = [{"id": "coupon", "类型": "立减", "面额": float(coupon), "阶段": 0, "可叠加性": "未知"}]
    return {
        "order_json": json.dumps(order, ensure_ascii=False),
        "rules_json": json.dumps(rules, ensure_ascii=False),
        "card": "guobu-2026",
    }


async def test_the_worked_stacking_example_matches_the_engine() -> None:
    """The rules' "settlement -> post-coupon base -> paid" example must be what the engine computes for the same input.

    The example is the only place the rule set teaches that the base comes after the coupon. If the engine's stage
    semantics change, it teaches the wrong algorithm and the model computes by hand from it.
    """
    match = _WORKED_EXAMPLE.search(_constraints_block())
    assert match is not None
    _price, _coupon, base, final = (float(g) for g in match.groups())

    calc = await _saving_calc(**_stacking_case())
    stacked = next(plan for plan in calc["方案"] if len(plan["用"]) == 2)
    assert [step["基数"] for step in stacked["阶段明细"]][-1] == base, stacked["阶段明细"]
    assert stacked["到手价"] == final, stacked


async def test_the_fields_the_rules_tell_the_model_to_report_are_in_the_tool_output() -> None:
    """Fields the rules say to report must really be returned by the engine in the matching scenario."""
    case = _stacking_case()
    # Add a spend-X-save-Y coupon that is just out of reach so fill-in has a threshold to reach: the cheaper item
    # is recomputed (gives 净变化), and a second item of the same category is pruned (gives the 净变化 lower bound).
    rules = [
        *json.loads(case["rules_json"]),
        {
            "id": "reach",
            "类型": "满减",
            "门槛": float(json.loads(case["order_json"])["结算价"]) + 30,
            "面额": 200,
            "阶段": 0,
        },
    ]
    case["rules_json"] = json.dumps(rules, ensure_ascii=False)
    calc = await _saving_calc(
        **case,
        # A cheaper item is recomputed (gives 净变化); a second item of the same category is pruned (gives the lower
        # bound of 净变化).
        fill_candidates_json=json.dumps(
            [
                {"id": "cheap", "名称": "小配件", "单价": 50},
                {"id": "second", "名称": "同类第二件", "单价": 3000, "品类": "空调"},
            ],
            ensure_ascii=False,
        ),
        observed_json=json.dumps({"平台共减": 1.0, "来源": "https://example.invalid/checkout"}),
    )
    block = _constraints_block()

    plan_keys = set().union(*(plan.keys() for plan in calc["方案"]))
    step_keys = set().union(*(step.keys() for plan in calc["方案"] for step in plan["阶段明细"]))
    fill = calc["凑单"]
    fill_keys = set(fill) | set().union(*(entry.keys() for entry in fill["建议"]))
    produced = plan_keys | step_keys | set(calc) | fill_keys | set(calc["核对"])

    named = {
        "阶段明细",
        "未确认",
        "核对",
        "差额",
        "建议",
        "结论",
        "平台共减",
        "本引擎预测",
        "差异",
        "净变化",
        "净变化下界",
    }
    # Both directions: returned by the code and named by the rules. Checking one direction only lets a renamed
    # field in the rules silently drop out of the checked set.
    assert named <= produced, f"saving_calc 不再返回这些字段: {sorted(named - produced)}"
    unnamed = sorted(name for name in named if name not in block)
    assert not unnamed, f"约束块不再用引擎的字段名指代这些输出(改名或删掉了): {unnamed}"

    # Conclusion values named in the rules must also be values the engine gives, or the model copies a phrase the code
    # never produces.
    conclusions = {entry["结论"] for entry in fill["建议"]} | {fill["结论"]}
    for value in ("不划算", "没有能省钱的凑法"):
        if value in block:
            assert value in conclusions, f"约束块引用的结论值 {value!r} 不是引擎的输出"
    if "`未知`" in block:
        assert "未知" in _offer_engine._STACKABILITY, "约束块引用的可叠加性取值不在引擎的三态里"


def test_the_parameters_the_rules_name_are_saving_calc_parameters() -> None:
    """``*_json`` parameters named in the constraint block and the system-prompt gate must be ``saving_calc``
    parameters."""
    params = set(inspect.signature(saving_calc.saving_calc).parameters)
    gate = _tool_free_gate_text()
    for text, where in ((_constraints_block(), "约束块"), (gate, "系统提示门控")):
        named = set(re.findall(r"`([a-z_]+_json)`", text))
        assert named, f"{where}里没有点名任何 *_json 参数 —— 下面的存在性核对失去对象"
        assert named <= params, f"{where}点名了 saving_calc 没有的参数: {sorted(named - params)}"


def _tool_free_gate_text() -> str:
    """The full saving-gate constant in ``system.py`` (without importing the whole module, to avoid its sys.path side
    effects)."""
    src = _SYSTEM_PY.read_text(encoding="utf-8")
    start = src.index('_SAVING_GATE_SECTION = """')
    return src[start : src.index('"""', start + len('_SAVING_GATE_SECTION = """'))]


def test_the_category_examples_agree_with_the_enum() -> None:
    """Examples the constraint block gives as "not in the national subsidy" must really be outside that subset, and
    the named digital tier must be the enum's digital tier.

    The rules use these examples to teach the veto direction; if the enum changes, they teach a fact that no longer
    holds.
    """
    enum_mod = _category_enum
    enum = enum_mod.load_enum_sync()
    guobu = set(enum_mod.scenario_ids(enum, "guobu"))
    block = _constraints_block()

    digital = {cat for cat in guobu if enum_mod.tier_of(enum, "guobu", cat) == "数码"}
    listed = re.search(r"digital tier is exactly ([^;)]+)", block)
    assert listed is not None, "约束块没有列出数码档 —— 否决方向的例子没有参照"
    assert set(re.findall(r"[一-鿿]+", listed.group(1))) == digital, "约束块列的数码档与枚举不一致"

    ten = re.search(r"ten enum categories \(([^)]+)\)", block)
    assert ten is not None, "约束块没有列出那十个枚举品类"
    assert set(ten.group(1).split("/")) == guobu, "约束块列的十个品类与枚举的国补子集不一致"

    for counter in re.findall(r"e\.g\. ([一-鿿]+); the digital tier", block):
        assert enum_mod.resolve_in(enum, counter, "guobu") is None, f"反例 {counter} 其实能落进国补子集"


def test_annotation_vocabulary_is_one_set_and_the_outbound_filter_knows_it() -> None:
    """There is one annotation vocabulary: the rule set's, the system prompt's and the outbound stripping's must agree.

    With two prompts teaching two sets, answers mix Chinese and English while the scorer and the stripping rules know
    only one; an annotation the prompt teaches but the stripping rules do not know leaks to the user verbatim.
    """
    text = _skill_text()
    vocab = _slide(text, "[Annotation Vocabulary", "[Scenario Isolation]")
    allowed = {tag.split(":")[0] for tag in re.findall(r"`\[([A-Z][A-Za-z ]+(?::[^\]]*)?)\]`", vocab)}
    assert allowed, "规则集没有列出标注词表"

    # Bracketed English words inline in the rule-set body must all be in the vocabulary. Line-initial ones are
    # section headings and do not count; neither do back-references to a section or the two gate verdict values.
    structural = {"Final Output", "APPLIES", "DOES NOT APPLY"}
    inline = re.findall(r"(?<=.)\[([A-Z][A-Za-z ]+?)(?::[^\]\n]*)?\]", text.replace(vocab, ""))
    stray = set(inline) - structural - allowed
    assert not stray, f"规则集用了词表外的标注: {sorted(stray)}"

    for pkg in require():
        src = (_REPO / "agents" / pkg / "systems" / "system.py").read_text(encoding="utf-8")
        taught = set(re.findall(r"`\[([^\]`]+)\]`", src))
        assert taught <= allowed, f"{pkg}/system.py 教了词表外的标注: {sorted(taught - allowed)}"

    english = {word for word in EVIDENCE_MARKER_WORDS if word.isascii()}
    assert english <= allowed, f"出站剥离认的标注不在词表里: {sorted(english - allowed)}"
