"""Fact-card loader: the single source of policy parameters (shared by policy_query and subsidy_calc).

Fact cards are YAML files under the pack root ``<agent>/fact-cards/``. Tools must read them through this
module and keep no second copy of any parameter.

The cache is invalidated by ``(mtime_ns, size)``, so card edits take effect without a restart. Cards live
outside ``tools/``, so the kernel's file-hash hot reload does not cover them.

Merging (tier defaults + category overrides) happens only here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import yaml
from loguru import logger

_CARDS_DIRNAME = "fact-cards"

# path -> ((mtime_ns, size), card)
_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}

# Tier-level fields that a category may override one by one. Machine values first, display wording after.
# This is an allowlist: keys on a card but not listed here are silently dropped, so add new machine values here.
_TIER_FIELDS = (
    "rate",
    "cap",
    "price_gate",
    "energy_required",
    # Per-person quota per category; bundling uses it to detect that a second item adds no subsidy.
    "quota_per_category",
    "rate_label",
    "cap_label",
    "energy_label",
    "gate_label",
    "quota_label",
    "category_label",
    "source",
)


def _roots() -> list[Path]:
    """The capability pack root: the pack this file lives in (``.../<pack>/tools/_fact_cards.py``).

    Deliberately not ``_runtime_paths.agent_dir()``: every pack has a ``tools/_runtime_paths.py``,
    and with several tool dirs on ``sys.path`` the bare import can resolve to another pack. Under
    content layering, an overriding ``_fact_cards`` resolves to the override root, which is the card
    it should read.
    """
    return [Path(__file__).resolve().parents[1]]


async def load_card(name: str) -> dict[str, Any]:
    """Read ``<agent>/fact-cards/<name>.yaml``. Raises ``FileNotFoundError`` when missing."""
    tried: list[str] = []
    for root in _roots():
        path_str = str(root / _CARDS_DIRNAME / f"{name}.yaml")
        try:
            stat = await anyio.Path(path_str).stat()
        except OSError:
            tried.append(path_str)
            continue
        signature = (stat.st_mtime_ns, stat.st_size)
        hit = _cache.get(path_str)
        if hit is not None and hit[0] == signature:
            return hit[1]
        text = await anyio.Path(path_str).read_text(encoding="utf-8")
        card = yaml.safe_load(text)
        if not isinstance(card, dict):
            raise ValueError(f"资料卡 {path_str} 顶层必须是 mapping, 实际是 {type(card).__name__}")
        _cache[path_str] = (signature, card)
        logger.debug(f"Fact card loaded: {path_str} ({len(text)} chars)")
        return card
    raise FileNotFoundError(f"找不到资料卡 {name}.yaml; 已试: {tried}")


def category_names(card: dict[str, Any]) -> tuple[str, ...]:
    """Category names registered on the card: the only values the tools recognize."""
    categories = card.get("categories")
    if not isinstance(categories, dict):
        raise ValueError("资料卡的 categories 必须是 mapping")
    return tuple(categories)


def _tier_params(card: dict[str, Any], kind: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Return ``(tier name, tier definition, category entry)``. Raises ``KeyError`` for an unregistered category."""
    categories = card.get("categories")
    tiers = card.get("tiers")
    if not isinstance(categories, dict) or not isinstance(tiers, dict):
        raise ValueError("资料卡缺少 categories / tiers")
    entry = categories.get(kind)
    if not isinstance(entry, dict):
        raise KeyError(kind)
    tier_name = entry.get("tier")
    tier = tiers.get(tier_name)
    if not isinstance(tier, dict):
        raise ValueError(f"资料卡里品类 {kind!r} 指向了未定义的档位 {tier_name!r}")
    return str(tier_name), tier, entry


def params_of(card: dict[str, Any], kind: str) -> dict[str, Any]:
    """Effective category parameters: tier defaults overridden by the category entry.

    Machine values (``rate`` / ``cap`` / ``price_gate`` / ``energy_required``) and display wording are merged
    into one dict. This is the only place that merges.
    """
    tier_name, tier, entry = _tier_params(card, kind)
    params: dict[str, Any] = {
        "tier": tier_name,
        "tier_label": tier.get("label"),
        # display is kept out of the tier merge: the tier's own name lives in display_name, and sharing the
        # key would leak the tier name into categories without a display.
        "display": entry.get("display") or kind,
    }
    for field in _TIER_FIELDS:
        params[field] = entry[field] if field in entry else tier.get(field)
    return params


def _supported_layout(card: dict[str, Any]) -> dict[str, Any]:
    """Layout rules come entirely from the card; no defaults in code.

    The templates render user-facing Chinese (full-width punctuation), which ruff RUF001/002 would flag in code.
    """
    layout = card.get("supported_text")
    if not isinstance(layout, dict):
        raise ValueError("资料卡缺少 supported_text")
    missing = [key for key in ("prefix", "tier_tpl", "tier_join", "item_join") if key not in layout]
    if missing:
        raise ValueError(f"资料卡 supported_text 缺少: {missing}")
    return layout


def supported_text(card: dict[str, Any]) -> str:
    """The "which categories are supported" sentence, assembled from the category table so it cannot drift."""
    layout = _supported_layout(card)
    tiers = card.get("tiers")
    categories = card.get("categories")
    if not isinstance(tiers, dict) or not isinstance(categories, dict):
        raise ValueError("资料卡缺少 tiers / categories")
    item_join = str(layout["item_join"])
    parts: list[str] = []
    for tier_name, tier in tiers.items():
        if not isinstance(tier, dict):
            continue
        items: list[str] = []
        for key in tier.get("display_order") or []:
            entry = categories.get(key)
            display = entry.get("display") if isinstance(entry, dict) else None
            items.append(str(display if display else key))
        parts.append(
            str(layout["tier_tpl"]).format(
                tier=tier.get("display_name", tier_name),
                n=len(items),
                items=item_join.join(items),
            )
        )
    return str(layout["prefix"]) + str(layout["tier_join"]).join(parts)
