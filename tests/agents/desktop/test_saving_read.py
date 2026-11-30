# ruff: noqa: RUF001  # The assertions require page text to pass through verbatim, so full-width punctuation below is
# data.
"""Regression criteria for `saving_read`, the page-facts layer.

In order of importance:

1. Unreadable is not none. The same selectors reading 0 coupons has two causes: the coupon pack really is empty
   (the module container is there with no coupons), or the page structure changed or this is not the page (not
   even the container is found). The counts are identical; only `markers` tell them apart. So the key invariant:

       Every `ok=false` return must carry no `count` / `coupons` field.

   A missing field is only missing information; an extra `count: 0` is a false fact that downstream will believe,
   the same discipline as "`MISSING` must never be silently filled as `false`" in the facts contract.
2. Facts and judgment are separate. The tool hands over only what the page says (`折 9.5` / `满49可用` / coupon
   id), verbatim, with no normalisation or advice. Whether it applies to this order, how it stacks with the
   national subsidy and what is paid are the ontology's job.
3. No navigation, no retry. Navigation is the agent's job (it sees the login wall and must stop at a captcha);
   the tool reads only "this page now", and anything unreadable degrades to `unknown`.

Tests never touch a real browser: `_browser_eval.evaluate` is replaced by a stub that returns fixed page results.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion and resolves by package path. Same pattern as test_saving_login.py.
if TYPE_CHECKING:
    from agents.desktop.tools import _browser_eval
    from agents.desktop.tools import saving_read as _saving_read
else:
    import _browser_eval
    import saving_read as _saving_read

WORKSPACE_ROOT = Path(__file__).resolve().parents[3] / "agents" / "desktop"

_WALLET_URL = "https://quan.jd.com/user_quan.action"

# A real coupon-pack page looks like this (selectors and field names come from the actual page).
_COUPON_FULL = {
    "unit": "¥",
    "amount": "5",
    "kind": "东券",
    "threshold": "满49可用",
    "stackable": "可叠加",
    "validity": "2026.09.16-2026.09.19",
    "restrictions": [{"label": "限品类", "value": "家用电器"}, {"label": "券编号", "value": "ABC123"}],
    "use_url": "//search.jd.com/Search?coupon_batch=1&coupon_id=2",
    "expired": False,
}
# Discount coupon: the threshold text carries a cap. Kept verbatim on purpose; normalising to an amount is the
# ontology's job.
_COUPON_DISCOUNT = {
    "unit": "折",
    "amount": "9.5",
    "kind": "东券",
    "threshold": "满1可用，最多减￥100",
    "stackable": "",
    "validity": "2026.08.14 10:44-2026.09.30 23:59",
    "restrictions": [],
    "use_url": "",
    "expired": False,
}


def _page_text(**over: Any) -> str:
    """Build the text `browser_evaluate` returns (including the usual MCP `### Result` prefix)."""
    payload: dict[str, Any] = {
        "url": _WALLET_URL,
        "title": "我的京东--优惠券",
        "markers": {".mod-coupon": 1, ".coupon-items": 1},
        "count": 0,
        "coupons": [],
    }
    payload.update(over)
    return "### Result\n" + json.dumps(payload, ensure_ascii=False)


async def _call(**kwargs: Any) -> dict[str, Any]:
    return json.loads(await _saving_read.saving_read(**kwargs))


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Replace page reading with fixed results; the tests start no browser and connect to no MCP."""

    def _install(result: str | Exception) -> None:
        async def _fake_evaluate(function: str) -> str:
            assert function.strip(), "生成的 JS 不该是空的"
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(_browser_eval, "evaluate", _fake_evaluate)

    return _install


# --------------------------------------------------------------------------- #
# 1. Most important: unreadable != none
# --------------------------------------------------------------------------- #


async def test_a_populated_wallet_comes_back_as_facts(page: Any) -> None:
    page(_page_text(count=2, coupons=[_COUPON_FULL, _COUPON_DISCOUNT]))

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is True
    assert payload["count"] == 2
    assert payload["empty"] is False
    assert payload["source"] == "saving_read:jd:coupons"
    assert payload["verified_at"], "带核验日期, 下游才知道这份选择器多新"


async def test_an_empty_wallet_is_a_fact_not_a_failure(page: Any) -> None:
    """Container present, no coupons: this is the fact "coupon pack is empty", not a read failure."""
    page(_page_text(count=0, coupons=[]))

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is True
    assert payload["empty"] is True
    assert payload["count"] == 0
    assert "事实" in payload["note"]


async def test_missing_markers_is_unknown_and_must_not_look_empty(page: Any) -> None:
    """Most important: if the container is not found the structure changed; never report it as "coupon pack empty"."""
    page(_page_text(markers={}, count=0, coupons=[]))

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is False
    assert payload["reason"] == "page_shape_changed"
    assert payload["missing_markers"] == [".mod-coupon", ".coupon-items"]
    assert "count" not in payload
    assert "coupons" not in payload
    assert "空" in payload["note"]


async def test_partial_markers_still_count_as_shape_changed(page: Any) -> None:
    """One of the two containers missing also counts: if any is unreadable, "no coupons" cannot be asserted."""
    page(_page_text(markers={".mod-coupon": 1}, count=0))

    payload = await _call(platform="jd", target="coupons")
    assert payload["reason"] == "page_shape_changed"
    assert payload["missing_markers"] == [".coupon-items"]


#: Every "unreadable" case. Each must report only the reason, not facts.
FAILURE_CASES = [
    ("shape", _page_text(markers={}, count=0), "page_shape_changed"),
    ("login", _page_text(url="https://passport.jd.com/new/login.aspx"), "logged_out"),
    ("other_page", _page_text(url="https://www.jd.com/"), "wrong_page"),
    ("no_url", _page_text(url=""), "wrong_page"),
    ("unparsable", "这不是 JSON", "unparsable_extract"),
]


@pytest.mark.parametrize(("name", "text", "reason"), FAILURE_CASES, ids=[c[0] for c in FAILURE_CASES])
async def test_no_failure_ever_reports_fact_fields(page: Any, name: str, text: str, reason: str) -> None:
    """Invariant: `ok=false` never carries `count` / `coupons` / `empty`.

    This is the defence against presenting unreadable as none: downstream checks only whether a field exists and is
    not fooled by a 0.
    """
    page(text)

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is False, name
    assert payload["reason"] == reason, name
    for field in ("count", "coupons", "empty"):
        assert field not in payload, f"{name} 的返回里不该有 {field}"


async def test_browser_failures_also_report_no_facts(page: Any) -> None:
    page(_browser_eval.BrowserEvalError("MCP 断了"))

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is False
    assert payload["reason"] == "browser_unavailable"
    assert "count" not in payload


async def test_a_closed_window_stops_and_does_not_reopen(page: Any) -> None:
    """A closed window must be respected: report the reason, tell the model to stop and inform the user, and do not
    reopen
    it."""
    page(_browser_eval.BrowserGoneError("浏览器窗口已被关闭"))

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is False
    assert payload["reason"] == "browser_closed"
    assert "停下" in payload["note"]
    assert "count" not in payload


# --------------------------------------------------------------------------- #
# 2. Facts and judgment are separate: hand over what the page says, verbatim
# --------------------------------------------------------------------------- #


async def test_field_values_pass_through_unchanged(page: Any) -> None:
    """A discount coupon's threshold carries a cap and is passed through verbatim too; the tool does not normalise or
    guess
    amounts."""
    page(_page_text(count=2, coupons=[_COUPON_FULL, _COUPON_DISCOUNT]))

    coupons = (await _call(platform="jd", target="coupons"))["coupons"]
    assert coupons[0] == _COUPON_FULL
    assert coupons[1] == _COUPON_DISCOUNT
    assert coupons[1]["unit"] == "折"
    assert "最多减" in coupons[1]["threshold"]


async def test_the_note_sends_judgement_to_the_ontology(page: Any) -> None:
    """Overreaching inference is most likely right after raw data arrives, so the note must draw the line."""
    page(_page_text(count=1, coupons=[_COUPON_FULL]))

    note = (await _call(platform="jd", target="coupons"))["note"]
    assert "本体" in note
    assert "不要在这里推断" in note


async def test_malformed_coupon_entries_do_not_break_the_read(page: Any) -> None:
    page(_page_text(count=3, coupons=[_COUPON_FULL, "垃圾", None]))

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is True
    assert payload["count"] == 1
    assert payload["coupons"] == [_COUPON_FULL]


# --------------------------------------------------------------------------- #
# 3. Login wall / wrong page: both must say where to go next
# --------------------------------------------------------------------------- #


async def test_a_login_redirect_points_at_the_gate(page: Any) -> None:
    page(_page_text(url="https://passport.jd.com/new/login.aspx"))

    payload = await _call(platform="jd", target="coupons")
    assert payload["reason"] == "logged_out"
    assert payload["gate"] == "https://order.jd.com/center/list.action"
    assert "saving_login" in payload["note"]


async def test_a_wrong_page_hands_back_the_url_to_open(page: Any) -> None:
    page(_page_text(url="https://www.jd.com/"))

    payload = await _call(platform="jd", target="coupons")
    assert payload["reason"] == "wrong_page"
    assert payload["expected"]["url"] == _WALLET_URL
    assert payload["page"]["url"] == "https://www.jd.com/"


async def test_a_neighbouring_path_on_the_same_host_is_not_the_page(page: Any) -> None:
    page(_page_text(url="https://quan.jd.com/somewhere_else.action"))

    payload = await _call(platform="jd", target="coupons")
    assert payload["reason"] == "wrong_page"
    assert payload["basis"].startswith("path:")


# --------------------------------------------------------------------------- #
# 4. Discovery of read definitions, and configuration errors
# --------------------------------------------------------------------------- #


async def test_listing_targets_tells_the_agent_where_to_navigate() -> None:
    payload = await _call(platform="jd")

    assert payload["ok"] is True
    row = next(r for r in payload["targets"] if r["target"] == "coupons")
    assert row["url"] == _WALLET_URL
    assert row["verified_at"]
    assert "amount" in row["gives"]
    assert payload["gate"]


async def test_a_platform_without_reads_says_how_to_add_one() -> None:
    """Taobao has no readable page definition yet; that is missing configuration, not missing capability."""
    payload = await _call(platform="taobao", target="coupons")
    assert payload["ok"] is False
    assert "reads" in payload["reason"]
    assert "taobao.yaml" in payload["note"]


async def test_unknown_target_lists_known_ones() -> None:
    """Asking for a nonexistent target must list the ones this platform really has.

    This used to hard-code `== ["coupons"]`, copying shipped data into the criterion so every new read definition
    needed an edit and nothing more was judged. It now computes from `jd.yaml`, so adding a definition needs no edit
    and a wrong list fails.
    """
    payload = await _call(platform="jd", target="nope")
    assert payload["ok"] is False

    data = yaml.safe_load((WORKSPACE_ROOT / "platforms" / "jd.yaml").read_text(encoding="utf-8"))
    assert payload["known_targets"] == sorted(data["reads"])
    assert "nope" not in payload["known_targets"]


async def test_unknown_platform_lists_available() -> None:
    payload = await _call(platform="拼多多", target="coupons")
    assert payload["ok"] is False
    assert "jd" in " ".join(payload["known"])


@pytest.mark.parametrize(
    "broken",
    [
        {"markers": [".a"], "fields": {"x": {"sel": ".x"}}},  # missing item
        {"item": ".a", "fields": {"x": {"sel": ".x"}}},  # missing markers
        {"item": ".a", "markers": [".m"]},  # missing fields
        {"item": ".a", "markers": [], "fields": {"x": {"sel": ".x"}}},  # markers empty
    ],
)
def test_incomplete_read_definitions_are_a_config_error(broken: dict[str, Any]) -> None:
    """markers are load-bearing: without them "empty" and "unreadable" cannot be told apart, so it is a configuration
    error."""
    assert _saving_read._spec(broken) is None


def test_spec_drops_documentation_only_keys() -> None:
    """The yaml `note` is for humans and must not be mixed into the spec sent to the page."""
    spec = _saving_read._spec({"item": ".a", "markers": [".m"], "fields": {"x": {"sel": ".x", "note": "说明文字"}}})
    assert spec is not None
    assert spec["fields"]["x"] == {"sel": ".x"}


def test_a_field_without_a_selector_is_ignored_rather_than_breaking_the_read() -> None:
    spec = _saving_read._spec(
        {"item": ".a", "markers": [".m"], "fields": {"x": {"note": "忘了写 sel"}, "y": {"sel": ".y"}}}
    )
    assert spec is not None
    assert set(spec["fields"]) == {"y"}


async def test_an_incomplete_definition_fails_before_touching_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configuration error must fail before touching the page; a half spec could read back looking successful."""

    async def _explode(function: str) -> str:
        raise AssertionError("不该走到页面读取")

    monkeypatch.setattr(_browser_eval, "evaluate", _explode)
    monkeypatch.setattr(_saving_read, "_spec", lambda _read: None)

    payload = await _call(platform="jd", target="coupons")
    assert payload["ok"] is False
    assert "不完整" in payload["reason"]


# --------------------------------------------------------------------------- #
# 5. Shipped content: read definitions and the generator
# --------------------------------------------------------------------------- #


def test_shipped_jd_read_definition_is_complete() -> None:
    """The read definitions in jd.yaml must be self-consistent; breaking one should turn the test red, not read empty
    at runtime.

    Each definition passes the shared checks; the coupon-pack one also pins the fact contract's field names (below).
    """
    data = yaml.safe_load((WORKSPACE_ROOT / "platforms" / "jd.yaml").read_text(encoding="utf-8"))
    assert data["reads"], "jd.yaml 至少要有一个读定义"

    for target, read in data["reads"].items():
        assert read["url"] and read["host"] and read["path_prefix"], target
        assert read["verified_at"], f"{target} 页面会改版, 读定义必须带核验日期"
        assert _saving_read._spec(read) is not None, target
        assert read["markers"], f"{target} 没有 markers 就分不清'真的空'与'页面结构变了'"

    read = data["reads"]["coupons"]
    # Field names of the fact contract: changing them changes the contract with the ontology
    assert set(read["fields"]) == {
        "unit",
        "amount",
        "kind",
        "threshold",
        "stackable",
        "validity",
        "restrictions",
        "use_url",
        "expired",
    }
    assert set(read["markers"]) >= {".mod-coupon"}  # a module container that still exists when the coupon pack is empty


#: JD class names often carry a build-hash suffix (`.noData-531368`). Such a selector matches today and silently
#: breaks after the next rebuild, and "read empty" is the costliest error here (downstream reads it as "no offers").
_HASH_SUFFIX = re.compile(r"-[0-9a-f]{6}\b")


def _selectors_in(node: Any) -> list[str]:
    """Collect every selector in a read definition (selectors are string values starting with `.` / `#` / `[`)."""
    found: list[str] = []
    if isinstance(node, str):
        if node[:1] in {".", "#", "["}:
            found.append(node)
    elif isinstance(node, dict):
        for value in node.values():
            found.extend(_selectors_in(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_selectors_in(value))
    return found


def test_checkout_read_avoids_build_hashed_selectors() -> None:
    """Checkout read definitions must contain no build hash.

    Stable selectors look like `.payment-summary*` / `.sku-item` / `[class*="noData"]`; class names with a 6-character
    hash suffix (such as `.received-price-d3c3f7`) change with each frontend build. Use names without hashes, or
    `[class*="prefix"]` matching. This keeps a hashed selector from being copied in later.
    """
    data = yaml.safe_load((WORKSPACE_ROOT / "platforms" / "jd.yaml").read_text(encoding="utf-8"))
    read = data["reads"]["checkout"]

    selectors = _selectors_in({k: v for k, v in read.items() if k not in {"title", "url"}})
    assert selectors, "没捞到选择器 —— 判据本身失效了, 不是读定义干净"

    bad = [sel for sel in selectors if _HASH_SUFFIX.search(sel)]
    assert not bad, f"结算页读定义里混进了带构建哈希的选择器: {bad}"


def test_checkout_read_is_block_shaped_and_excludes_pii_regions() -> None:
    """The checkout page reads the price breakdown and coupon area, and anchors must sit on prices/coupons, not the
    consignee module."""
    data = yaml.safe_load((WORKSPACE_ROOT / "platforms" / "jd.yaml").read_text(encoding="utf-8"))
    read = data["reads"]["checkout"]

    blocks = read["blocks"]
    assert [b["name"] for b in blocks] == ["price_summary", "coupon_area"]

    price, coupon = blocks
    assert price["anchor"] == [".payment-summary-inner", ".payment-summary"]
    assert price["label"] == ".payment-summary-item__title"
    assert price["value"] == ".payment-summary-item__price"

    # An empty state is a negative assertion, so it needs evidence: without the empty marker, `empty: false` is
    # allowed only if coupon rows really exist. Otherwise it would be returned even when the coupon module is
    # gone, a silently wrong fact.
    assert coupon["states"] == {"empty": {"sel": ['[class*="noData"]'], "presence": True, "evidence": [".coupon-item"]}}

    # Consignee and payment info render on the same screen; anchors must never land on them
    for block in blocks:
        for sel in _selectors_in(block):
            assert "consignee" not in sel, sel


def test_generated_js_carries_the_declared_spec() -> None:
    """Selectors are data, so they must really appear in the JS sent to the page."""
    data = yaml.safe_load((WORKSPACE_ROOT / "platforms" / "jd.yaml").read_text(encoding="utf-8"))
    spec = _saving_read._spec(data["reads"]["coupons"])
    assert spec is not None

    js = _saving_read._build_js(spec)
    marker = "JSON.stringify(run("
    embedded = json.loads(js[js.index(marker) + len(marker) : js.rindex("))")])

    assert embedded["item"] == ".coupon-item"
    assert embedded["fields"]["amount"] == {"sel": ".c-price strong"}
    assert embedded["fields"]["restrictions"] == {"sel": ".c-range .range-item", "many": True, "kv": ["label", ".txt"]}
    assert embedded["fields"]["expired"] == {"sel": ".overdue-site", "presence": True}


def test_generated_js_escapes_selectors_instead_of_breaking_on_quotes() -> None:
    """Quotes in selectors are escaped by json.dumps; hand-built strings would break here."""
    spec = _saving_read._spec({"item": 'div[data-x="1"]', "markers": [".m"], "fields": {"x": {"sel": 'a[href="y"]'}}})
    assert spec is not None

    js = _saving_read._build_js(spec)
    marker = "JSON.stringify(run("
    embedded = json.loads(js[js.index(marker) + len(marker) : js.rindex("))")])
    assert embedded["item"] == 'div[data-x="1"]'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', 1),
        ('### Result\n{"a": 1}\n', 1),
        ('```json\n{"a": 1}\n```', 1),
        ("no json", None),
        ("[1, 2]", None),
        ('{"a": ', None),
    ],
)
def test_payload_parsing_tolerates_mcp_wrapping(text: str, expected: int | None) -> None:
    """The `browser_evaluate` wrapper changes with upstream versions; parsing must be lenient but never accept non-JSON
    as
    JSON."""
    data = _saving_read._parse_payload(text)
    assert (data or {}).get("a") == expected
    if expected is None:
        assert data is None


async def test_return_json_false_gives_plain_text(page: Any) -> None:
    page(_page_text(count=1, coupons=[_COUPON_FULL]))

    text = await _saving_read.saving_read(platform="jd", target="coupons", return_json=False)
    assert "coupons" in text
    with pytest.raises(json.JSONDecodeError):
        json.loads(text)
