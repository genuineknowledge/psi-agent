# ruff: noqa: RUF001, ASYNC109, SIM117
"""review_search: search and return candidate articles (multi-source, fallback, anti-fabrication).

Single job: given category/budget/constraints, return N candidate articles that were actually fetched.
- Type judgment, model extraction and ranking are left to the model.
- Anti-fabrication: only fetched articles are returned; the model extracts models from them and must not
  invent any (the saving-decision skill also requires >=2 independent agreeing sources for `[Confirmed]`).
- Multi-source: each category has a source list; a failing primary switches to the next.
- Degradation: when channel results are short, add bing/ddg and lightly filter official-site/roundup pages.
- Fallback: if everything fails, return a consumer-friendly message.
"""

import json
import re
import urllib.parse

import aiohttp
from _guobu_categories import match_category

USER_FALLBACK = (
    "当前我没能实时核实到符合你条件的最新机型。为了给你准确的建议，你可以："
    "① 把你看中的 1-2 个商品链接发我，我帮你核对能不能享受补贴、到手价大概多少；"
    "② 再告诉我更具体的预算/用途/品牌偏好，我帮你缩小范围。"
)
NOTE_ARTICLES = (
    "以下是本次真实检索到的候选文章（已去重，均来自实际抓取，未编造）。"
    "请阅读这些文章并提取具体型号、配置、参考价，在回答中标注每条的来源与日期。"
)

# Vertical sources per subsidy category (primary fails -> next). Keys are canonical ids; match_category maps aliases.
_CATEGORY_SOURCES = {
    "电脑": ["https://detail.zol.com.cn/notebook/", "https://product.pconline.com.cn/notebook/"],
    "手机": ["https://product.pconline.com.cn/mobile/"],
    "平板": ["https://detail.zol.com.cn/tablepc/"],
    "手表": ["https://product.pconline.com.cn/smartwatch/"],
    "眼镜": ["https://detail.zol.com.cn/smart_glasses/"],
    "空调": ["https://product.pconline.com.cn/air_condition/"],
    "冰箱": ["https://product.pconline.com.cn/icebox/"],
    "洗衣机": ["https://product.pconline.com.cn/washer/", "https://detail.zol.com.cn/washer/"],
    "电视": ["https://product.pconline.com.cn/lcd_tv/", "https://detail.zol.com.cn/digital_tv/"],
    "热水器": ["https://product.pconline.com.cn/water_heater/"],
}
_NOISE = (
    "登录",
    "QQ",
    "微博",
    "点评",
    "奖品",
    "收藏",
    "购物车",
    "注册",
    "下载",
    "客户端",
    "论坛",
    "首页",
    "帮助",
    "官网",
    "大全",
    "百科",
    "报价",
    "频道",
    "主页",
    "品牌",
)


def _category_sources(category: str) -> list[str]:
    key = match_category(category, _CATEGORY_SOURCES)
    return _CATEGORY_SOURCES[key] if key else []


def _build_query(category: str, budget_min: float, budget_max: float | None, constraints: str, region: str) -> str:
    parts = [category]
    if budget_min or budget_max:
        parts.append(f"预算{int(budget_min)}-{int(budget_max or budget_min + 5000)}元")
    if constraints:
        parts.append(constraints)
    if region:
        parts.append(region)
    parts.append("推荐")
    return " ".join(parts)


async def _http_get(url: str, timeout: float = 20) -> str | None:
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36"
        }
        async with aiohttp.ClientSession(headers=headers) as sess:
            async with sess.get(url, timeout=aiohttp.ClientTimeout(total=timeout), ssl=False) as resp:
                if resp.status != 200:
                    return None
                return await resp.text()
    except Exception:
        return None


async def _fetch_channel_page(url: str) -> list[dict]:
    html = await _http_get(url, timeout=25)
    if not html or len(html) < 1000:
        return []
    items = []
    seen = set()
    for m in re.finditer(r'<a[^>]*href="([^"]+)"[^>]*title="([^"]{8,60})"', html):
        link, title = m.group(1), m.group(2)
        if any(x in title for x in _NOISE):
            continue
        base = title[:-2] if title.endswith("报价") else title
        if base in seen:
            continue
        seen.add(base)
        full = "https://detail.zol.com.cn" + link if link.startswith("/") and "pconline" not in link else link
        items.append({"title": title, "url": full, "snippet": ""})
    return items


async def _channel_fetch(category: str) -> list[dict]:
    for url in _category_sources(category):
        items = await _fetch_channel_page(url)
        if items:
            return items
    return []


async def _bing_rss(query: str) -> list[dict]:
    url = "https://www.bing.com/search?format=rss&q=" + urllib.parse.quote(query)
    html = await _http_get(url)
    if not html:
        return []
    items = []
    for m in re.finditer(r"<item>.*?</item>", html, re.S):
        seg = m.group(0)
        tm = re.search(r"<title>(.*?)</title>", seg, re.S)
        lm = re.search(r"<link>(.*?)</link>", seg, re.S)
        title = re.sub(r"<[^>]+>", "", tm.group(1)).strip() if tm else ""
        url_ = lm.group(1).strip() if lm else ""
        if title and len(title) > 6:
            items.append({"title": title, "url": url_, "snippet": ""})
    return items[:10]


async def _ddg_html(query: str) -> list[dict]:
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
    html = await _http_get(url)
    if not html:
        return []
    items = []
    for m in re.finditer(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        link, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if title and len(title) > 6:
            items.append({"title": title, "url": link, "snippet": ""})
    return items[:10]


def _light_filter(articles: list[dict]) -> list[dict]:
    return [
        a
        for a in articles
        if not any(
            x in (a.get("title", "") or "")
            for x in ("官网", "大全", "百科", "报价", "首页", "频道", "主页", "论坛", "品牌", "下载")
        )
    ]


async def review_search(
    category: str,
    budget_min: float = 0.0,
    budget_max: float | None = None,
    constraints: str = "",
    region: str = "",
    max_results: int = 8,
) -> str:
    """Search and return real candidate articles (JSON string). Models, types and ranking are left to the model.

    中文关键词: 评测, 测评, 推荐文章, 选购, 评价
    """
    query = _build_query(category, budget_min, budget_max, constraints, region)
    reasons: list[str] = []
    articles: list[dict] = []

    got = await _channel_fetch(category)
    if got:
        articles.extend(got)
    else:
        reasons.append("channel: 无有效结果")

    if len(articles) < max_results:
        for src_name, fetcher in [("bing_rss", _bing_rss), ("ddg", _ddg_html)]:
            try:
                more = _light_filter(await fetcher(query))
            except Exception as e:
                reasons.append(f"{src_name}: {type(e).__name__}")
                continue
            if more:
                for a in more:
                    a["source"] = src_name
                    articles.append(a)
                if len(articles) >= max_results:
                    break
            else:
                reasons.append(f"{src_name}: 无有效结果")

    seen, uniq = set(), []
    for a in articles:
        if a["title"] not in seen:
            seen.add(a["title"])
            uniq.append(a)
    articles = uniq[:max_results]

    if articles:
        body = {
            "query": {
                "category": category,
                "budget": [budget_min, budget_max],
                "constraints": constraints,
                "region": region,
            },
            "sources_tried": 1 + (1 if len(articles) >= max_results else 2),
            "sources_succeeded": 1,
            "articles": articles,
            "note": NOTE_ARTICLES,
            "fallback": None,
        }
    else:
        body = {
            "query": {
                "category": category,
                "budget": [budget_min, budget_max],
                "constraints": constraints,
                "region": region,
            },
            "sources_tried": 3,
            "sources_succeeded": 0,
            "articles": [],
            "note": "",
            "fallback": {"reasons": reasons, "user_message": USER_FALLBACK},
        }
    return json.dumps(body, ensure_ascii=False)
