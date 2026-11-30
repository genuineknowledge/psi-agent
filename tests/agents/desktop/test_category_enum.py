"""Regression criteria for the category enum (full enum plus scenario subsets).

The table answers three questions:

1. Is it a valid category? (``resolve``) An unknown name must be reported as unknown, never guessed: a guessed
   category means a guessed tier, i.e. money computed with another policy's parameters.
2. Does this scenario accept it? (``scenario_ids``) The 10 national-subsidy categories must equal the fact card
   entry by entry, since the card is the only source of parameters.
3. Which tier is it in this scenario? (``tier_of``) Tiers live only in scenario subsets and the full enum has
   none: 电脑 is a home appliance under the national subsidy but a digital product in common usage
   (``test_computer_is_priced_as_a_home_appliance_in_guobu``).

A second group covers switching the runtime source: ``subsidy_calc`` / ``policy_query`` / ``saving_calc`` used to
read a hard-coded ``ALIASES`` (10 entries) in ``_guobu_categories`` and now read this table. That is internal
cleanup, not a behavior change, so two things are pinned:

1. Per-word results recorded before the switch (``PRE_SWITCH_MATCHES``) must stay identical; ``None`` is a result.
2. Editing the data file must change the answer of ``match_category``; equal results before and after cannot
   catch code that still reads the old copy.

The sibling ``conftest.py`` puts the tools directory on ``sys.path``, so tool modules are imported by bare name;
ty does not see that insertion and resolves by package path, as in ``test_guobu_fact_card.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from agents.desktop.tools import _category_enum, _fact_cards, _guobu_categories, subsidy_calc
else:
    import _category_enum
    import _fact_cards
    import _guobu_categories
    import subsidy_calc

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKSPACE_ROOT = REPO_ROOT / "agents" / "desktop"
ENUM_PATH = WORKSPACE_ROOT / "sources" / "category-enum.yaml"
CARD_PATH = WORKSPACE_ROOT / "fact-cards" / "guobu-2026.yaml"

#: These two names are literals in the data file and in ``_guobu_categories``, not display text.
GUBOU = "guobu"
LOCAL_VOUCHER = "local_voucher"

#: The only cross-id suffix match, and intended: 平板电脑 resolves to 平板, not 电脑.
#: Any other pair means aliases collide; see test_only_the_documented_suffix_...
DOCUMENTED_CROSS_ID_SUFFIXES = {("电脑", "平板")}


def _enum_file() -> dict[str, Any]:
    data = yaml.safe_load(ENUM_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _card() -> dict[str, Any]:
    data = yaml.safe_load(CARD_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


async def _enum() -> dict[str, Any]:
    return await _category_enum.load_enum()


def _duplicate_keys(node: Any, where: str = "") -> list[str]:
    """Find duplicate keys in the raw YAML.

    ``yaml.safe_load`` silently keeps the last duplicate, so ``len(set(ids)) == len(ids)`` is always true. A second
    ``电脑:`` would swallow a category without a trace, so scan the node tree.
    """
    found: list[str] = []
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            key = str(key_node.value)
            if key in seen:
                found.append(f"{where}.{key}")
            seen.add(key)
            found.extend(_duplicate_keys(value_node, f"{where}.{key}"))
    elif isinstance(node, yaml.SequenceNode):
        for index, value_node in enumerate(node.value):
            found.extend(_duplicate_keys(value_node, f"{where}[{index}]"))
    return found


def _guobu_ids() -> tuple[str, ...]:
    return tuple(_card()["categories"])


# --------------------------------------------------------------------------- #
# The data file itself
# --------------------------------------------------------------------------- #


def test_file_has_no_duplicate_keys() -> None:
    """No duplicate keys anywhere; YAML silently drops duplicate ids, the hardest way to lose a category."""
    node = yaml.compose(ENUM_PATH.read_text(encoding="utf-8"))
    assert _duplicate_keys(node) == []


def test_enum_loads_and_declares_its_own_freshness() -> None:
    """Provenance and date must travel with the values (same expectation as voucher-sources.yaml)."""
    enum = _enum_file()
    assert enum.get("version")
    assert enum.get("verified_at")


async def test_canonical_ids_are_unique_and_complete() -> None:
    """Full-enum ids are unique; each has a display name, a valid kind, and a non-empty alias list."""
    enum = await _enum()
    ids = _category_enum.canonical_ids(enum)
    assert len(ids) == len(set(ids))
    assert ids, "总枚举不能是空的"
    for category_id in ids:
        assert _category_enum.display_of(enum, category_id).strip()
        assert _category_enum.kind_of(enum, category_id) in _category_enum.KINDS
        aliases = _category_enum.aliases_of(enum, category_id)
        assert category_id in aliases, f"{category_id} 的别名表里必须含它自己"


async def test_master_enum_carries_no_tier_at_all() -> None:
    """The full enum must have no tier at all.

    A tier there means tiers moved back into the flat table, which has one slot: 电脑 is a home appliance under the
    national subsidy and a digital product in common usage (``test_computer_is_priced_as_a_home_appliance_in_guobu``).
    """
    enum = await _enum()
    for category_id in _category_enum.canonical_ids(enum):
        entry = _category_enum.entry_of(enum, category_id)
        assert "tier" not in entry, f"总枚举的 {category_id} 不该带档位"
        assert "tiers" not in entry


#: Allowed fields per enum entry: the loader reads display / kind / aliases / brands; note is for humans.
ENTRY_FIELDS = frozenset({"display", "kind", "aliases", "brands", "note"})


async def test_master_enum_entries_carry_no_parent_or_group_field() -> None:
    """The full enum is flat: entries hold only loader fields, with no parent / group style fields.

    A parent can be a single edge, but one id belongs differently per scenario (电脑 is a home appliance under the
    national subsidy and a digital product in common usage), so membership lives only in scenario subsets.
    """
    enum = await _enum()
    for category_id in _category_enum.canonical_ids(enum):
        extra = set(_category_enum.entry_of(enum, category_id)) - ENTRY_FIELDS
        assert not extra, f"总枚举的 {category_id} 多了字段 {sorted(extra)}"


# --------------------------------------------------------------------------- #
# alias -> canonical id
# --------------------------------------------------------------------------- #


async def test_an_alias_points_at_exactly_one_id() -> None:
    """One alias must not point at two ids; the result would depend on iteration order and silently switch
    parameters."""
    enum = await _enum()
    assert _category_enum.alias_conflicts(enum) == {}


async def test_no_alias_shadows_another_id() -> None:
    """An alias must not capture another canonical id's literal.

    ``空调`` may alias ``空调`` but not ``家电``; otherwise the same word has two answers in two tables.
    """
    enum = await _enum()
    ids = set(_category_enum.canonical_ids(enum))
    for category_id in _category_enum.canonical_ids(enum):
        for alias in _category_enum.aliases_of(enum, category_id):
            if alias in ids:
                assert alias == category_id, f"别名 {alias!r} 指向了 {category_id!r}, 但它本身是另一个 id"


async def test_only_the_documented_cross_id_suffixes_exist() -> None:
    """Only one cross-id suffix match is allowed: 电脑 inside 平板电脑.

    That is the existing national-subsidy meaning (a tablet is not a computer) and the reason ``match_category``
    takes the longest match. Any other pair means a short word leaked into the aliases, which would also pull in
    unrelated phrases such as 说明书 and 自行车.
    """
    enum = await _enum()
    pairs: set[tuple[str, str]] = set()
    index = _category_enum.alias_index(enum)
    for alias, owner in index.items():
        for other_alias, other_owner in index.items():
            if other_alias != alias and other_alias.endswith(alias) and other_owner != owner:
                pairs.add((alias, other_owner))
    assert pairs == DOCUMENTED_CROSS_ID_SUFFIXES


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The 10 national-subsidy categories: ids and common names
        ("电脑", "电脑"),
        ("笔记本", "电脑"),
        ("游戏本", "电脑"),
        ("智能手机", "手机"),
        ("pad", "平板"),
        ("手环", "手表"),
        ("智能眼镜", "眼镜"),
        ("挂机", "空调"),
        ("电冰箱", "冰箱"),
        ("滚筒洗衣机", "洗衣机"),
        ("电视机", "电视"),
        ("燃气热水器", "热水器"),
        # Ontology / local voucher categories
        ("家用电器", "家电"),
        ("超市", "商超"),
        ("购车", "汽车"),
        ("新能源汽车", "汽车"),
        ("教培", "教育"),
        ("适老化改造", "适老"),
        ("成品油", "加油"),
        ("景区", "文旅"),
        ("电影票", "电影"),
        ("购物中心", "百货"),
        ("民宿", "住宿"),
        ("健身卡", "体育"),
        ("买书", "图书"),
        ("药店", "医药"),
        ("养老服务", "养老"),
        ("婴幼儿照护", "托育"),
        ("月嫂", "家政"),
    ],
)
async def test_known_phrasings_resolve(text: str, expected: str) -> None:
    enum = await _enum()
    assert _category_enum.resolve(enum, text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("笔记本电脑", "电脑"),  # matches 笔记本电脑, not 电脑: same id, but the longer match wins
        ("台式电脑", "电脑"),
        ("平板电脑", "平板"),  # the cross-id case: 平板 wins
        ("智能手表手环", "手表"),
        ("平板pad", "平板"),
        ("电热水器", "热水器"),
    ],
)
async def test_longest_match_wins_the_way_the_shipped_matcher_does(text: str, expected: str) -> None:
    """Longest match wins, the same semantics as the shipped ``match_category``."""
    enum = await _enum()
    assert _category_enum.resolve(enum, text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "电视柜",
        "空调扇",
        "手机壳",
        "洗衣机罩",
        "说明书",  # if 书 were an alias, this would be misread as a book
        "证书",
        "自行车",  # if 车 were an alias, this would be misread as a car
        "玩具车",
        "数据线",
        "耳机",
        "宽带",
        "",
    ],
)
async def test_unknown_phrasings_are_reported_not_guessed(text: str) -> None:
    """Unknown names are reported as unknown; the nearest id is never returned."""
    enum = await _enum()
    assert _category_enum.resolve(enum, text) is None

    detail = _category_enum.resolve_in_detail(enum, text, GUBOU)
    assert detail["ok"] is False
    assert detail["reason"] in {"unknown_category", "empty_input"}
    # No "did you mean X" candidates: guessing a category guesses the tier, and a wrong tier computes wrong money.
    assert "category" not in detail
    assert not [k for k in detail if "suggest" in k or "candidate" in k or "did_you_mean" in k]


async def test_resolve_details_say_which_alias_matched() -> None:
    enum = await _enum()
    detail = _category_enum.resolve_detail(enum, "电冰箱")
    assert detail["ok"] is True
    assert detail["category"] == "冰箱"
    assert detail["matched"] == "电冰箱"
    assert detail["matched_by"] == "alias"

    literal = _category_enum.resolve_detail(enum, "冰箱")
    assert literal["matched_by"] == "id"


# --------------------------------------------------------------------------- #
# Scenario subset: national subsidy
# --------------------------------------------------------------------------- #


async def test_guobu_subset_is_exactly_the_fact_card_categories() -> None:
    """The national-subsidy ids must equal the fact card's categories entry by entry.

    This is the seam of the split "category list on the card, scope in the enum": adding a category on one side only
    fails here instead of at runtime.
    """
    enum = await _enum()
    subset = _category_enum.scenario_ids(enum, GUBOU)
    assert set(subset) == set(_guobu_ids())
    assert len(subset) == 10


async def test_guobu_is_six_home_appliances_plus_four_digital() -> None:
    """All 10 national-subsidy categories are present, split 6 + 4 as the subsidy does."""
    enum = await _enum()
    home = {c for c in _category_enum.scenario_ids(enum, GUBOU) if _category_enum.tier_of(enum, GUBOU, c) == "家电"}
    digital = {c for c in _category_enum.scenario_ids(enum, GUBOU) if _category_enum.tier_of(enum, GUBOU, c) == "数码"}
    assert home == {"空调", "冰箱", "洗衣机", "电视", "热水器", "电脑"}
    assert digital == {"手机", "平板", "手表", "眼镜"}
    assert home | digital == set(_category_enum.scenario_ids(enum, GUBOU))
    assert not home & digital


async def test_guobu_tier_per_category_matches_the_fact_card() -> None:
    """Tiers exist only in scenario subsets and must match the fact card."""
    enum = await _enum()
    card = _card()
    for category_id in _category_enum.scenario_ids(enum, GUBOU):
        assert _category_enum.tier_of(enum, GUBOU, category_id) == card["categories"][category_id]["tier"]


def _guobu_aliases() -> tuple[str, ...]:
    """All aliases (including the id itself) of the 10 national-subsidy ids, taken from the enum."""
    enum = _enum_file()
    return tuple(
        dict.fromkeys(alias for category_id in _guobu_ids() for alias in _category_enum.aliases_of(enum, category_id))
    )


#: The only intended changes are iPad / iPhone 17 / MacBook Pro: they are recognised after
#: case-insensitivity and brand prefixes.
#: Per-word results recorded before the runtime source switch, by the shipped
#: ``_guobu_categories.match_category`` (with the hard-coded ``ALIASES``) on the card's 10 categories,
#: not derived from the new implementation.
PRE_SWITCH_MATCHES: dict[str, str | None] = {
    "": None,
    "   ": None,
    " 冰箱 ": "冰箱",
    "MacBook Pro": "电脑",
    "iPad": "平板",
    "iPhone 17": "手机",
    "ipad": "平板",
    "pad": "平板",
    "一体机": "电脑",
    "冰箱": "冰箱",
    "冰箱 ": "冰箱",
    "医药": None,
    "台式机": "电脑",
    "台式电脑": "电脑",
    "商超": None,
    "图书": None,
    "家政": None,
    "家电": None,
    "宽带": None,
    "平板": "平板",
    "平板pad": "平板",
    "平板电脑": "平板",
    "手机": "手机",
    "手机壳": None,
    "手环": "手表",
    "手表": "手表",
    "挂机": "空调",
    "教育": None,
    "数据线": None,
    "智能手机": "手机",
    "智能手环": "手表",
    "智能手表": "手表",
    "智能手表手环": "手表",
    "智能电视": "电视",
    "智能眼镜": "眼镜",
    "柜机": "空调",
    "汽车": None,
    "洗衣机": "洗衣机",
    "洗衣机罩": None,
    "游戏本": "电脑",
    "滚筒洗衣机": "洗衣机",
    "热水器": "热水器",
    "燃气热水器": "热水器",
    "玩具车": None,
    "电冰箱": "冰箱",
    "电热水器": "热水器",
    "电脑": "电脑",
    "电视": "电视",
    "电视机": "电视",
    "电视柜": None,
    "眼镜": "眼镜",
    "空调": "空调",
    "空调扇": None,
    "空调机": "空调",
    "笔记本": "电脑",
    "笔记本电脑": "电脑",
    "耳机": None,
    "自行车": None,
    "证书": None,
    "说明书": None,
    "适老": None,
    "餐饮": None,
}


@pytest.mark.parametrize(("text", "expected"), sorted(PRE_SWITCH_MATCHES.items()))
def test_the_shipped_matcher_still_answers_exactly_as_before_the_switch(text: str, expected: str | None) -> None:
    """Core criterion: switching the value source is cleanup, not a behavior change.

    ``match_category`` now holds no aliases and reads ``sources/category-enum.yaml`` through
    ``_category_enum.match_among``. Every pre-switch word is pinned, including unrecognised ones: ``None`` is the
    most important answer, since a wrong category brings a wrong tier.
    """
    assert _guobu_categories.match_category(text, _fact_cards.category_names(_card())) == expected


def test_guobu_categories_holds_no_second_alias_table() -> None:
    """The alias table lives only in the enum; the hard-coded copy in ``_guobu_categories`` must be gone.

    A leftover copy would be data the runtime ignores but the tests watch, so the two could disagree unnoticed.
    """
    assert not hasattr(_guobu_categories, "ALIASES")


@pytest.mark.parametrize("alias", _guobu_aliases())
async def test_resolve_agrees_with_the_shipped_matcher_on_every_guobu_alias(alias: str) -> None:
    """The same word must resolve to the same id in both normalisations; with two coexisting, the result depends
    on which is called first."""
    enum = await _enum()
    shipped = _guobu_categories.match_category(alias, _fact_cards.category_names(_card()))
    assert shipped is not None
    assert _category_enum.resolve(enum, alias) == shipped


@pytest.mark.parametrize(
    ("text", "candidates", "expected"),
    [
        # With only 电脑 as candidate, 平板电脑 ends with 电脑 -> computer, as before the switch.
        # Normalising against the full table first would give 平板 (longest match), which is not a candidate -> None.
        # The difference shows only when the candidates are not the full table, and saving_calc's card is a parameter.
        ("平板电脑", ("电脑",), "电脑"),
        ("平板电脑", ("平板",), "平板"),
        ("平板电脑", ("电脑", "平板"), "平板"),
        ("笔记本电脑", ("电脑", "平板"), "电脑"),
        ("电热水器", ("热水器",), "热水器"),
        ("智能手表手环", ("手表",), "手表"),
        # An id the enum lacks matches by its own name only, as before the switch (the old table also matched such
        # categories by name); no alias was dropped.
        ("空气炸锅", ("空气炸锅",), "空气炸锅"),
        ("炸锅", ("空气炸锅",), None),
        # An id the enum has but the old alias table lacks (the 17 beyond the 10 national-subsidy ones) now gets the
        # enum's aliases. This is the only input class whose result changes, only toward more matches, and it is
        # unreachable today: the only fact card registers exactly the old 10.
        ("乘用车", ("汽车",), "汽车"),
        ("书籍", ("图书",), "图书"),
    ],
)
def test_candidates_gate_the_answer_instead_of_filtering_a_global_match(
    text: str, candidates: tuple[str, ...], expected: str | None
) -> None:
    """The candidate set is the range of normalisation, not a filter over full-table results.

    The two differ only when the candidates are not the full table, and ``saving_calc``'s ``card`` is a parameter,
    so keep this pinned and do not change it to "normalise against the full table, then filter".
    """
    assert _guobu_categories.match_category(text, candidates) == expected


def test_editing_the_enum_moves_the_shipped_matcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Empirical check of the source switch: editing the data file must change the ``match_category`` answer.

    Equal results before and after cannot catch code that still reads the old copy (compare "editing the card moves
    both tools" in ``test_guobu_fact_card.py``).
    """
    names = ("空气炸锅", *_fact_cards.category_names(_card()))
    assert (
        _guobu_categories.match_category("炸锅", names) is None
    )  # the table has no such category, so it is unrecognised

    enum = _enum_file()
    enum["categories"]["空气炸锅"] = {"display": "空气炸锅", "kind": "实物", "aliases": ["空气炸锅", "炸锅"]}
    edited = tmp_path / "sources"
    edited.mkdir()
    (edited / "category-enum.yaml").write_text(yaml.safe_dump(enum, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(_category_enum, "_roots", lambda: [tmp_path])

    assert _guobu_categories.match_category("炸锅", names) == "空气炸锅"
    # Recognised, but the card does not register it -> still no value: the candidate set decides, aliases do not
    # override
    assert _guobu_categories.match_category("炸锅", _fact_cards.category_names(_card())) is None


async def test_editing_the_enum_moves_the_shipped_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same line, end to end: editing the data file changes the answer of the live ``subsidy_calc``.

    The previous test shows ``match_category`` reads the enum; this one shows the whole chain
    (tool -> match_category -> enum) is on this table, which is the point of the change.

    The probe is 电冰柜, not something like 电冰箱: the latter ends with the category name 冰箱 and matches anyway,
    so it would stay green whether or not the alias exists.
    """
    before = json.loads(
        await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="电冰柜", energy_level="一级")
    )
    assert before["ok"] is False
    assert before["suggest_search"] is True  # before the table edit: unrecognised, asks for an official-source search

    enum = _enum_file()
    enum["categories"]["冰箱"]["aliases"] = ["冰箱", "电冰箱", "电冰柜"]
    edited = tmp_path / "sources"
    edited.mkdir()
    (edited / "category-enum.yaml").write_text(yaml.safe_dump(enum, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(_category_enum, "_roots", lambda: [tmp_path])

    after = json.loads(
        await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="电冰柜", energy_level="一级")
    )
    assert after["ok"] is True
    assert after["kind"] == "冰箱"
    assert after["补贴"] == 450.0  # uses the refrigerator parameters (15% / 1500)


async def test_both_normalizers_treat_case_the_same_way() -> None:
    """Matching rule: equal or ends with an alias, longest match wins; both normalisations must treat case the same.

    The last point pins agreement, not a bug: today ``match_category`` is case-sensitive (``iPad`` is unrecognised, a
    known defect), so this must match it; casefolding on one side only would normalise the same word differently on
    the two paths. It keeps holding when both are fixed, since it compares the two with each other. Longest match is
    pinned by ``test_longest_match_wins_the_way_the_shipped_matcher_does``.
    """
    enum = await _enum()
    names = _fact_cards.category_names(_card())
    probes = {"iPad", "iPhone 17", "MacBook Pro", "冰箱 "}
    for alias in _guobu_aliases():
        probes |= {alias, alias.upper(), alias.title()}
    # At least some probes must really change case, or this only compares the original words.
    assert {p for p in probes if p.lower() != p}
    for probe in sorted(probes):
        assert _category_enum.resolve(enum, probe) == _guobu_categories.match_category(probe, names), probe


# --------------------------------------------------------------------------- #
# Scenario subset: local consumer vouchers
# --------------------------------------------------------------------------- #


async def test_local_voucher_subset_is_exactly_its_evidence() -> None:
    """The subset is the categories with count evidence plus the others seen; it must not be a third hand-copied
    list."""
    enum = await _enum()
    block = _enum_file()["scenarios"][LOCAL_VOUCHER]
    subset = set(_category_enum.scenario_ids(enum, LOCAL_VOUCHER))
    assert subset == set(block["observed_counts"]) | set(block["seen_elsewhere"])
    assert subset == {
        "汽车",
        "餐饮",
        "加油",
        "文旅",
        "电影",
        "百货",
        "家电",
        "商超",
        "住宿",
        "体育",
        "图书",
        "医药",
        "养老",
        "托育",
        "家政",
    }


async def test_local_voucher_subset_has_no_tiers() -> None:
    """Local vouchers have no tiers like the national subsidy; a tier would invent policy parameters."""
    enum = await _enum()
    for category_id in _category_enum.scenario_ids(enum, LOCAL_VOUCHER):
        assert _category_enum.tier_of(enum, LOCAL_VOUCHER, category_id) is None


async def test_every_scenario_member_is_a_master_enum_id() -> None:
    """A subset may only pick from the full enum and cannot stand alone."""
    enum = await _enum()
    ids = set(_category_enum.canonical_ids(enum))
    for scenario in (GUBOU, LOCAL_VOUCHER):
        assert set(_category_enum.scenario_ids(enum, scenario)) <= ids


# --------------------------------------------------------------------------- #
# Scope: flat table plus scenario subsets; 电脑 is a home appliance under the national subsidy
# --------------------------------------------------------------------------- #


async def test_scenario_subsets_are_independent_slices_of_a_flat_enum() -> None:
    """The national subsidy and local vouchers each recognise their own categories and neither contains the other,
    so the full enum is flat and each scenario is a subset.

    A tree would need a parent for categories such as 汽车 that only local vouchers recognise, and that parent maps to
    no policy parameter. Source: ``categories`` in ``agents/desktop/fact-cards/guobu-2026.yaml`` and
    ``scenarios.local_voucher`` in this table.
    """
    enum = await _enum()
    guobu = set(_category_enum.scenario_ids(enum, GUBOU))
    local = set(_category_enum.scenario_ids(enum, LOCAL_VOUCHER))
    assert guobu - local, "国补子集被地方券子集包含了"
    assert local - guobu, "地方券子集被国补子集包含了"
    assert guobu | local <= set(_category_enum.canonical_ids(enum))


async def test_computer_is_priced_as_a_home_appliance_in_guobu() -> None:
    """电脑 is a home appliance under the national subsidy (15%, cap 1500, grade-1 efficiency), not a digital
    product (cap 500, settlement price <= 6000).

    The policy lists computers in the home-appliance trade-in tier, so ``categories.电脑.tier`` in the card decides.
    The same 8000 laptop gets 1200 as an appliance and 0 as a digital product over the 6000 threshold.
    Source: ``categories.电脑`` and ``tiers`` in ``agents/desktop/fact-cards/guobu-2026.yaml``.
    """
    enum = await _enum()
    assert _category_enum.tier_of(enum, GUBOU, "电脑") == "家电"

    laptop = json.loads(
        await subsidy_calc.subsidy_calc(price=8000, price_basis="结算价", category="笔记本", energy_level="1级")
    )
    assert laptop["ok"] is True
    assert laptop["kind"] == "电脑"
    assert laptop["补贴"] == 1200.0

    # A digital category at the same price uses another tier: over the 6000 threshold, no subsidy. The control shows
    # the tier is what matters. It must be recognised as over-threshold, not as unknown: unknown carries
    # suggest_search and has a different reason.
    notes = _card()["notes"]
    phone = json.loads(
        await subsidy_calc.subsidy_calc(price=8000, price_basis="结算价", category="手机", energy_level="1级")
    )
    assert phone["ok"] is False
    assert phone["subsidy"] == 0
    assert "suggest_search" not in phone
    assert phone["reason"] == notes["over_gate_tpl"].format(price=8000.0, hint=notes["over_gate_hint"])


async def test_coarse_home_appliance_is_legal_but_not_a_guobu_category() -> None:
    """家电 is a valid category (local vouchers use it) but the national subsidy does not recognise it; the two
    kinds of "no" must be reported separately.

    Folding it into any of the 6 categories picks a tier for the user without evidence, such as applying an air
    conditioner's efficiency gate and cap to a washing machine.
    """
    enum = await _enum()
    assert _category_enum.resolve(enum, "家电") == "家电"
    assert "家电" not in _category_enum.scenario_ids(enum, GUBOU)
    assert "家电" in _category_enum.scenario_ids(enum, LOCAL_VOUCHER)

    detail = _category_enum.resolve_in_detail(enum, "家电", GUBOU)
    assert detail["ok"] is False
    assert detail["reason"] == "not_in_scenario"  # distinct from entirely unrecognised
    assert detail["category"] == "家电"  # but it is recognised as this category
    assert _category_enum.resolve_in(enum, "家电", GUBOU) is None

    # The tool side likewise does not pick a tier for the user; it reports unknown and asks to search.
    calc = json.loads(
        await subsidy_calc.subsidy_calc(price=3000, price_basis="结算价", category="家电", energy_level="1级")
    )
    assert calc["ok"] is False
    assert calc["subsidy"] == 0
    assert calc["suggest_search"] is True
    assert "kind" not in calc


async def test_a_legal_category_with_no_scenario_is_still_legal() -> None:
    """教育 and 适老: the full enum knows them but no voucher was seen; they stay in the full enum and in no
    scenario subset.

    Putting them in the local-voucher subset would claim a voucher source without evidence (not finding one does not
    mean none exists, and the reverse holds too). Only these two are in this state; a third needs a reason.
    """
    enum = await _enum()
    assert _category_enum.resolve(enum, "教育") == "教育"
    assert _category_enum.resolve(enum, "适老") == "适老"
    unclaimed = [c for c in _category_enum.canonical_ids(enum) if not _category_enum.scenarios_of(enum, c)]
    assert set(unclaimed) == {"教育", "适老"}


# --------------------------------------------------------------------------- #
# The loader itself
# --------------------------------------------------------------------------- #


def test_enum_root_is_the_pack_that_defines_the_tool() -> None:
    """The data root must be the package that defines this module, not the first one on ``sys.path``.

    If another tools dir on ``sys.path`` also ships ``_runtime_paths.py``, bare-name imports resolve to whichever
    comes first, so ``agent_dir()`` could point at the wrong package.
    """
    assert _category_enum._roots() == [WORKSPACE_ROOT]
    assert ENUM_PATH.is_file()


async def test_loading_a_missing_enum_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing table must raise, not silently fall back to recognising no category; that failure would surface
    as a calm "this category is not in the national subsidy"."""
    monkeypatch.setattr(_category_enum, "_roots", lambda: [tmp_path])
    with pytest.raises(FileNotFoundError):
        await _category_enum.load_enum()


async def test_editing_the_file_moves_the_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Editing the data file changes behavior without a restart; the cache is invalidated by ``(mtime_ns, size)``."""
    enum = _enum_file()
    enum["categories"]["空气炸锅"] = {
        "display": "空气炸锅",
        "kind": "实物",
        "aliases": ["空气炸锅", "炸锅"],
    }
    enum["scenarios"][LOCAL_VOUCHER]["categories"]["空气炸锅"] = {}
    edited = tmp_path / "sources"
    edited.mkdir()
    (edited / "category-enum.yaml").write_text(yaml.safe_dump(enum, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(_category_enum, "_roots", lambda: [tmp_path])

    loaded = await _category_enum.load_enum()
    assert _category_enum.resolve(loaded, "炸锅") == "空气炸锅"
    assert "空气炸锅" in _category_enum.scenario_ids(loaded, LOCAL_VOUCHER)
    assert "空气炸锅" not in _category_enum.scenario_ids(loaded, GUBOU)


async def test_editing_the_file_in_place_moves_both_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sync and async entry points both invalidate on ``(mtime_ns, size)`` and share one cache.

    Complements the previous test, which swaps the path (a tmp root) and never reaches invalidation; this one edits
    the same file in place. An extra id always grows the file, so size changes regardless of mtime resolution and
    the check is deterministic on filesystems with coarse mtime.

    The sync entry is what runs at runtime (``match_category``); if it never expired, edits would be ignored by the
    tool and only the editor would notice.
    """
    sources = tmp_path / "sources"
    sources.mkdir()
    path = sources / "category-enum.yaml"
    path.write_text(yaml.safe_dump(_enum_file(), allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(_category_enum, "_roots", lambda: [tmp_path])

    names = ("空气炸锅", *_fact_cards.category_names(_card()))
    assert _guobu_categories.match_category("炸锅", names) is None  # the first version of the table does not have it
    assert _category_enum.resolve(await _category_enum.load_enum(), "炸锅") is None

    edited = _enum_file()
    edited["categories"]["空气炸锅"] = {"display": "空气炸锅", "kind": "实物", "aliases": ["空气炸锅", "炸锅"]}
    path.write_text(yaml.safe_dump(edited, allow_unicode=True), encoding="utf-8")

    assert _guobu_categories.match_category("炸锅", names) == "空气炸锅"  # the sync entry picked up the change
    # The async entry reads the same table, not its own cached copy
    assert _category_enum.resolve(await _category_enum.load_enum(), "炸锅") == "空气炸锅"
