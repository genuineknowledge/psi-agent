"""Category enum loader: the single entry point for the master enum and its scenario subsets.

Data lives in ``<agent>/sources/category-enum.yaml``. No other place may keep a second category list.

This module does three things and nothing else:

1. Alias to canonical id (``resolve``): normalize user wording into an enum id.
2. Scenario subsets (``scenario_ids`` / ``tier_of``): which ids a scenario recognizes and the tier of each in
   that scenario. Tiers are not in the master enum; see ``scenarios.guobu.categories.电脑.tier`` in the data file
   and the test ``test_computer_is_priced_as_a_home_appliance_in_guobu``.
3. Explicit "unknown" (``resolve_detail``): returns a structure with ``reason`` and never the nearest id.
   Guessing a category would apply another category's policy parameters to the money calculation.

``subsidy_calc`` / ``policy_query`` / ``saving_calc`` read aliases from this table through
``_guobu_categories.match_category``, which only delegates here. See ``test_category_enum.py``.

Pitfalls:

- ``match_among`` keeps the original rule (exact match or alias suffix, longest match wins) and the candidate
  set stays the caller's category names. Normalizing against the full table first and then checking membership
  is not equivalent on a restricted subset: with only `电脑` registered, `平板电脑` must resolve to `电脑`,
  whereas the full table gives `平板`, which is not a candidate and yields ``None``.
- ``load_enum_sync`` exists because ``match_category`` is synchronous and its three callers do not await it.
- The cache is invalidated by ``(mtime_ns, size)``, as in ``_fact_cards`` / ``_voucher_sources``. The sync and
  async entries share one cache. The logic is deliberately not factored into a shared helper, so category
  changes cannot touch the other loaders.

All functions here take ``(enum, ...)`` with the table first. ``_guobu_categories.match_category(subject,
categories)`` uses the opposite order; do not copy it.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import anyio
import yaml
from loguru import logger

_SOURCES_DIRNAME = "sources"
_FILE_NAME = "category-enum.yaml"

#: Valid kind labels. Any other value in the data file raises.
KINDS = ("实物", "服务")

# path -> ((mtime_ns, size), enum)
_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _roots() -> list[Path]:
    """Pack root: the package containing this file (see ``_fact_cards._roots``).

    Avoids ``_runtime_paths.agent_dir()``: another pack on ``sys.path`` may define the same module name, and a bare
    import resolves to whichever is first, so the data file could be looked up in the wrong pack.
    """
    return [Path(__file__).resolve().parents[1]]


def _cache_hit(path_str: str, signature: tuple[int, int]) -> dict[str, Any] | None:
    """Return the cached table on a hit, else ``None``. Shared by the sync and async entries."""
    hit = _cache.get(path_str)
    return hit[1] if hit is not None and hit[0] == signature else None


def _remember(path_str: str, signature: tuple[int, int], text: str) -> dict[str, Any]:
    """Validate and cache. Shared by the sync and async entries so validation lives in one place."""
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"品类枚举 {path_str} 顶层必须是 mapping, 实际是 {type(data).__name__}")
    _cache[path_str] = (signature, data)
    logger.debug(f"Category enum loaded: {path_str} ({len(text)} chars)")
    return data


def _not_found(tried: list[str]) -> FileNotFoundError:
    return FileNotFoundError(f"找不到品类枚举 {_FILE_NAME}; 已试: {tried}")


def load_enum_sync() -> dict[str, Any]:
    """Synchronous variant of :func:`load_enum`. Raises ``FileNotFoundError`` when missing.

    Needed because ``_guobu_categories.match_category`` is synchronous and its callers (``subsidy_calc`` /
    ``policy_query`` / ``saving_calc``) do not await it. It shares :func:`load_enum`'s cache, so after the
    first call each call costs one ``stat``.
    """
    tried: list[str] = []
    for root in _roots():
        path = root / _SOURCES_DIRNAME / _FILE_NAME
        path_str = str(path)
        try:
            stat = path.stat()
        except OSError:
            tried.append(path_str)
            continue
        signature = (stat.st_mtime_ns, stat.st_size)
        hit = _cache_hit(path_str, signature)
        if hit is not None:
            return hit
        return _remember(path_str, signature, path.read_text(encoding="utf-8"))
    raise _not_found(tried)


async def load_enum() -> dict[str, Any]:
    """Read the category enum (async entry). Raises ``FileNotFoundError`` when missing."""
    tried: list[str] = []
    for root in _roots():
        path_str = str(root / _SOURCES_DIRNAME / _FILE_NAME)
        try:
            stat = await anyio.Path(path_str).stat()
        except OSError:
            tried.append(path_str)
            continue
        signature = (stat.st_mtime_ns, stat.st_size)
        hit = _cache_hit(path_str, signature)
        if hit is not None:
            return hit
        text = await anyio.Path(path_str).read_text(encoding="utf-8")
        return _remember(path_str, signature, text)
    raise _not_found(tried)


def _categories(enum: dict[str, Any]) -> dict[str, Any]:
    cats = enum.get("categories")
    if not isinstance(cats, dict):
        raise ValueError("品类枚举缺少 categories")
    return cats


def canonical_ids(enum: dict[str, Any]) -> tuple[str, ...]:
    """All canonical ids of the master enum, in data-file order."""
    return tuple(_categories(enum))


def entry_of(enum: dict[str, Any], category_id: str) -> dict[str, Any]:
    """Return one canonical id's entry. Raises ``KeyError`` if it is not in the master enum."""
    entry = _categories(enum).get(category_id)
    if not isinstance(entry, dict):
        raise KeyError(category_id)
    return entry


def display_of(enum: dict[str, Any], category_id: str) -> str:
    """User-facing display name; falls back to the id. A missing field affects wording only."""
    return str(entry_of(enum, category_id).get("display") or category_id)


def kind_of(enum: dict[str, Any], category_id: str) -> str:
    """Kind label (see ``KINDS``). Raises on an invalid value, since that is a data error."""
    kind = str(entry_of(enum, category_id).get("kind") or "")
    if kind not in KINDS:
        raise ValueError(f"品类 {category_id!r} 的 kind 必须是 {KINDS} 之一, 实际是 {kind!r}")
    return kind


def aliases_of(enum: dict[str, Any], category_id: str) -> tuple[str, ...]:
    """Alias list of one id."""
    raw = entry_of(enum, category_id).get("aliases")
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"品类 {category_id!r} 的 aliases 必须是非空列表")
    return tuple(str(x) for x in raw)


def alias_index(enum: dict[str, Any]) -> dict[str, str]:
    """Flat alias to canonical id map. On a conflict the first id wins; conflicts are caught by tests, and
    raising here would make one data typo break the whole table at runtime."""
    index: dict[str, str] = {}
    for category_id in canonical_ids(enum):
        for alias in aliases_of(enum, category_id):
            index.setdefault(alias, category_id)
    return index


def alias_conflicts(enum: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """Map each alias claimed by more than one id to those ids. A given alias must not point to two ids."""
    owners: dict[str, list[str]] = {}
    for category_id in canonical_ids(enum):
        for alias in aliases_of(enum, category_id):
            owners.setdefault(alias, []).append(category_id)
    return {alias: tuple(ids) for alias, ids in owners.items() if len(ids) > 1}


def brands_of(enum: dict[str, Any], category_id: str) -> tuple[str, ...]:
    """Brand prefixes of one id (optional). They match only as brand plus ASCII model, see :func:`_match_in`."""
    try:
        raw = entry_of(enum, category_id).get("brands") or []
    except KeyError:
        return ()
    return tuple(str(x) for x in raw)


def _match_all(enum: dict[str, Any], text: str) -> list[tuple[int, str, str]]:
    """Return all hits as ``(match length, canonical id, matched word)``, see :func:`_match_in`."""
    return _match_in(enum, text, canonical_ids(enum))


def _match_in(enum: dict[str, Any], text: str, ids: Iterable[str]) -> list[tuple[int, str, str]]:
    """Find hits among *ids*. Two case-insensitive rules:

    - Exact match or alias suffix (`电视柜` does not end in `电视`);
    - Starts with a brand from ``brands`` followed only by an ASCII model (`iPhone 17 Pro`). A brand followed
      by Chinese characters does not match, so `iPhone 手机壳` is not recognized.

    The suffix rule can misfire (`说明书` ends in `书`), so such short words stay out of the alias table;
    see the notes on 汽车/图书 in the data file.
    """
    folded = text.casefold()
    if not folded:
        return []
    hits: list[tuple[int, str, str]] = []
    for category_id in ids:
        for alias in _candidates(enum, category_id):
            if folded.endswith(alias.casefold()):
                hits.append((len(alias), category_id, alias))
        for brand in brands_of(enum, category_id):
            rest = folded.removeprefix(brand.casefold())
            if rest != folded and rest.isascii():
                hits.append((len(brand), category_id, brand))
    return hits


def _pick(hits: list[tuple[int, str, str]]) -> tuple[str, str] | None:
    """Pick the longest hit, so `平板电脑` resolves to `平板` rather than `电脑`.

    Ties go to the first in order, which keeps the result deterministic.
    """
    if not hits:
        return None
    best = max(hits, key=lambda h: h[0])
    return best[1], best[2]


def resolve(enum: dict[str, Any], text: str) -> str | None:
    """User wording to canonical id. Returns ``None`` when unrecognized, never the nearest id."""
    picked = _pick(_match_all(enum, (text or "").strip()))
    return picked[0] if picked else None


def _candidates(enum: dict[str, Any], category_id: str) -> tuple[str, ...]:
    """Match words of one candidate id: the id itself plus the aliases registered in this table.

    - A candidate missing from this table matches only by its own name. This does not raise: a fact card may
      register a category the table does not have yet, and a consistency test between the two should catch it.
    - A candidate present here uses the table's aliases, so `match_category("乘用车", ...)` with `汽车` among the
      candidates returns `汽车`. Pinned by ``test_candidates_gate_the_answer_instead_of_filtering_a_global_match``.
    """
    try:
        return (category_id, *aliases_of(enum, category_id))
    except KeyError:
        return (category_id,)


def match_among(enum: dict[str, Any], text: str, candidates: Iterable[str]) -> str | None:
    """Normalize within the given candidate ids. Returns ``None`` when nothing matches.

    *candidates* is the caller's id set (``_fact_cards.category_names()`` for tools). Ids outside it never
    participate, even if valid in the master enum: a category absent from the card has no parameters, so
    resolving to it would only cause a ``KeyError`` later.

    Differs from :func:`resolve` only in the candidate set; both use :func:`_match_in` and :func:`_pick`.
    Candidate order matters: among equal-length hits the first wins.
    """
    picked = _pick(_match_in(enum, (text or "").strip(), candidates))
    return picked[0] if picked else None


def resolve_detail(enum: dict[str, Any], text: str) -> dict[str, Any]:
    """Like :func:`resolve`, but explains the outcome so an unrecognized input is reported explicitly.

    On ``ok=false`` the caller must ask the user or check official sources, never pick an id itself. No
    "did you mean X" suggestion is given: a wrong category implies a wrong tier and a wrong amount.
    """
    subject = (text or "").strip()
    if not subject:
        return {"ok": False, "reason": "empty_input", "input": "", "note": "没给品类, 什么都没法归一。"}
    picked = _pick(_match_all(enum, subject))
    if picked is None:
        return {
            "ok": False,
            "reason": "unknown_category",
            "input": subject,
            "known_count": len(canonical_ids(enum)),
            "known_ids": list(canonical_ids(enum)),
            "note": (
                "这个说法不在总枚举里。**不要猜最近的那个 id** —— 品类猜错会连带档位猜错, "
                "档位错就是算错钱。请追问用户, 或去官方源确认它到底属于哪一类。"
            ),
        }
    category_id, alias = picked
    return {
        "ok": True,
        "category": category_id,
        "input": subject,
        "matched": alias,
        "matched_by": "id" if alias == category_id else "alias",
        "display": display_of(enum, category_id),
        "kind": kind_of(enum, category_id),
        "scenarios": list(scenarios_of(enum, category_id)),
    }


def scenario_ids(enum: dict[str, Any], scenario: str) -> tuple[str, ...]:
    """All ids in a scenario subset, in data-file order. Raises ``KeyError`` for an unknown scenario."""
    scenarios = enum.get("scenarios")
    if not isinstance(scenarios, dict):
        raise ValueError("品类枚举缺少 scenarios")
    block = scenarios.get(scenario)
    if not isinstance(block, dict):
        raise KeyError(scenario)
    cats = block.get("categories")
    if not isinstance(cats, dict):
        raise ValueError(f"场景 {scenario!r} 缺少 categories")
    return tuple(cats)


def tier_of(enum: dict[str, Any], scenario: str, category_id: str) -> str | None:
    """Tier of an id within a scenario; ``None`` if the scenario gives it none or it is not in the subset.

    Tiers live only here, since the same category can have different tiers in different scenarios.
    """
    scenarios = enum.get("scenarios")
    if not isinstance(scenarios, dict):
        raise ValueError("品类枚举缺少 scenarios")
    block = scenarios.get(scenario)
    if not isinstance(block, dict):
        raise KeyError(scenario)
    cats = block.get("categories")
    if not isinstance(cats, dict):
        raise ValueError(f"场景 {scenario!r} 缺少 categories")
    entry = cats.get(category_id)
    if not isinstance(entry, dict):
        return None
    tier = entry.get("tier")
    return str(tier) if tier else None


def scenarios_of(enum: dict[str, Any], category_id: str) -> tuple[str, ...]:
    """Scenario subsets that contain an id. May be empty: a valid category no scenario claims yet."""
    scenarios = enum.get("scenarios")
    if not isinstance(scenarios, dict):
        raise ValueError("品类枚举缺少 scenarios")
    return tuple(name for name in scenarios if category_id in scenario_ids(enum, str(name)))


def resolve_in(enum: dict[str, Any], text: str, scenario: str) -> str | None:
    """Normalize within a scenario. Returns ``None`` if unrecognized or if the scenario does not accept the id.

    :func:`resolve_in_detail` tells the two apart: the first needs "which category do you mean", the second
    "which specific item" (for example the subsidy side receiving `家电`).
    """
    detail = resolve_in_detail(enum, text, scenario)
    return str(detail["category"]) if detail.get("ok") else None


def resolve_in_detail(enum: dict[str, Any], text: str, scenario: str) -> dict[str, Any]:
    """Like :func:`resolve_in`, but reports the two failures separately.

    - ``unknown_category``: the word is not recognized; ask the user what category it is.
    - ``not_in_scenario``: a valid category the scenario does not accept; ask for a more specific one.

    Callers must not fold either case into an id of the subset; see
    ``test_coarse_home_appliance_is_legal_but_not_a_guobu_category`` (folding `家电` into air conditioners would
    apply their energy gate and cap to a washing machine).
    """
    base = resolve_detail(enum, text)
    if not base.get("ok"):
        return base
    category_id = str(base["category"])
    if category_id in scenario_ids(enum, scenario):
        base["scenario"] = scenario
        base["tier"] = tier_of(enum, scenario, category_id)
        return base
    return {
        "ok": False,
        "reason": "not_in_scenario",
        "input": base["input"],
        "category": category_id,
        "scenario": scenario,
        "scenario_ids": list(scenario_ids(enum, scenario)),
        "note": (
            f"{category_id} 是合法品类, 但 {scenario} 这个场景不认它。"
            "**不要折成这个场景里的某个 id** —— 每个 id 的参数边界不同, 折错就是算错钱。"
            "请追问用户更具体的那个说法。"
        ),
    }
