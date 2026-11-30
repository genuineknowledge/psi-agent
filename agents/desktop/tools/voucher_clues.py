"""voucher_clues: the clue layer for local consumption vouchers ("what vouchers does this city have now").

Where it sits: the user names a city, this tool returns clues (title, date, link), the model reads the
source page for the voucher terms, ``saving_facts`` validates them, the engine decides, the agent answers.

Three rules:

1. Clues, not conclusions. It returns pages, not vouchers. Face value, threshold, scope and validity are
   only known from the page; deriving "满500减50" from a title is the easiest place to invent.
2. Dates carry weight. Every clue has ``published``, ``age_days`` and ``clue_freshness``, with tier counts,
   so a voucher from two years ago is not presented as current.
3. Say when it cannot fetch. Source sites use slider CAPTCHAs ("请完成拼图验证以继续访问"). On a CAPTCHA
   it stops and says so, without retrying or trying another entry, as ``saving_login(blocked)`` does.

Sources live in ``<agent>/sources/voucher-sources.yaml``. The city table is derived from the site index
(``derived_from`` / ``derived_at``). An unknown city is never guessed: a guessed code 404s, and a 404
looks the same as "no vouchers in this city".

Deliberately not done: no built-in search fallback (``review_search`` has one, and the agent has
``web_search`` / ``web_fetch``), and no judgment of whether a voucher can be used (the engine does that).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urljoin

import _voucher_sources as _sources
import aiohttp

# General search (serper MCP), reused rather than scraping search-engine HTML; see _search_clues.
import search as web_search
from loguru import logger

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_SOURCE_KEY = "bendibao"
_OFFICIAL_KEY = "mofcom_promotion"

# Freshness tiers. Vouchers are short-lived: after 30 days most have been handed out.
_CURRENT_DAYS = 30
_RECENT_DAYS = 180

# Words that mark a CAPTCHA page. A false positive costs one needless stop; a miss turns "parsed 0"
# into "this city has no vouchers".
_BLOCKED_MARKERS = ("拼图", "请完成验证", "访问验证", "人机验证", "安全检查", "滑动验证")

_BLOCKED_MESSAGE = (
    "这个券源站点要求人工验证了(可能是访问过于频繁, 也可能是我被识别成了自动访问)。"
    "为了不给你添麻烦, 我停下了, 也不会自动重试。你可以: "
    "① 自己打开这个页面看一眼, 把看到的券发我(截图或文字都行); "
    "② 或者过一会儿再让我试一次。"
)

# Category words in titles, to give a sense of what kinds exist; not used as a filter.
_CATEGORY_HINTS = (
    "餐饮",
    "汽车",
    "家电",
    "家居",
    "百货",
    "超市",
    "商超",
    "加油",
    "文旅",
    "旅游",
    "电影",
    "住宿",
    "体育",
    "图书",
    "数码",
    "手机",
    "电动",
    "医药",
    "养老",
    "托育",
)

_LINK_RE = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
_TAG_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_DATE_RE = re.compile(r"(20\d\d)-(\d{2})-(\d{2})")
# Topic-page entries read "title + date + time". The trailing HH:MM is stripped too, or titles carry
# "14:41" into the model's context.
_TIME_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
_KEYWORD = "消费券"


def _fail(reason: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "reason": reason}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _strip_tags(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _TAG_RE.sub(" ", html))).strip()


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _freshness(age_days: int | None) -> str:
    """Put age into three buckets. ``undated`` is its own tier: no date does not mean new."""
    if age_days is None:
        return "undated"
    if age_days <= _CURRENT_DAYS:
        return "current"
    if age_days <= _RECENT_DAYS:
        return "recent"
    return "stale"


def _is_blocked(html: str) -> bool:
    head = html[:4000]
    return any(m in head for m in _BLOCKED_MARKERS)


async def _fetch(url: str, total_seconds: float = 25.0) -> str | None:
    """Fetch page text, or ``None`` on failure, so callers can tell "could not fetch" from "fetched, nothing there"."""
    try:
        limit = aiohttp.ClientTimeout(total=total_seconds)
        async with (
            aiohttp.ClientSession(headers={"User-Agent": _USER_AGENT}) as sess,
            sess.get(url, timeout=limit, ssl=False) as resp,
        ):
            if resp.status != 200:
                logger.warning(f"voucher source {url} -> HTTP {resp.status}")
                return None
            return await resp.text(errors="replace")
    except Exception as exc:  # the network layer can raise anything; treat it as "could not fetch"
        logger.warning(f"voucher source {url} fetch failed: {type(exc).__name__}: {exc}")
        return None


def _absolute(href: str, base: str) -> str:
    """Turn an href into an absolute URL that opens directly.

    Official and aggregator lists give site-relative paths, and a relative path resolves against
    whatever page the browser is on, which can 404 or land on another site. Both paths use the URL of
    the page just fetched as the base, not a key from the registry that may be missing.
    """
    if not base:
        return href
    return urljoin(base, href)


def _parse_clues(html: str, today: date, base: str = "") -> list[dict[str, Any]]:
    """Extract title, date and link from a topic page.

    Only entries whose link text contains "消费券" are kept. Filtering by link text survives redesigns
    better than container selectors, which would come back empty and look like "no vouchers".
    """
    seen: set[str] = set()
    clues: list[dict[str, Any]] = []
    for match in _LINK_RE.finditer(html):
        href = (match.group(1) or "").strip()
        text = _strip_tags(match.group(2))
        if _KEYWORD not in text or len(text) < 6:
            continue
        date_match = _DATE_RE.search(text)
        published = date_match.group(0) if date_match else None
        title = _TIME_RE.sub("", _DATE_RE.sub("", text)).strip(" -|·")
        if not title or title in seen:
            continue
        seen.add(title)
        age: int | None = None
        if published:
            try:
                age = (today - date.fromisoformat(published)).days
            except ValueError:
                published, age = None, None
        clues.append(
            {
                "title": title[:120],
                # ``published`` is the article's date, not the voucher's validity; a months-old article
                # can hold a voucher valid for a day or two.
                "published": published,
                "age_days": age,
                # Likewise: freshness of the clue, not whether the voucher still works.
                "clue_freshness": _freshness(age),
                "url": _absolute(href, base)[:300],
            }
        )
    # Newest first; undated last, not treated as newest.
    clues.sort(key=lambda c: (c["age_days"] is None, c["age_days"] if c["age_days"] is not None else 0))
    return clues


def _categories_seen(clues: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for clue in clues:
        title = clue["title"]
        for hint in _CATEGORY_HINTS:
            if hint in title:
                counts[hint] = counts.get(hint, 0) + 1
                break
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


# --------------------------------------------------------------------------- #
# Path 1: live search (main path)
# --------------------------------------------------------------------------- #
#
# Search works for any city without a code table and is not blocked by topic-page CAPTCHAs, and it
# often finds the city's aggregator page directly. Volatile local policy should be looked up live.


def _collect_links(node: Any, out: list[dict[str, Any]]) -> None:
    """Pick results by shape: recurse for objects carrying both ``link`` and ``title``.

    Serper has a dozen verticals with different wrapper keys; hard-coding ``data["organic"]`` would
    silently return nothing on another vertical.
    """
    if isinstance(node, dict):
        link, title = node.get("link"), node.get("title")
        if isinstance(link, str) and link.startswith("http") and isinstance(title, str) and len(title) > 6:
            out.append({"title": title, "url": link, "date": node.get("date")})
        for value in node.values():
            _collect_links(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect_links(value, out)


#: Serper writes ``date`` with English month names (``"Aug 27, 2026"``), not ISO.
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _date_hint(raw: Any, today: date) -> tuple[str | None, int | None]:
    """Normalize a search result's ``date`` to ``YYYY-MM-DD``; leave it empty when unrecognized.

    Both ``YYYY-MM-DD`` and Serper's ``"Aug 27, 2026"`` are read, or dated results would be dropped.
    """
    if not isinstance(raw, str):
        return None, None
    text = raw.strip()
    match = _DATE_RE.search(text)
    if match:
        published = match.group(0)
    else:
        alt = re.match(r"([A-Za-z]{3})[A-Za-z]*\s+(\d{1,2}),?\s+(\d{4})", text)
        if alt is None:
            return None, None
        month = _MONTHS.get(alt.group(1).lower())
        if not month:
            return None, None
        published = f"{alt.group(3)}-{month:02d}-{int(alt.group(2)):02d}"
    try:
        return published, (today - date.fromisoformat(published)).days
    except ValueError:
        return None, None


async def _search_clues(city: str, category: str, templates: list[str]) -> tuple[list[dict[str, Any]], str]:
    """Search live for a city's voucher clues through the general search tool.

    Scraping search-engine HTML returns plausible garbage instead of an honest error (see ``search.py``).
    When search is unavailable this returns nothing with the real reason.
    """
    fn = getattr(web_search, "serper_google_search", None)
    if fn is None:
        return [], "通用搜索工具未注册(serper MCP 不可用)"

    today = date.today()
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Run every query template and merge, rather than stopping at the first hit: narrow queries (with a
    # category) and broad ones (city + 消费券) each miss what the other finds.
    tried = 0
    for template in templates:
        query = str(template).format(city=city, category=category).strip()
        if not query or any(query == str(x).format(city=city, category=category).strip() for x in templates[:tried]):
            tried += 1
            continue
        tried += 1
        try:
            raw = await fn(q=query, num="10")
        except Exception as exc:
            if found:
                break
            return [], f"通用搜索调用失败: {type(exc).__name__}: {exc}"
        text = str(raw)
        if text.startswith("Error: ") or "API_KEY is empty" in text:
            if found:
                break
            return [], f"通用搜索不可用: {text.strip()[:140]}"
        try:
            data = json.loads(text)
        except ValueError:
            # Non-JSON means an error page, not results. With results already in hand, move on; with none,
            # say so instead of skipping silently as if there were no results.
            if found:
                continue
            return [], "通用搜索返回的不是 JSON, 无法解析"

        rows: list[dict[str, Any]] = []
        _collect_links(data, rows)
        for row in rows:
            if row["url"] in seen:
                continue
            seen.add(row["url"])
            published, age = _date_hint(row.get("date"), today)
            found.append(
                {
                    "title": row["title"][:120],
                    "url": row["url"][:300],
                    "published": published,
                    "age_days": age,
                    "clue_freshness": _freshness(age),
                    "via": "search",
                }
            )
    return found, ("" if found else "检索没有返回可用条目")


# --------------------------------------------------------------------------- #
# Path 2: the official list (authoritative)
# --------------------------------------------------------------------------- #

_OFFICIAL_LINK_RE = re.compile(r'href="([^"]*/news/123/[^"]*)"[^>]*>(.*?)</a>', re.S | re.I)


async def _official_clues(
    entry: dict[str, Any], city: str, province: str, pages: int, today: date
) -> list[dict[str, Any]]:
    """Fetch the first N pages of the national official list and filter by city name.

    Zero matches after filtering is normal, and callers must see the path was checked. The province
    name is matched too: provincial campaigns are written as "安徽省…" and usually cover the capital.
    The caller supplies the province; no city-to-province table is kept here.
    """
    pattern = str(entry.get("list_url") or "")
    if "{n}" not in pattern:
        return []
    wanted = _sources.normalize_city(city)
    province_norm = _sources.normalize_city(province) if province else ""
    needles = [x for x in (wanted, province_norm) if x]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n in range(1, max(1, pages) + 1):
        page_url = pattern.replace("{n}", str(n))
        page = await _fetch(page_url)
        if page is None:
            break
        for m in _OFFICIAL_LINK_RE.finditer(page):
            href, inner = m.group(1), _strip_tags(m.group(2))
            if not any(n in inner for n in needles) or len(inner) < 6 or href in seen:
                continue
            seen.add(href)
            date_match = _DATE_RE.search(inner)
            published = date_match.group(0) if date_match else None
            title = _TIME_RE.sub("", _DATE_RE.sub("", inner)).strip(" -|·")
            age: int | None = None
            if published:
                try:
                    age = (today - date.fromisoformat(published)).days
                except ValueError:
                    published, age = None, None
            out.append(
                {
                    "title": title[:120],
                    "url": _absolute(href, page_url)[:300],
                    "published": published,
                    "age_days": age,
                    "clue_freshness": _freshness(age),
                    "via": "official",
                }
            )
    return out


async def voucher_clues(
    city: str,
    category: str = "",
    province: str = "",
    max_results: int = 20,
    return_json: bool = True,
) -> str:
    """Find clues (title, date, link) for "what consumption vouchers does this city have now". Clues, not conclusions.

    city: City name (合肥 / 合肥市).
    category: Optional keyword filter on titles (汽车 / 餐饮 / 家电).
    province: Optional but recommended. Provincial campaigns are written as "安徽省…" and usually cover the
              capital; giving the province matches them too. This is keyword matching; ``totals.parsed`` and
              the match counts show how much was filtered out.
    max_results: At most this many clues, newest first (default 20).
    return_json: Return JSON text (default).

    ``clue_freshness`` is the clue's freshness, not the voucher's: ``current`` (article within 30 days),
    ``recent`` (within 180), ``stale`` (older) or ``undated`` (no date, which does not mean new).
    ``published`` is the article date. A months-old article may hold vouchers with a window of a few days,
    so a fresh article does not mean the voucher can still be claimed: after opening the page,
    ``valid_from`` / ``valid_to`` are required reads. If you cannot read them, say ``[Cannot Confirm]``;
    never fill them with the article date.

    Three paths run together, each reported in ``paths``:
    - ``paths.search``: general search (serper). Works for any city, but results often lack dates.
    - ``paths.official``: the national official list. Zero matches for one city is normal.
    - ``paths.aggregator``: the city aggregator site. Needs the city code table and can hit a CAPTCHA.

    One path failing does not affect the others. Only when all three are empty is ``ok=false``
    (``reason=no_clues_found``); then read each entry in ``paths`` and do not claim the city has no
    vouchers. A CAPTCHA on the aggregator sets ``blocked: true`` and a ``message`` for the user: stop and
    tell the user, without retrying or trying another city code. A city missing from the code table only
    affects the aggregator path.

    After the clues: open the link to read face value, threshold, category and validity, keep the source
    and date with each, and hand them to ``saving_facts``. Whether it applies and how much it saves is the
    engine's job, not this tool's.

    中文关键词: 消费券, 优惠券, 券线索, 领取, 合肥消费券
    """
    try:
        sources = await _sources.load_sources()
    except (OSError, ValueError) as exc:
        return _fail("sources_unavailable", detail=str(exc))

    registered = _sources.known_city_count(sources, _SOURCE_KEY)
    today = date.today()
    keyword = (category or "").strip()
    paths: dict[str, Any] = {}
    collected: list[dict[str, Any]] = []

    # Path 1: live search, the main path. Any city; no code table; not blocked by topic-page CAPTCHAs.
    search_raw = sources.get("search")
    search_cfg: dict[str, Any] = search_raw if isinstance(search_raw, dict) else {}
    templates = [str(x) for x in (search_cfg.get("query_templates") or [])]
    if templates:
        search_clues, search_why = await _search_clues(city, keyword, templates)
    else:
        search_clues, search_why = [], "注册表里没配检索模板"
    paths["search"] = {
        "ok": bool(search_clues),
        "count": len(search_clues),
        "note": search_why or "来自通用搜索工具(serper); 搜索结果多带日期, 但日期是**文章**的发布日期",
    }
    collected.extend(search_clues)

    # Path 2: the official list. It is national, so zero matches for this city is normal.
    try:
        official_entry: dict[str, Any] | None = _sources.official(sources, _OFFICIAL_KEY)
    except (KeyError, ValueError):
        official_entry = None
    if official_entry is None:
        paths["official"] = {"ok": False, "count": 0, "note": "注册表里没有官方入口定义"}
    else:
        official_clues = await _official_clues(
            official_entry, city, province, int(official_entry.get("pages") or 2), today
        )
        paths["official"] = {
            "ok": bool(official_clues),
            "count": len(official_clues),
            "source": official_entry.get("name"),
            "note": (
                "来自官方列表" if official_clues else "官方列表查过了, 但本期没有这个城市的条目(该列表是全国性的)"
            ),
        }
        collected.extend(official_clues)

    # Path 3: the city aggregator. Structured (voucher tiers), but needs the code table and can hit a CAPTCHA.
    code: str | None = None
    aggregator_entry: dict[str, Any] | None = None
    try:
        aggregator_entry = _sources.aggregator(sources, _SOURCE_KEY)
    except (KeyError, ValueError):
        paths["aggregator"] = {"ok": False, "count": 0, "note": "注册表里没有可用的聚合站定义"}
    if aggregator_entry is not None:
        code = _sources.city_code(aggregator_entry, city)
        if not code:
            paths["aggregator"] = {
                "ok": False,
                "count": 0,
                "note": f"按城市组织的聚合站表里没有 {city!r}(**不要猜城市代码**); 检索路不受此限",
            }
        else:
            url = _sources.topic_url(aggregator_entry, code)
            page = await _fetch(url)
            if page is None:
                paths["aggregator"] = {"ok": False, "count": 0, "url": url, "note": "取不到(超时 / 非 200)"}
            elif _is_blocked(page):
                logger.info(f"Voucher source {url} returned a human-verification page")
                paths["aggregator"] = {
                    "ok": False,
                    "count": 0,
                    "url": url,
                    "blocked": True,
                    "message": _BLOCKED_MESSAGE,
                    "note": "该站要求人工验证; **不要重试、不要换城市代码硬试** —— 另两路不受影响",
                }
            else:
                aggregator_clues = _parse_clues(page, today, url)
                for clue in aggregator_clues:
                    clue["via"] = "aggregator"
                paths["aggregator"] = {"ok": bool(aggregator_clues), "count": len(aggregator_clues), "url": url}
                collected.extend(aggregator_clues)

    # Merge, dedupe by URL, newest first and undated last
    seen_urls: set[str] = set()
    merged: list[dict[str, Any]] = []
    for clue in collected:
        if clue["url"] in seen_urls:
            continue
        seen_urls.add(clue["url"])
        merged.append(clue)
    merged.sort(key=lambda c: (c["age_days"] is None, c["age_days"] if c["age_days"] is not None else 0))

    matched = [c for c in merged if keyword in c["title"]] if keyword else list(merged)

    if not merged:
        return _fail(
            "no_clues_found",
            query={"city": city, "category": keyword},
            paths=paths,
            registered_cities=registered,
            note=(
                "三条路都查过, 都没拿到这个城市的券线索。这是「此刻这三条路都取不到」, "
                "**不是「这个城市没有券」** —— 看 paths 里每一路各自发生了什么, 不要据此下结论。"
            ),
        )

    by_freshness: dict[str, int] = {"current": 0, "recent": 0, "stale": 0, "undated": 0}
    by_via: dict[str, int] = {}
    for clue in matched:
        by_freshness[clue["clue_freshness"]] = by_freshness.get(clue["clue_freshness"], 0) + 1
        by_via[clue["via"]] = by_via.get(clue["via"], 0) + 1

    verified = [str(c) for c in (sources.get("verified_working") or [])]
    payload: dict[str, Any] = {
        "ok": True,
        "query": {"city": city, "category": keyword, "city_code": code},
        "paths": paths,
        "registered_cities": registered,
        "city_verified_working": city in verified,
        "totals": {
            "parsed": len(merged),
            "matched": len(matched),
            "by_clue_freshness": by_freshness,
            "by_via": by_via,
        },
        "categories_seen": _categories_seen(matched),
        "clues": matched[: max(0, int(max_results))],
        "note": (
            "这些是**线索**, 不是结论: 面额 / 门槛 / 适用范围 / 有效期都要打开链接读原文才知道。"
            "`published` / `clue_freshness` 说的是**这篇文章多新, 不是券的有效期** —— "
            "例如一篇数月前的文章(recent), 里面的券发放窗口可能只有几天、单张有效期只有一两天, 早就过期了。"
            "**检索来的线索没有日期(`undated`)**: 那不代表它新, 只代表时效还不知道, 必须打开原文看。"
            "所以打开原文后, **发放窗口与有效期(valid_from / valid_to)是必读项**: "
            "读不到就标 [Cannot Confirm], **不许因为文章还新就说「能领」**。"
            "把这些页面交给模型提取券属性(带来源与日期), 再用 `saving_facts` 组装成事实契约。"
            "「能不能用」「能减多少」由本体判定, **不要在这里算**。"
        ),
    }
    return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)
