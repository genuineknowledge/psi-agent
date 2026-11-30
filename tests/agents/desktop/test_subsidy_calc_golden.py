# ruff: noqa: RUF001, RUF003, E501
# The file is generated: its contents are frozen real output. Full-width punctuation and × are data, and so
# are the 600-character lines; splitting them would change the values.
"""Golden output of `subsidy_calc`, frozen before the refactor.

The tool is live and has an offline eval baseline but no unit tests of its own. Its output is frozen here
verbatim so the refactor to a single engine must reproduce it exactly.

The values were produced before the refactor, not derived from the new implementation.

Refrozen once: added status / count / subsidized-count / local_policy fields, reworded the messages,
changed unrecognised energy grades such as `1.5匹` from non-compliant to unknown, and changed digital
items over 6000 from an assertion to unknown. All amounts equal the pre-refreeze values.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from agents.desktop.tools import subsidy_calc as _subsidy_calc
else:
    import subsidy_calc as _subsidy_calc

#: (settlement price, category, energy grade, province, full pre-refactor return as a **JSON string**)
GOLDEN: list[tuple[float, str, str, str, str]] = [
    (
        3000.0,
        "空调",
        "一级",
        "安徽",
        '{"ok": true, "status": "eligible", "category": "家电（以旧换新类）", "kind": "空调", "结算价": 3000.0, "件数": 1, "补贴件数": 1, "补贴比例": "15%", "单件上限": 1500.0, "补贴": 450.0, "到手价": 2550.0, "公式": "补贴 = min(结算价 × 15%, 上限 1500.0) = min(3000.0 × 0.15, 1500.0) = 450.0", "region": "安徽", "region_basis": "只按全国口径计算；本卡没有收录安徽的地方细则，地方是否另有规定未知，以下单结算页为准", "assumption": "没有说明今年是否已用过该品类的国补名额，按未使用计算（每人每类限 1 件）；如果用过，这次不再补贴", "口径标签": "2026 现行（政策参数非实时，以下单结算页为准）", "note": "结算价按扣完平台券/会员/店铺优惠后的成交价传入；省份资格另行确认。"}',
    ),
    (
        12000.0,
        "空调",
        "一级",
        "安徽",
        '{"ok": true, "status": "eligible", "category": "家电（以旧换新类）", "kind": "空调", "结算价": 12000.0, "件数": 1, "补贴件数": 1, "补贴比例": "15%", "单件上限": 1500.0, "补贴": 1500.0, "到手价": 10500.0, "公式": "补贴 = min(结算价 × 15%, 上限 1500.0) = min(12000.0 × 0.15, 1500.0) = 1500.0", "region": "安徽", "region_basis": "只按全国口径计算；本卡没有收录安徽的地方细则，地方是否另有规定未知，以下单结算页为准", "assumption": "没有说明今年是否已用过该品类的国补名额，按未使用计算（每人每类限 1 件）；如果用过，这次不再补贴", "口径标签": "2026 现行（政策参数非实时，以下单结算页为准）", "note": "结算价按扣完平台券/会员/店铺优惠后的成交价传入；省份资格另行确认。"}',
    ),
    (
        299.5,
        "冰箱",
        "一级",
        "安徽",
        '{"ok": true, "status": "eligible", "category": "家电（以旧换新类）", "kind": "冰箱", "结算价": 299.5, "件数": 1, "补贴件数": 1, "补贴比例": "15%", "单件上限": 1500.0, "补贴": 44.92, "到手价": 254.57, "公式": "补贴 = min(结算价 × 15%, 上限 1500.0) = min(299.5 × 0.15, 1500.0) = 44.92", "region": "安徽", "region_basis": "只按全国口径计算；本卡没有收录安徽的地方细则，地方是否另有规定未知，以下单结算页为准", "assumption": "没有说明今年是否已用过该品类的国补名额，按未使用计算（每人每类限 1 件）；如果用过，这次不再补贴", "口径标签": "2026 现行（政策参数非实时，以下单结算页为准）", "note": "结算价按扣完平台券/会员/店铺优惠后的成交价传入；省份资格另行确认。"}',
    ),
    (
        6000.0,
        "手机",
        "一级",
        "安徽",
        '{"ok": true, "status": "eligible", "category": "数码（数码智能产品类）", "kind": "手机", "结算价": 6000.0, "件数": 1, "补贴件数": 1, "补贴比例": "15%", "单件上限": 500.0, "补贴": 500.0, "到手价": 5500.0, "公式": "补贴 = min(结算价 × 15%, 上限 500.0) = min(6000.0 × 0.15, 500.0) = 500.0", "region": "安徽", "region_basis": "只按全国口径计算；本卡没有收录安徽的地方细则，地方是否另有规定未知，以下单结算页为准", "assumption": "没有说明今年是否已用过该品类的国补名额，按未使用计算（每人每类限 1 件）；如果用过，这次不再补贴", "口径标签": "2026 现行（政策参数非实时，以下单结算页为准）", "note": "结算价按扣完平台券/会员/店铺优惠后的成交价传入；省份资格另行确认。"}',
    ),
    (
        6001.0,
        "手机",
        "一级",
        "安徽",
        '{"ok": false, "status": "unknown", "reason": "数码类单件结算价 ≤6000 元，当前 6001.0 超门槛，不参与 2026 全国国补；部分省份对 6000 元以上的数码产品另有地方补贴，本卡没有收录任何省份的地方细则，是否有补贴、补多少都无法判断，需按所在省商务厅当期公告或下单结算页核实，不得断言『完全无补贴』", "local_policy": "本卡只收录全国口径，没有收录安徽的地方细则。安徽是否另有规定、补多少都未知，需按安徽商务厅当期公告核实", "subsidy": 0, "final_price": 6001.0, "quota_label": "2026 现行"}',
    ),
    (
        5000.0,
        "平板",
        "",
        "安徽",
        '{"ok": true, "status": "eligible", "category": "数码（数码智能产品类）", "kind": "平板", "结算价": 5000.0, "件数": 1, "补贴件数": 1, "补贴比例": "15%", "单件上限": 500.0, "补贴": 500.0, "到手价": 4500.0, "公式": "补贴 = min(结算价 × 15%, 上限 500.0) = min(5000.0 × 0.15, 500.0) = 500.0", "region": "安徽", "region_basis": "只按全国口径计算；本卡没有收录安徽的地方细则，地方是否另有规定未知，以下单结算页为准", "assumption": "没有说明今年是否已用过该品类的国补名额，按未使用计算（每人每类限 1 件）；如果用过，这次不再补贴", "口径标签": "2026 现行（政策参数非实时，以下单结算页为准）", "note": "结算价按扣完平台券/会员/店铺优惠后的成交价传入；省份资格另行确认。"}',
    ),
    (
        1500.0,
        "笔记本",
        "2级",
        "",
        '{"ok": false, "status": "ineligible", "reason": "家电需 1 级能效/水效，当前能效为 2级，不符合 2026 国补条件", "subsidy": 0, "final_price": 1500.0, "quota_label": "2026 现行"}',
    ),
    (
        2000.0,
        "电视柜",
        "一级",
        "安徽",
        '{"ok": false, "status": "unknown", "reason": "认不出「电视柜」属于哪个国补品类（2026 国补家电 6 类：冰箱/洗衣机/电视/空调/热水器/电脑；数码 4 类：手机/平板/智能手表手环/智能眼镜）。如果它是其中某一类的具体型号，请换成品类名再查；不能据此断定它不在国补范围内", "suggest_search": true, "subsidy": 0, "final_price": 2000.0, "quota_label": "2026 现行"}',
    ),
    (
        3000.0,
        "空调",
        "1.5匹",
        "安徽",
        '{"ok": false, "status": "unknown", "reason": "认不出能效等级「1.5匹」，无法判断是否符合 2026 国补条件。请看机身上的中国能效标识，确认是不是 1 级", "need_energy_level": true, "subsidy": 0, "final_price": 3000.0, "quota_label": "2026 现行"}',
    ),
    (
        100.0,
        "洗衣机",
        "一级",
        "山东",
        '{"ok": true, "status": "eligible", "category": "家电（以旧换新类）", "kind": "洗衣机", "结算价": 100.0, "件数": 1, "补贴件数": 1, "补贴比例": "15%", "单件上限": 1500.0, "补贴": 15.0, "到手价": 85.0, "公式": "补贴 = min(结算价 × 15%, 上限 1500.0) = min(100.0 × 0.15, 1500.0) = 15.0", "region": "山东", "region_basis": "只按全国口径计算；本卡没有收录山东的地方细则，地方是否另有规定未知，以下单结算页为准", "assumption": "没有说明今年是否已用过该品类的国补名额，按未使用计算（每人每类限 1 件）；如果用过，这次不再补贴", "口径标签": "2026 现行（政策参数非实时，以下单结算页为准）", "note": "结算价按扣完平台券/会员/店铺优惠后的成交价传入；省份资格另行确认。"}',
    ),
]


@pytest.mark.parametrize(("price", "category", "energy", "region", "expected_json"), GOLDEN)
async def test_output_is_byte_for_byte_unchanged(
    price: float, category: str, energy: str, region: str, expected_json: str
) -> None:
    """Pin public behavior from before the refactor.

    `subsidy_calc` is live and referenced by the SKILL and evals, so its output shape and values must not
    change; the single-engine refactor is internal only.
    """
    out = json.loads(
        await _subsidy_calc.subsidy_calc(
            price=price, price_basis="结算价", category=category, energy_level=energy, region=region
        )
    )
    assert out == json.loads(expected_json)
