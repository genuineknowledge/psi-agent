"""Voucher source registry loader: the single source for "where to find local consumer vouchers".

Data lives in ``<agent>/sources/voucher-sources.yaml``. This module is the only entry point ``voucher_clues``
uses to read it; tools must keep no second source list.

The cache is invalidated by ``(mtime_ns, size)``, same as ``_fact_cards``, so edits apply without a restart.

``city_codes`` is generated from the Bendibao city index, not hand-written, so the file carries
``derived_from`` / ``derived_at`` with the values. A code only means the city has a subdomain, not that its
topic page is reachable: the site may have anti-bot puzzles, so availability can only be judged at fetch time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import yaml
from loguru import logger

_SOURCES_DIRNAME = "sources"
_FILE_NAME = "voucher-sources.yaml"

# path -> ((mtime_ns, size), data)
_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}

# Users say `合肥市` or `合肥地区`; strip the suffix before lookup so a suffix does not cause a false miss.
_CITY_SUFFIXES = ("自治州", "地区", "盟", "市")


def _roots() -> list[Path]:
    """Pack root: the package containing this file (see ``_fact_cards._roots``)."""
    return [Path(__file__).resolve().parents[1]]


def normalize_city(city: str) -> str:
    """Normalize a user-supplied city name into a lookup key (strip suffixes, no pinyin guessing)."""
    text = (city or "").strip()
    for suffix in _CITY_SUFFIXES:
        if len(text) > len(suffix) and text.endswith(suffix):
            return text[: -len(suffix)]
    return text


async def load_sources() -> dict[str, Any]:
    """Read the voucher source registry. Raises ``FileNotFoundError`` when missing."""
    tried: list[str] = []
    for root in _roots():
        path_str = str(root / _SOURCES_DIRNAME / _FILE_NAME)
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
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError(f"券源注册表 {path_str} 顶层必须是 mapping, 实际是 {type(data).__name__}")
        _cache[path_str] = (signature, data)
        logger.debug(f"Voucher sources loaded: {path_str} ({len(text)} chars)")
        return data
    raise FileNotFoundError(f"找不到券源注册表 {_FILE_NAME}; 已试: {tried}")


def aggregator(sources: dict[str, Any], key: str) -> dict[str, Any]:
    """Return one aggregator's definition. Missing fields raise; defaults would be a second config."""
    group = sources.get("aggregators")
    if not isinstance(group, dict):
        raise ValueError("券源注册表缺少 aggregators")
    entry = group.get(key)
    if not isinstance(entry, dict):
        raise KeyError(key)
    missing = [f for f in ("name", "tier", "topic_url", "city_codes") if not entry.get(f)]
    if missing:
        raise ValueError(f"券源注册表 aggregators.{key} 缺少: {missing}")
    return entry


def official(sources: dict[str, Any], key: str) -> dict[str, Any]:
    """Return one official entry definition. Missing fields raise, no defaults (see :func:`aggregator`)."""
    group = sources.get("official")
    if not isinstance(group, dict):
        raise ValueError("券源注册表缺少 official")
    entry = group.get(key)
    if not isinstance(entry, dict):
        raise KeyError(key)
    missing = [f for f in ("name", "tier", "list_url") if not entry.get(f)]
    if missing:
        raise ValueError(f"券源注册表 official.{key} 缺少: {missing}")
    return entry


def topic_url(entry: dict[str, Any], code: str) -> str:
    """Build the topic page URL from a city code (the pattern comes from the data file)."""
    pattern = str(entry["topic_url"])
    if "{code}" not in pattern:
        raise ValueError(f"topic_url 缺少 {{code}} 占位: {pattern!r}")
    return pattern.replace("{code}", code)


def city_code(entry: dict[str, Any], city: str) -> str | None:
    """City name to subdomain code. Returns ``None`` when unknown; never guess pinyin, since a guessed code 404s
    and a 404 looks the same as "this city has no vouchers"."""
    codes = entry.get("city_codes")
    if not isinstance(codes, dict):
        return None
    normalized = normalize_city(city)
    for candidate in (city.strip(), normalized):
        value = codes.get(candidate)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def known_city_count(sources: dict[str, Any], key: str) -> int:
    """Number of cities in the registry, so callers can tell the table is not empty."""
    try:
        entry = aggregator(sources, key)
    except (KeyError, ValueError):
        return 0
    codes = entry.get("city_codes")
    return len(codes) if isinstance(codes, dict) else 0
