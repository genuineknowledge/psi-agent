"""saving_read: deterministically read a browser page into facts.

Flow (after `saving_login`): check login -> log in -> navigate to the read definition's url -> this tool
reads facts -> the ontology judges. This tool only reads. It never navigates, clicks, or retries; the agent
navigates with `browser_*` and stops at login walls and captchas (`saving_login(action="blocked")`).

Core rule: "could not read" is not "nothing there". Zero coupons read means either an empty coupon pack
(container present, no coupons: a fact) or a changed/wrong page (container missing: unknown). `markers`
(selectors that must exist on the page) tell them apart:

| Case | Result |
|---|---|
| identity ok + markers present + coupons | `ok=true`, coupon list |
| identity ok + markers present + 0 coupons | `ok=true, empty=true` |
| identity ok + markers missing | `ok=false, reason=page_shape_changed` |
| block anchor / row root missing | `ok=false, reason=page_shape_changed` (with missing_anchors / missing_rows) |
| all rows of a block blocked by the privacy gate | `ok=false, reason=read_blocked_by_pii_gate` |
| login host | `ok=false, reason=logged_out` (with gate and next step) |
| other url | `ok=false, reason=wrong_page` (with the url to open) |
| window closed by the user | `ok=false, reason=browser_closed` (stop and tell the user) |
| MCP unreachable / JS error | `ok=false, reason=browser_unavailable` |
| returned text is not JSON | `ok=false, reason=unparsable_extract` |

`ok=false` results carry no fact fields (`count` / `coupons` / `empty` / `rows` / `states` /
`screened_out`), so MISSING is never read downstream as `false`. An absent key means "not asked", not
"none": a read definition that declares only list items never returns an empty `rows: {}`.

Two extraction forms, which may be combined in one read definition:

- Form 1, repeated list items: `item` + `fields`. One coupon per row; field names are the fact contract.
- Form 2, page-level key-value rows plus block states: `blocks`. Used for checkout-page rows (total,
  shipping, discount) and coupon-area states (tabs, an explicit empty state).

```yaml
reads:
  <target>:
    markers: [".page-frame"]          # page level: is this the page the definition expects
    item: ".coupon-item"              # form 1 (optional)
    fields: {amount: {sel: ".c-price strong"}}
    blocks:                           # form 2 (optional)
      - name: payment
        anchor: [".payment-summary", ".payment-summary-item"]   # candidate anchors; any hit counts
        item: [".payment-summary-item"]                         # row root, searched inside the anchor
        label: ".payment-summary-item__title"
        value: ".payment-summary-item__price"
      - name: coupon_area
        anchor: [".quan-area"]
        states:
          tab_available: {sel: [".tab-available"], presence: true}
          empty: {sel: [".noData-531368"], presence: true, evidence: [".coupon-item"]}
```

`markers` are page-level and `anchor` is block-level; both are needed because the page frame can survive
while a block is silently replaced. Form 2 rules:

1. Anchors are load-bearing: a missing anchor gives `ok=false`, `reason=page_shape_changed` and
   `missing_anchors`, and the whole read definition degrades. Partial facts are never returned.
2. No row root matching is unknown (`missing_rows`). `rows.<block>` is never an empty list when `ok=true`.
3. Rows and states are searched only inside the anchor element.

`presence: false` is a negative assertion and by default needs `evidence` (something the page would contain
if the state were false). If `evidence` is also missing, the key is omitted from the result, never `false`.
Omitting `evidence` means the author accepts "selector missed means false".

Hard rule: never extract recipient or payment information. The checkout page shows the recipient name,
phone, address and last card digits on the same screen. Three gates exist in code:

1. Structural isolation: rows are extracted only inside the anchor element.
2. Page-level screening (injected JS): matched rows never leave the page, so private content does not
   cross the MCP boundary or land in the transcript.
3. Return-level re-check: `rows` / `states` / `coupons` pass the same rules before the payload is built.
   The raw text echoed by `unparsable_extract` is screened too.

The rules live once (`_PII_LABELS` / `_PII_PATTERNS`), shared by Python and JS. Blocked counts are reported
in `screened_out` (0 on a normal page; non-zero means a too-wide selector or a changed page). The gate is
keywords plus value shapes, not a guarantee, so do not put recipient, invoice or payment modules in `blocks`.

Class names with build hashes (`xx-1a2b3c`) change across rebuilds. Every selector slot (`sel`, each
`markers` item, `anchor`, `item`, `label`, `value`, `kv`) accepts a string or an ordered candidate list. The
first candidate is the reported key.

This tool returns only what the page states (face value, threshold, validity, totals, shipping, discount,
tab presence). Eligibility, stacking and the final price belong to the ontology. No inference, advice or
arithmetic; negative values and currency prefixes pass through verbatim.

Read definitions live under `reads:` in `<agent>/platforms/<key>.yaml`, next to `gate`. The platform
registry is loaded through `saving_login`.
"""

from __future__ import annotations

# ruff: noqa: E402
import json
import re
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import _browser_eval
import saving_login as _login

#: A selector slot: one string, or a list of candidates tried in order (class names with build hashes are unstable).
Slot = str | list[str]

# --------------------------------------------------------------------------- #
# Privacy gate: never extract recipient or payment information.
# The checkout page renders the recipient name, phone, address and last card digits on the same screen.
# The rules below are the single source: Python uses them directly and _build_js injects the same JSON.
# The label gate is primary (rows rendered as "收货人:", "手机号:", "银行卡:"); the value-shape gate is the
# fallback when a label is renamed. Address shapes are deliberately not matched: legitimate coupon scopes
# such as "限北京市" would be blocked.

_PII_LABELS = (
    "收货人",
    "收货地址",
    "地址",
    "手机号",
    "手机号码",
    "联系电话",
    "电话号码",
    "电话",
    "银行卡",
    "卡号",
    "尾号",
    "身份证",
    "证件号",
    "姓名",
    "联系人",
)

#: Phone number / masked card / full card / ID number. Boundaries use `(?:^|[^0-9])` instead of lookbehind,
#: which throws a syntax error in the injected JS on older WebKit.
_PII_PATTERNS = (
    r"(?:^|[^0-9])1[3-9][0-9](?:[ -]?[0-9]{4}){2}(?:[^0-9]|$)",
    r"[0-9]{4}[ *]{2,}[0-9]{4}",
    r"(?:^|[^0-9])[0-9]{16,19}(?:[^0-9]|$)",
    r"(?:^|[^0-9])[0-9]{17}[0-9Xx](?:[^0-9]|$)",
)

_PII_RULES = {"labels": list(_PII_LABELS), "patterns": list(_PII_PATTERNS)}
_PII_RES = tuple(re.compile(p) for p in _PII_PATTERNS)

#: Placeholder when a raw echo is blocked. The whole text is blocked, not piecewise, to avoid leaking a missed segment.
_PII_ECHO_BLOCKED = "[原始返回命中隐私闸门, 已整体屏蔽]"

# Fixed in-page runtime. _build_js replaces `__SPEC__` / `__PII__` with JSON literals (json.dumps escapes quotes).
_JS_TEMPLATE = """(() => {
  const PII = __PII__;
  const PII_RES = PII.patterns.map((p) => new RegExp(p));
  const cands = (slot) => (Array.isArray(slot) ? slot : [slot]);
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  // 一个选择器槽 = 一个字符串, 或按顺序试的候选列表。带构建哈希的类名会随对方重新构建而变,
  // 候选列表就是为它准备的: 首选 miss 就用下一个, 谁先命中用谁。
  const hits = (scope, slot) => {
    for (const s of cands(slot)) {
      const found = scope.querySelectorAll(s);
      if (found.length) return Array.from(found);
    }
    return [];
  };
  const first = (scope, slot) => {
    const found = hits(scope, slot);
    return found.length ? found[0] : null;
  };
  const textOf = (node) => norm(node ? node.textContent : '');
  const pii = (text) => {
    const s = norm(text);
    if (!s) return false;
    for (const w of PII.labels) if (s.indexOf(w) >= 0) return true;
    for (const re of PII_RES) if (re.test(s)) return true;
    return false;
  };
  // 一行键值是一个整体: 标签或值任一命中就整行不要 —— 标签正是"这是谁的手机号"的证据,
  // 留下值等于把隐私带出页面。
  const rowPii = (row) => pii(row.label) || pii(row.value);
  const readFields = (scope, fields, blocked) => {
    const out = {};
    for (const name of Object.keys(fields)) {
      const f = fields[name];
      if (f.presence) {
        const seen = hits(scope, f.sel).length > 0;
        // 判 false 是一条否定断言: 得先看得见"它本该在的那个世界"(evidence)。看不见就只能
        // 算"不知道" —— 不出键, 绝不当成 false。
        if (!seen && f.evidence && !hits(scope, f.evidence).length) continue;
        out[name] = seen;
      } else if (f.many) {
        const kept = [];
        let matched = 0;
        for (const node of hits(scope, f.sel)) {
          matched += 1;
          if (f.kv) {
            const pair = { label: textOf(first(node, f.kv[0])), value: textOf(first(node, f.kv[1])) };
            if (rowPii(pair)) { blocked.n += 1; continue; }
            kept.push(pair);
          } else {
            const text = norm(node.textContent);
            if (pii(text)) { blocked.n += 1; continue; }
            kept.push(text);
          }
        }
        // 命中过但全被挡掉 -> 不出键(缺席 = 不知道), 免得下游把被抹掉的值当成"页面上没有"。
        if (kept.length || !matched) out[name] = kept;
      } else if (f.attr) {
        const node = first(scope, f.sel);
        const value = node ? (node.getAttribute(f.attr) || '') : '';
        if (value && pii(value)) { blocked.n += 1; } else { out[name] = value; }
      } else {
        const value = textOf(first(scope, f.sel));
        if (value && pii(value)) { blocked.n += 1; } else { out[name] = value; }
      }
    }
    return out;
  };
  const run = (spec) => {
    const blocked = { n: 0 };
    const markers = {};
    for (const slot of spec.markers || []) markers[cands(slot)[0]] = hits(document, slot).length;
    const out = { url: location.href, title: document.title, markers: markers };
    if (spec.item) {
      const coupons = [];
      for (const el of hits(document, spec.item)) coupons.push(readFields(el, spec.fields || {}, blocked));
      out.count = coupons.length;
      out.coupons = coupons;
    }
    if (spec.blocks) {
      out.anchors = {};
      out.rows = {};
      out.row_hits = {};
      out.states = {};
      for (const b of spec.blocks) {
        out.anchors[b.name] = hits(document, b.anchor).length;
        // 抽取范围 = 锚点元素**里面**。这不只是"证明区块在", 还是隐私闸门的第一道:
        // 付款区块的行永远够不到同屏的收货人 / 发票模块。
        const root = first(document, b.anchor);
        if (!root) continue;
        if (b.item) {
          const rows = [];
          let matched = 0;
          for (const el of hits(root, b.item)) {
            matched += 1;
            const row = { label: textOf(first(el, b.label)), value: textOf(first(el, b.value)) };
            if (rowPii(row)) { blocked.n += 1; continue; }
            rows.push(row);
          }
          out.rows[b.name] = rows;
          out.row_hits[b.name] = matched;
        }
        if (b.states) out.states[b.name] = readFields(root, b.states, blocked);
      }
    }
    out.blocked = blocked.n;
    return out;
  };
  return JSON.stringify(run(__SPEC__));
})()"""


def _fail(reason: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "reason": reason}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _platform_ref(key: str, name: str) -> dict[str, str]:
    return {"key": key, "name": name}


def _pii_hit(text: Any) -> bool:
    """Whether the text hits the privacy gate (a label keyword, or a phone/card-like value)."""
    normalized = " ".join(str(text or "").split())
    if not normalized:
        return False
    if any(label in normalized for label in _PII_LABELS):
        return True
    return any(pattern.search(normalized) for pattern in _PII_RES)


def _screen_row(label: Any, value: Any) -> bool:
    """Whether a key-value row is dropped. Label and value are one unit; a hit on either drops the row."""
    return _pii_hit(label) or _pii_hit(value)


def _screen_fields(entry: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Screen one fact entry through the privacy gate -> ``(clean entry, blocked count)``.

    A scalar hit drops the key entirely instead of leaving an empty string, which downstream would read
    as "not on the page". Key-value pairs inside lists are judged per row (see `_screen_row`).
    """
    out: dict[str, Any] = {}
    blocked = 0
    for name, value in entry.items():
        if isinstance(value, str):
            if _pii_hit(value):
                blocked += 1
                continue
            out[name] = value
        elif isinstance(value, list):
            kept: list[Any] = []
            for item in value:
                if isinstance(item, str):
                    if _pii_hit(item):
                        blocked += 1
                        continue
                    kept.append(item)
                elif isinstance(item, dict):
                    if _screen_row(item.get("label"), item.get("value")):
                        blocked += 1
                        continue
                    kept.append(item)
                else:
                    kept.append(item)
            out[name] = kept
        else:
            out[name] = value
    return out, blocked


def _safe_echo(text: Any) -> str:
    """Fallback for echoing raw page text or driver errors: block the whole text on a gate hit.

    `unparsable_extract` echoes 500 characters, and parse failures often happen exactly when the page
    changed shape. Blocking the whole text avoids leaking a segment that piecewise masking would miss.
    """
    raw = str(text or "")
    return _PII_ECHO_BLOCKED if _pii_hit(raw) else raw


def _slot(raw: Any) -> Slot | None:
    """Accept a selector slot: a string or a non-empty candidate list. Empty or wrong type -> None."""
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, list):
        candidates = [str(item).strip() for item in raw if str(item).strip()]
        return candidates or None
    return None


def _key(slot: Any) -> str:
    """Key of a slot in the `markers` count table: the string itself, or the first candidate of a list.

    The first candidate is what a maintainer needs to fix when `missing_markers` reports it.
    """
    return slot if isinstance(slot, str) else str(slot[0])


def _fields(raw: Any) -> dict[str, dict[str, Any]]:
    """Accept field definitions (shared by form 1 `fields` and block `states`). A bad entry is dropped alone."""
    fields: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return fields
    for raw_name, raw_field in raw.items():
        if not isinstance(raw_field, dict):
            continue
        if _slot(raw_field.get("sel")) is None:
            continue
        field = {k: v for k, v in raw_field.items() if k != "note"}
        evidence = _slot(raw_field.get("evidence"))
        if evidence is not None:
            field["evidence"] = evidence
        else:
            field.pop("evidence", None)
        fields[str(raw_name)] = field
    return fields


def _block_spec(raw: Any) -> dict[str, Any] | None:
    """Accept one block definition. A bad block invalidates the whole read definition (returns None).

    Dropping only the bad block would return a seemingly successful result missing a whole group of
    facts, which downstream would read as "not on the page". Config errors should fail before touching
    the page.
    """
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    anchor = _slot(raw.get("anchor"))
    if not name or anchor is None:
        return None
    item = _slot(raw.get("item"))
    label = _slot(raw.get("label"))
    value = _slot(raw.get("value"))
    states = _fields(raw.get("states"))
    if item is None:
        # A block without a row root is state-only; label/value without it is a half-written config.
        if label is not None or value is not None:
            return None
    elif label is None or value is None:
        return None
    if item is None and not states:
        return None
    block: dict[str, Any] = {"name": name, "anchor": anchor}
    if item is not None:
        block.update({"item": item, "label": label, "value": value})
    if states:
        block["states"] = states
    return block


def _blocks(raw: Any) -> list[dict[str, Any]] | None:
    """Accept `blocks`. Missing -> None; any block that cannot be accepted -> None (config error)."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        return None
    blocks = []
    for raw_block in raw:
        block = _block_spec(raw_block)
        if block is None:
            return None
        blocks.append(block)
    return blocks or None


def _spec(read: dict[str, Any]) -> dict[str, Any] | None:
    """Turn a yaml read definition into a clean spec; incomplete -> None (config error, not page error).

    Valid means non-empty `markers` and at least one form: form 1 needs both `item` and `fields`, form 2
    needs at least one acceptable block. A half-specified form 1 is a config error, since reading with it
    would still look successful.
    """
    raw_markers = read.get("markers")
    markers = [slot for slot in (_slot(m) for m in (raw_markers if isinstance(raw_markers, list) else [])) if slot]
    item = _slot(read.get("item"))
    fields = _fields(read.get("fields"))
    blocks = _blocks(read.get("blocks"))
    if not markers:
        return None
    if (item is None) != (not fields):
        return None
    if item is None and not blocks:
        return None
    spec: dict[str, Any] = {"markers": markers}
    if item is not None:
        spec["item"] = item
        spec["fields"] = fields
    if blocks:
        spec["blocks"] = blocks
    return spec


def _build_js(spec: dict[str, Any]) -> str:
    return _JS_TEMPLATE.replace("__PII__", json.dumps(_PII_RULES, ensure_ascii=False)).replace(
        "__SPEC__", json.dumps(spec, ensure_ascii=False)
    )


def _balanced_object(text: str, start: int) -> str | None:
    """Cut the first complete JSON object out of `text`, starting at the `{` at `text[start]`.

    Braces inside strings are skipped (quotes and backslash escapes), so `{"a": "}"}` is not cut wrongly.
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _envelope_body(text: str) -> str:
    """Return the text between `### Result` and `### Ran Playwright code`, or the whole text if absent.

    The Playwright MCP envelope must be stripped first: the trailing code block is full of braces and
    would yield an error-looking object such as `const PII = {...}`.
    """
    body = text
    head = body.find("### Result")
    if head >= 0:
        body = body[head + len("### Result") :]
    tail = body.find("### Ran Playwright code")
    if tail >= 0:
        body = body[:tail]
    body = body.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[-1]
        fence = body.rfind("```")
        if fence >= 0:
            body = body[:fence]
    return body.strip()


def _parse_payload(text: str) -> dict[str, Any] | None:
    """Extract the JSON payload from MCP result text.

    The result may be escaped into a JSON string inside the envelope or be a bare object, so both are
    tried. Only the envelope body is searched, and only the first brace-balanced object.
    """
    body = _envelope_body(text)
    candidates = [body]
    if body.startswith('"'):
        try:
            inner = json.loads(body)
        except ValueError:
            pass
        else:
            if isinstance(inner, str):
                candidates.append(inner)

    for candidate in candidates:
        start = candidate.find("{")
        if start < 0:
            continue
        chunk = _balanced_object(candidate, start)
        if chunk is None:
            continue
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _verdict(actual_url: Any, definition: dict[str, Any], read: dict[str, Any]) -> tuple[str, str]:
    """Decide whether the current page is the one the read definition expects -> ``(verdict, basis)``.

    verdict is one of ``on_page`` / ``logged_out`` / ``wrong_page`` / ``no_page``. When unsure, return
    `wrong_page`: re-navigating is better than reading facts from another page.
    """
    text = str(actual_url or "").strip()
    if not text:
        return "no_page", "empty_url"
    if "://" not in text:
        text = "https://" + text
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return "no_page", "unparsable_url"
    host = (parsed.hostname or "").lower()
    if not host:
        return "no_page", "no_host"

    login_hosts = [str(h).strip().lower() for h in definition.get("login_hosts") or [] if str(h).strip()]
    if any(host == h or host.endswith("." + h) for h in login_hosts):
        return "logged_out", f"landed_on_login_host:{host}"

    want_host = str(read.get("host") or "").strip().lower()
    if want_host and not (host == want_host or host.endswith("." + want_host)):
        return "wrong_page", f"host:{host}!={want_host}"
    prefix = str(read.get("path_prefix") or "").strip()
    if prefix and not (parsed.path or "/").startswith(prefix):
        return "wrong_page", f"path:{parsed.path}!~{prefix}"
    return "on_page", "matched"


async def saving_read(platform: str = "", target: str = "", return_json: bool = True) -> str:
    """Read the browser's current page into structured facts using the platform read definition.

    platform: Platform key (jd) or name (京东).
    target:   Which kind of page to read, per the read definition. Empty lists the platform's readable
              pages with the url to open.
    return_json: Return JSON text (default).

    Navigate first with `browser_navigate` (run `saving_login` first if login is needed), then call this
    tool. It does not navigate.

    Only `ok=true` results are facts. `empty=true` means the coupon pack is really empty, which differs
    from "could not read". Page-level rows and block states appear in `rows` / `states`, only when
    `ok=true`. When a block anchor is missing the whole read degrades to unknown; do not tell the user
    "those rows do not exist".

    `ok=false` results carry no fact fields. Handle by `reason`: check the page's actual url, then log
    in, navigate, or stop and tell the user.

    Recipient and payment information is never extracted (name, phone, address, last card digits).
    `screened_out` reports blocked counts; it should be 0 on a normal page.

    Do not infer here: eligibility, stacking with the national subsidy and the final price belong to the
    ontology. Negative values and currency prefixes pass through verbatim.

    中文关键词: 读取页面, 商品页面, 结算页, 券包, 京东页面
    """
    # Reuse saving_login's registry so login and read never disagree about a platform.
    registry = await _login._load_platforms()
    if not registry:
        return _fail(f"没有平台定义; 往 {_login._platforms_dir()} 放 <key>.yaml 即可加平台")

    key = _login._resolve_platform(registry, platform)
    if key is None:
        known = sorted(f"{k}({v.get('name') or k})" for k, v in registry.items())
        return _fail(f"未知平台: {platform!r}", known=known)
    definition = registry[key]
    name = str(definition.get("name") or key)

    raw_reads = definition.get("reads")
    reads: dict[str, Any] = raw_reads if isinstance(raw_reads, dict) else {}
    if not reads:
        return _fail(
            f"{name} 还没有可读页面定义(reads:)",
            platform=_platform_ref(key, name),
            note=f"往 {_login._platforms_dir() / (key + '.yaml')} 的 reads: 下加一条即可, 不用改代码。",
        )

    target_key = (target or "").strip()
    if not target_key:
        targets: list[dict[str, Any]] = []
        for raw_target, raw_def in sorted(reads.items()):
            read_def = raw_def if isinstance(raw_def, dict) else {}
            spec = _spec(read_def)
            gives: list[str] = []
            if spec is None:
                gives = sorted(str(k) for k in (read_def.get("fields") or {}))
            else:
                gives = sorted(spec.get("fields") or {})
                for block in spec.get("blocks") or []:
                    if block.get("item"):
                        gives.append(f"rows.{block['name']}")
                    if block.get("states"):
                        gives.append(f"states.{block['name']}")
                gives.sort()
            targets.append(
                {
                    "target": str(raw_target),
                    "title": str(read_def.get("title") or raw_target),
                    "url": str(read_def.get("url") or ""),
                    "needs_login": bool(definition.get("gate")),
                    "verified_at": str(read_def.get("verified_at") or ""),
                    "gives": gives,
                }
            )
        payload = {
            "ok": True,
            "action": "list",
            "platform": _platform_ref(key, name),
            "targets": targets,
            "gate": str(definition.get("gate") or definition.get("home") or ""),
            "note": (
                "先 browser_navigate 到某个 target 的 url(要登录就先按 gate 走 saving_login), "
                "再带上 target 调一次本工具读事实。"
            ),
        }
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    raw_read = reads.get(target_key)
    if not isinstance(raw_read, dict):
        known_targets = sorted(str(t) for t in reads)
        return _fail(
            f"{name} 没有名为 {target_key!r} 的读定义",
            platform=_platform_ref(key, name),
            known_targets=known_targets,
        )
    read: dict[str, Any] = raw_read

    spec = _spec(read)
    if spec is None:
        return _fail(
            f"读定义 {key}.{target_key} 不完整(需要 markers + item/fields, 或 markers + blocks)",
            platform=_platform_ref(key, name),
            note="这是配置问题, 不是页面问题: 改平台 yaml, 别去重试页面。",
        )

    blocks: list[dict[str, Any]] = spec.get("blocks") or []
    expected = {
        "url": str(read.get("url") or ""),
        "host": str(read.get("host") or ""),
        "markers": spec["markers"],
        "item": spec.get("item") or "",
        "blocks": [block["name"] for block in blocks],
    }
    verified_at = str(read.get("verified_at") or "")
    source = f"saving_read:{key}:{target_key}"

    try:
        text = await _browser_eval.evaluate(_build_js(spec))
    except _browser_eval.BrowserGoneError as exc:
        return _fail(
            "browser_closed",
            platform=_platform_ref(key, name),
            target=target_key,
            message=str(exc),
            note=("**停下, 把窗口被关这件事告诉用户, 不要擅自重开。** 用户回复继续之后再重新导航、重新读。"),
        )
    except _browser_eval.BrowserEvalError as exc:
        return _fail(
            "browser_unavailable",
            platform=_platform_ref(key, name),
            target=target_key,
            detail=_safe_echo(exc),
            note='浏览器/驱动这一层没读成。这不是"页面上没有", 别据此下结论; 稍后重试或让用户看窗口状态。',
        )

    data = _parse_payload(text)
    if data is None:
        return _fail(
            "unparsable_extract",
            platform=_platform_ref(key, name),
            target=target_key,
            raw=_safe_echo(text[:500]),
            note="页面上没拿回可解析的结果(可能页面在读取途中跳走了)。重新导航后再读一次。",
        )

    page = {"url": str(data.get("url") or ""), "title": str(data.get("title") or "")}
    verdict, basis = _verdict(page["url"], definition, read)

    if verdict == "logged_out":
        gate = str(definition.get("gate") or definition.get("home") or "")
        return _fail(
            "logged_out",
            platform=_platform_ref(key, name),
            target=target_key,
            basis=basis,
            page=page,
            gate=gate,
            note=(
                "页面被跳到登录域了, 现在读不到券。先按 saving_login 打开 gate 让用户登录, "
                "登录后再导航回 " + expected["url"] + " 重读。"
            ),
        )
    if verdict != "on_page":
        return _fail(
            "wrong_page",
            platform=_platform_ref(key, name),
            target=target_key,
            basis=basis,
            page=page,
            expected=expected,
            note="当前地址不是读定义里的那一页。先 browser_navigate 到 expected.url, 再调一次本工具。",
        )

    # Identity is right. markers decide whether "0 items read" counts as a fact.
    raw_markers = data.get("markers")
    marker_counts: dict[str, Any] = raw_markers if isinstance(raw_markers, dict) else {}
    missing_markers = [slot for slot in spec["markers"] if not marker_counts.get(_key(slot))]
    if missing_markers:
        return _fail(
            "page_shape_changed",
            platform=_platform_ref(key, name),
            target=target_key,
            basis="missing_markers",
            page=page,
            expected=expected,
            missing_markers=missing_markers,
            note=(
                '页面在了, 但**应当存在的模块容器找不到** —— 这是"我读不到", 不是"没有券"。'
                "不要据此告诉用户券包是空的。请把这一页截图给维护者核(页面结构可能改了), "
                "或先让用户自己看一眼券包。"
            ),
        )

    # If any declared anchor is missing, the whole read degrades: partial facts would pass as complete.
    raw_anchors = data.get("anchors")
    anchor_counts: dict[str, Any] = raw_anchors if isinstance(raw_anchors, dict) else {}
    raw_hits = data.get("row_hits")
    row_hits: dict[str, Any] = raw_hits if isinstance(raw_hits, dict) else {}
    missing_anchors = {block["name"]: block["anchor"] for block in blocks if not anchor_counts.get(block["name"])}
    missing_rows = [block["name"] for block in blocks if block.get("item") and not row_hits.get(block["name"])]
    if missing_anchors or missing_rows:
        extra: dict[str, Any] = {}
        if missing_anchors:
            extra["missing_anchors"] = missing_anchors
        if missing_rows:
            extra["missing_rows"] = missing_rows
        return _fail(
            "page_shape_changed",
            platform=_platform_ref(key, name),
            target=target_key,
            basis="missing_anchors" if missing_anchors else "missing_rows",
            page=page,
            expected=expected,
            note=(
                '页面在了, 但**某个区块本该存在的锚点 / 行根找不到** —— 这是"我读不到", 不是'
                '"没有这些行"。**不要**据此告诉用户这个区块是空的。区块锚点同时也是抽取范围, '
                "锚点找不到时读出来的行会来自别处 —— 所以整条读定义一起降级, 不给半截事实。"
                "请把这一页截图给维护者核(页面结构可能改了, 或带构建哈希的类名变了)。"
            ),
            **extra,
        )

    raw_blocked = data.get("blocked")
    screened_out = raw_blocked if isinstance(raw_blocked, int) and raw_blocked > 0 else 0

    payload: dict[str, Any] = {
        "ok": True,
        "target": target_key,
        "title": str(read.get("title") or target_key),
        "platform": _platform_ref(key, name),
        "page": page,
        "read_at": _now_iso(),
        "source": source,
        "verified_at": verified_at,
    }

    count = 0
    if spec.get("item") is not None:
        raw_coupons = data.get("coupons")
        coupons: list[dict[str, Any]] = []
        for raw_coupon in raw_coupons if isinstance(raw_coupons, list) else []:
            if not isinstance(raw_coupon, dict):
                continue
            clean, blocked = _screen_fields(raw_coupon)
            screened_out += blocked
            coupons.append(clean)
        count = len(coupons)
        payload["empty"] = count == 0
        payload["count"] = count
        payload["coupons"] = coupons

    if blocks:
        raw_rows_by_block = data.get("rows")
        raw_states_by_block = data.get("states")
        rows_by_block: dict[str, list[dict[str, str]]] = {}
        states_by_block: dict[str, dict[str, Any]] = {}
        for block in blocks:
            block_name = block["name"]
            if block.get("item"):
                raw_rows = raw_rows_by_block.get(block_name) if isinstance(raw_rows_by_block, dict) else None
                rows: list[dict[str, str]] = []
                for raw_row in raw_rows if isinstance(raw_rows, list) else []:
                    if not isinstance(raw_row, dict):
                        continue
                    label, value = str(raw_row.get("label") or ""), str(raw_row.get("value") or "")
                    if _screen_row(label, value):
                        screened_out += 1
                        continue
                    rows.append({"label": label, "value": value})
                if row_hits.get(block_name) and not rows:
                    # Row roots matched but every row failed the privacy gate: the selector hit a private module
                    # (config error). An empty `rows: []` would read as "block has no rows".
                    return _fail(
                        "read_blocked_by_pii_gate",
                        platform=_platform_ref(key, name),
                        target=target_key,
                        block=block_name,
                        basis="every_row_screened",
                        page=page,
                        note=(
                            f"区块 {block_name} 的行根命中了, 但每一行都命中隐私闸门(收货人 / 手机号 / "
                            '地址 / 支付信息)被挡掉了。这不是"页面上没有这些行", 而是这条读定义'
                            "声明的选择器太宽或打到了别的模块 —— 请让维护者改读定义, 不要据此对用户下结论。"
                        ),
                    )
                rows_by_block[block_name] = rows
            if block.get("states"):
                raw_states = raw_states_by_block.get(block_name) if isinstance(raw_states_by_block, dict) else None
                states, blocked = _screen_fields(raw_states if isinstance(raw_states, dict) else {})
                screened_out += blocked
                states_by_block[block_name] = states
        if any(block.get("item") for block in blocks):
            payload["rows"] = rows_by_block
        if any(block.get("states") for block in blocks):
            payload["states"] = states_by_block

    payload["screened_out"] = screened_out
    if spec.get("item") is not None and count == 0:
        note = "券包确实是空的(模块容器在, 里面没有券)。这是一条事实, 不是读取失败。"
    else:
        note = "以上是页面上的原始事实。能不能用在这单上、和国补怎么叠加、到手多少, 都交给本体判定 —— 不要在这里推断。"
    if screened_out:
        note += (
            f" 另有 {screened_out} 条命中隐私闸门(收货人 / 手机号 / 地址 / 支付信息), 已在页面层 / "
            "返回层被挡掉, 没有带回来 —— 正常页面应当是 0, 请让维护者核选择器。"
        )
    payload["note"] = note
    return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)
