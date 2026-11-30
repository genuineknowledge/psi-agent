"""Regression criteria for the national-subsidy fact card, the single source of policy parameters.

Three things are pinned:

1. Single source: rates, caps, thresholds and the category list exist only in ``fact-cards/guobu-2026.yaml``;
   the two tools' ``.py`` files must not hold a second copy.
2. Editing the card changes behavior: after lowering a cap in the card, ``policy_query`` and ``subsidy_calc``
   must change together. Scanning literals cannot catch a copy that happens to be identical.
3. No drift: moving parameters from code to the card is a pure refactor, so per-category parameters,
   ``supported_text`` and category normalisation behave exactly as before.

The sibling ``conftest.py`` puts ``agents/desktop/tools`` on ``sys.path``, so tool modules are imported by bare
name, as in ``test_fusion_memory_*.py``.
"""

from __future__ import annotations

# RUF001: several assertions pin the expected output itself; the full-width colons, brackets and book-title
# marks in the policy wording are the bytes users see, and changing them would weaken the no-drift check.
# ruff: noqa: RUF001
import ast
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

# The two branches differ on purpose: at runtime the sibling conftest puts ``agents/desktop/tools`` on
# sys.path and tools and tests import by bare name; ty does not see that insertion and resolves by package
# path. Same pattern as ``test_fusion_memory_tools.py``.
if TYPE_CHECKING:
    from agents.desktop.tools import _category_enum, _fact_cards, _guobu_categories, policy_query, subsidy_calc
else:
    import _category_enum
    import _fact_cards
    import _guobu_categories
    import policy_query
    import subsidy_calc

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKSPACE_ROOT = REPO_ROOT / "agents" / "desktop"
TOOLS_DIR = WORKSPACE_ROOT / "tools"
CARD_PATH = WORKSPACE_ROOT / "fact-cards" / "guobu-2026.yaml"
ENUM_PATH = WORKSPACE_ROOT / "sources" / "category-enum.yaml"

# Policy literals each tool held before the migration; they must now appear only in the card.
# Floats only: ``1500 in {1500.0}`` is true in Python, so integer literals are caught too.
BANNED_NUMBERS = {0.15, 1500.0, 500.0, 6000.0}
BANNED_STRINGS = {"15%", "1500 元", "500 元", "≤6000 元", "1 级能效/水效", "每人每类 1 件"}

TOOL_SOURCES = ("policy_query.py", "subsidy_calc.py", "_guobu_categories.py")


def _card() -> dict[str, Any]:
    return yaml.safe_load(CARD_PATH.read_text(encoding="utf-8"))


def _docstring_values(tree: ast.Module) -> set[str]:
    """Original text of module/function/class docstrings; historical figures in them do not count as a copy."""
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None:
                values.add(doc)
    return values


def _code_literals(py_name: str) -> tuple[set[Any], set[str]]:
    """(numeric literals, non-docstring string literals)."""
    tree = ast.parse((TOOLS_DIR / py_name).read_text(encoding="utf-8"))
    docstrings = _docstring_values(tree)
    numbers: set[Any] = set()
    strings: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
            continue
        if isinstance(node.value, (int, float)):
            numbers.add(node.value)
        elif isinstance(node.value, str) and node.value not in docstrings:
            strings.add(node.value)
    return numbers, strings


# --------------------------------------------------------------------------- #
# The card itself
# --------------------------------------------------------------------------- #


def test_card_loads_and_declares_its_own_freshness() -> None:
    """The card must carry its version and the three freshness fields; policy queries pass them to the model as is."""
    card = _card()
    assert card["card"] == "guobu"
    for key in ("version", "verified_at", "expires_at", "year"):
        assert card.get(key), f"资料卡缺少 {key}"


def test_alias_table_covers_exactly_the_card_categories() -> None:
    """The category set used for normalisation must match the card's categories exactly.

    This is the seam of the split "category list on the card, aliases in the enum": adding a category on one side
    only fails here instead of at runtime.

    Before the runtime source switch this asserted ``set(_guobu_categories.ALIASES) == set(_card()["categories"])``;
    the hard-coded alias table is gone (aliases live only in ``sources/category-enum.yaml``), so the same assertion
    now asks the enum's national-subsidy subset. The strength is unchanged; only what it asks changed.
    """
    enum = yaml.safe_load(ENUM_PATH.read_text(encoding="utf-8"))
    assert set(_category_enum.scenario_ids(enum, "guobu")) == set(_card()["categories"])


def test_every_category_points_at_a_defined_tier() -> None:
    card = _card()
    for kind, entry in card["categories"].items():
        assert entry["tier"] in card["tiers"], f"品类 {kind} 指向了未定义的档位 {entry['tier']}"


def test_every_tier_carries_the_machine_values_the_tools_need() -> None:
    """The tools accept only these four machine values; a missing one is a configuration error, not bad input."""
    for name, tier in _card()["tiers"].items():
        for field in ("rate", "cap", "price_gate", "energy_required"):
            assert field in tier, f"档位 {name} 缺少 {field}"


def test_supported_text_layout_is_complete() -> None:
    """Assembly rules must also come from the card; a default in code would be a second data source."""
    layout = _card()["supported_text"]
    for key in ("prefix", "tier_tpl", "tier_join", "item_join"):
        assert layout.get(key), f"supported_text 缺少 {key}"


def test_card_root_is_the_pack_that_defines_the_tools() -> None:
    """The card root must be the package that defines the two tools, not the first one on ``sys.path``.

    If another pack on ``sys.path`` also has ``tools/_runtime_paths.py``, bare-name imports resolve to whichever
    comes first, so resolving the card root with ``_runtime_paths.agent_dir()`` could point at that package and the
    card would not be found. This keeps that regression from returning quietly.
    """
    assert _fact_cards._roots() == [WORKSPACE_ROOT]
    assert (WORKSPACE_ROOT / "fact-cards" / "guobu-2026.yaml").is_file()


# --------------------------------------------------------------------------- #
# No drift (behavior baseline from before the migration)
# --------------------------------------------------------------------------- #


def test_supported_text_is_byte_identical_to_the_pre_migration_string() -> None:
    """This sentence used to be a hand-written constant and is now assembled from the category table; it must be
    identical."""
    assert _fact_cards.supported_text(_card()) == (
        "2026 国补家电 6 类：冰箱/洗衣机/电视/空调/热水器/电脑；数码 4 类：手机/平板/智能手表手环/智能眼镜"
    )


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("冰箱", "冰箱"),
        ("电冰箱", "冰箱"),
        ("笔记本", "电脑"),
        ("游戏本", "电脑"),
        ("平板电脑", "平板"),
        ("pad", "平板"),
        ("智能手表手环", "手表"),
        ("智能眼镜", "眼镜"),
        ("滚筒洗衣机", "洗衣机"),
        # Compound words and accessories must not match: they do not end with the category word
        ("电视柜", None),
        ("空调扇", None),
        ("手机壳", None),
        ("洗衣机罩", None),
        ("", None),
    ],
)
def test_match_category_keeps_its_pre_migration_behaviour(subject: str, expected: str | None) -> None:
    assert _guobu_categories.match_category(subject, _fact_cards.category_names(_card())) == expected


def test_params_merge_category_over_tier() -> None:
    """A category overrides the tier default; fields it does not override are inherited from the tier."""
    card = _card()

    fridge = _fact_cards.params_of(card, "冰箱")
    assert fridge["tier"] == "家电"
    assert (fridge["rate"], fridge["cap"], fridge["price_gate"]) == (0.15, 1500.0, None)
    assert fridge["energy_required"] is True
    assert fridge["category_label"] == "家电以旧换新"  # tier default, not overridden by the category
    assert fridge["gate_label"] == "无"

    computer = _fact_cards.params_of(card, "电脑")
    assert computer["category_label"] == "家电以旧换新（6 类之一）"  # category override
    assert computer["gate_label"] == "无（电脑等家电无 6000 元上限）"  # category override
    assert computer["source"] == "发改环资〔2025〕1745号 / 商办流通函〔2025〕469号"  # category override

    assert _fact_cards.params_of(card, "手表")["display"] == "智能手表手环"  # the category's own display name
    # Without display, the category name itself is used, not the tier name
    assert _fact_cards.params_of(card, "冰箱")["display"] == "冰箱"


async def test_policy_query_output_is_unchanged() -> None:
    """Pin the pre-migration output field by field."""
    payload = json.loads(await policy_query.policy_query(subject="电脑", region="江苏"))

    assert payload["ok"] is True
    assert payload["query"] == {"subject": "电脑", "region": "江苏"}
    # The scope label states only verifiable facts (no end date from the state, plus this card's review deadline)
    # and must not derive an "implementation period ends 12-31", or answers would claim a nationwide 12-31 close.
    assert payload["policy"] == {
        "年份": "2026",
        "口径标签": "2026 现行（国家文件正文未写截止日；本卡参数的复核期限至 2026-12-31，非政策截止日）",
        "品类": "家电以旧换新（6 类之一）",
        "补贴比例": "15%",
        "单件上限": "1500 元",
        "能效要求": "1 级能效/水效",
        "价格门槛": "无（电脑等家电无 6000 元上限）",
        "件数": "每人每类 1 件",
        "来源": "发改环资〔2025〕1745号 / 商办流通函〔2025〕469号",
        "印发/实施": "2025-12 印发、2026-01-01 实施",
        "2025旧口径": {
            "家电品类数": "12 类",
            "家电能效": "1 级 20% / 2 级 15%",
            "家电单件上限": "2000 元",
            "数码品类": "手机/平板/智能手表手环（3 类）",
        },
        "适用范围": "全国",
        "地方细则": (
            "本卡只收录全国口径，没有收录江苏的地方细则。江苏是否另有规定、补多少都未知，需按江苏商务厅当期公告核实"
        ),
    }
    assert payload["fact_card_version"] == "guobu-v1.0"
    assert payload["verified_at"] == "2026-08-18"
    assert payload["expires_at"] == "2026-12-31"
    assert "2026-12-31" in payload["note"]


async def test_policy_query_rejects_accessory_words() -> None:
    payload = json.loads(await policy_query.policy_query(subject="电视柜"))
    assert payload["ok"] is False
    assert payload["suggest_search"] is True
    assert "电视柜" in payload["reason"]
    assert payload["quota_label"] == "2026 现行"


async def test_subsidy_calc_output_is_unchanged() -> None:
    """Home-appliance positive case: settlement price 5999, grade-1 efficiency, Jiangsu."""
    payload = json.loads(
        await subsidy_calc.subsidy_calc(
            price=5999, price_basis="结算价", category="笔记本", energy_level="1级能效", region="江苏"
        )
    )

    assert payload["ok"] is True
    assert payload["category"] == "家电（以旧换新类）"
    assert payload["kind"] == "电脑"
    assert payload["结算价"] == 5999.0
    assert payload["补贴比例"] == "15%"
    assert payload["单件上限"] == 1500.0
    assert payload["补贴"] == 899.85
    assert payload["到手价"] == 5099.15
    assert payload["公式"] == "补贴 = min(结算价 × 15%, 上限 1500.0) = min(5999.0 × 0.15, 1500.0) = 899.85"
    assert payload["region"] == "江苏"
    assert payload["口径标签"] == "2026 现行（政策参数非实时，以下单结算页为准）"
    assert "每人每类限 1 件" in payload["assumption"]


async def test_subsidy_calc_energy_gate_blocks_missing_and_bogus_levels() -> None:
    missing = json.loads(await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="冰箱"))
    assert missing["ok"] is False
    assert missing["need_energy_level"] is True
    assert missing["subsidy"] == 0

    bogus = json.loads(
        await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="冰箱", energy_level="1.5匹")
    )
    assert bogus["ok"] is False
    assert "1.5匹" in bogus["reason"]  # `1.5 匹` is a size spec, not an efficiency grade


async def test_subsidy_calc_does_not_require_energy_for_digital() -> None:
    payload = json.loads(await subsidy_calc.subsidy_calc(price=4000, price_basis="结算价", category="手机"))
    assert payload["ok"] is True
    assert payload["kind"] == "手机"
    assert payload["单件上限"] == 500.0
    assert payload["补贴"] == 500.0  # min(600, 500) hits the cap


async def test_subsidy_calc_price_gate_only_applies_where_the_card_says_so() -> None:
    """Digital products over 6000 are blocked; home appliances have no threshold and are computed at the same price."""
    digital = json.loads(await subsidy_calc.subsidy_calc(price=6100, price_basis="结算价", category="手机"))
    assert digital["ok"] is False
    assert "不得断言" in digital["reason"]

    home = json.loads(
        await subsidy_calc.subsidy_calc(price=6100, price_basis="结算价", category="冰箱", energy_level="一级")
    )
    assert home["ok"] is True
    assert home["补贴"] == 915.0  # min(6100 x 0.15, 1500)


# --------------------------------------------------------------------------- #
# Single source
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("py_name", TOOL_SOURCES)
def test_tool_sources_hold_no_policy_literals(py_name: str) -> None:
    """Neither tool's code may contain the rate / cap / threshold numbers or display strings again.

    Docstrings are excluded: a version note such as "v1.2: over-threshold local subsidy hint" records history and
    holds no parameter. Only constants in code are scanned.
    """
    numbers, strings = _code_literals(py_name)
    leaked_numbers = sorted(numbers & BANNED_NUMBERS)
    leaked_strings = sorted(strings & BANNED_STRINGS)
    assert not leaked_numbers, f"{py_name} 里残留政策数字: {leaked_numbers}"
    assert not leaked_strings, f"{py_name} 里残留政策展示串: {leaked_strings}"


@pytest.mark.parametrize("py_name", TOOL_SOURCES)
def test_tool_sources_hold_no_category_enumeration(py_name: str) -> None:
    """The category list must not be enumerated again in the tools; it belongs to the card.

    This catches the pre-migration ``is_home`` / ``is_digital`` style of listing categories in tuples.
    """
    source = (TOOLS_DIR / py_name).read_text(encoding="utf-8")
    assert '"冰箱", "洗衣机"' not in source, f"{py_name} 又枚举了家电 6 类"
    assert '"手机", "平板"' not in source, f"{py_name} 又枚举了数码 4 类"


async def test_editing_the_card_moves_both_tools_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Changing one cap in the card must change both tools together.

    This is the only empirical check of the single source: scanning literals cannot catch a copy that happens to be
    identical, and here both tools read the same edited card.

    ``cap`` drives the money (machine value) and ``cap_label`` only the display; changing both shows the tools read
    the same card rather than two copies that happen to agree.
    """
    card = _card()
    card["tiers"]["家电"]["cap"] = 777.0
    card["tiers"]["家电"]["cap_label"] = "777 元"
    edited = tmp_path / "fact-cards"
    edited.mkdir()
    (edited / "guobu-2026.yaml").write_text(yaml.safe_dump(card, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(_fact_cards, "_roots", lambda: [tmp_path])

    calc = json.loads(
        await subsidy_calc.subsidy_calc(price=6000, price_basis="结算价", category="冰箱", energy_level="1级")
    )
    assert calc["单件上限"] == 777.0
    assert calc["补贴"] == 777.0  # min(900, 777): hits the edited cap

    query = json.loads(await policy_query.policy_query(subject="冰箱"))
    assert query["policy"]["单件上限"] == "777 元"

    # Other tiers were not broken by the edit
    digital = json.loads(await subsidy_calc.subsidy_calc(price=4000, price_basis="结算价", category="手机"))
    assert digital["单件上限"] == 500.0


async def test_loading_a_missing_card_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing card must raise, not silently fall back to "no policy parameters"; that would be a calm wrong
    answer."""
    monkeypatch.setattr(_fact_cards, "_roots", lambda: [tmp_path])
    with pytest.raises(FileNotFoundError):
        await _fact_cards.load_card("guobu-2026")
