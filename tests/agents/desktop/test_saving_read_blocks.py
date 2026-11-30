"""Regression criteria for `saving_read` shape two: page-level key-value rows plus block states.

Shape one (repeated list items) keeps its 38 criteria unchanged in `test_saving_read.py`. This file judges only
the new shape, in order of importance:

1. The equivalent of `markers` is the block anchor, the second layer of the same pitfall: the same row selectors
   reading 0 rows can mean the block really has no rows or the block structure changed; only the anchor tells
   them apart. If no anchor / row root matches, the result is `ok=false, reason=page_shape_changed`, and the whole
   read definition degrades together: half facts (one block read, another not) would be used as complete.
2. `ok=false` never carries fact fields. Shape two's fields (`rows` / `states` / `screened_out`) obey this too, and
   a missing key means "not asked", not "none": a definition declaring only list items does not return an empty
   `rows: {}`, and one declaring only blocks does not return `count: 0`.
3. Never extract the consignee or payment info. The checkout page renders the consignee name, phone, full address
   and last four card digits on the same screen, and shape two is generic key-value extraction that could grab
   them. Three gates each have criteria: structural isolation (rows are looked up only inside the anchor element),
   page-layer interception (JS, judged by running the real code in node), and a return-layer recheck (a page with
   PII is built and the extracted result must not contain it).
4. Facts and judgment are separate: negatives such as `-￥22.75` and currency prefixes pass through verbatim, with
   no normalisation or subtraction.

The page half (the injected JS) is judged by running the real code in node: the two gates exist only in the JS, and
feeding a prepared JSON would not test them. Without node the tests are skipped; the production chain needs it
anyway (Playwright MCP starts via npx).

Fixtures are separate from shipped definitions: the shipped selectors are in `reads.checkout` of
`platforms/jd.yaml` and are judged in `test_saving_read.py`. This file uses fixtures (real checkout page shapes,
invented selectors) to judge how block shapes are read, so editing page config does not break shape criteria.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion and resolves by package path. Same pattern as test_saving_read.py.
if TYPE_CHECKING:
    from agents.desktop.tools import _browser_eval
    from agents.desktop.tools import saving_login as _login
    from agents.desktop.tools import saving_read as _saving_read
else:
    import _browser_eval
    import saving_login as _login
    import saving_read as _saving_read

_CHECKOUT_URL = "https://trade.jd.com/shopping/order/getOrderInfo.action"

NODE = shutil.which("node")
#: Judging the JS half needs a real JS engine. node is already a dependency of this chain (Playwright MCP starts
#: via npx), so skipping happens only on machines without node, not "quietly one day".
requires_node = pytest.mark.skipif(NODE is None, reason="判注入页面的 JS 需要 node")

#: Fixture platform: one declares shape one only, one declares blocks only, one declares both (checkout needs both).
_FIXTURE_YAML = """
key: fixture
name: 夹具
gate: "https://order.jd.com/center/list.action"
login_hosts: [passport.jd.com]
reads:
  checkout:
    title: "结算页(形状夹具)"
    url: "https://trade.jd.com/shopping/order/getOrderInfo.action"
    host: "trade.jd.com"
    path_prefix: "/shopping/order/getOrderInfo.action"
    markers: [".checkout-page"]
    blocks:
      - name: payment
        anchor: [".payment-summary", ".payment-summary-item"]
        item: [".payment-summary-item"]
        label: ".payment-summary-item__title"
        value: ".payment-summary-item__price"
      - name: coupon_area
        anchor: [".quan-area-1a2b3c", ".quan-area"]
        states:
          tab_available: {sel: [".tab-available"], presence: true}
          tab_unavailable: {sel: [".tab-unavailable"], presence: true}
          tab_code: {sel: [".tab-code"], presence: true}
          empty: {sel: [".noData-531368"], presence: true, evidence: [".coupon-item"]}
  wallet:
    title: "券包(两形态同页)"
    url: "https://quan.jd.com/user_quan.action"
    host: "quan.jd.com"
    path_prefix: "/user_quan.action"
    markers: [".mod-coupon", ".coupon-items"]
    item: ".coupon-item"
    fields:
      amount: {sel: ".c-price strong"}
      threshold: {sel: [".c-limit", ".c-limit--legacy"]}
    blocks:
      - name: summary
        anchor: [".mod-coupon"]
        item: ".coupon-item"
        label: ".c-price"
        value: ".c-limit"
"""

_PAYMENT_ROWS = [
    {"label": "商品总额", "value": "￥8999.00"},
    {"label": "运费", "value": "￥0.00"},
    {"label": "共减", "value": "-￥22.75"},
]
_COUPON_STATES = {"tab_available": True, "tab_unavailable": True, "tab_code": True, "empty": True}


def _page_text(url: str = _CHECKOUT_URL, **over: Any) -> str:
    """Build the text `browser_evaluate` returns (including the usual MCP `### Result` prefix)."""
    payload: dict[str, Any] = {
        "url": url,
        "title": "订单结算页",
        "markers": {".checkout-page": 1},
        "anchors": {"payment": 3, "coupon_area": 1},
        "row_hits": {"payment": 3},
        "rows": {"payment": list(_PAYMENT_ROWS)},
        "states": {"coupon_area": dict(_COUPON_STATES)},
        "blocked": 0,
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


@pytest.fixture
def platforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Swap the platform registry for the fixture platform (`_FIXTURE_YAML`); there is one registry, so swap
    saving_login's
    directory."""
    (tmp_path / "fixture.yaml").write_text(_FIXTURE_YAML, encoding="utf-8")
    monkeypatch.setattr(_login, "_platforms_dir", lambda: tmp_path)
    return tmp_path


def _checkout_spec(platforms: Path) -> dict[str, Any]:
    """Collect the checkout read definition spec from the fixture yaml; the JS criteria use what would really be sent to
    the page."""
    data = yaml.safe_load((platforms / "fixture.yaml").read_text(encoding="utf-8"))
    spec = _saving_read._spec(data["reads"]["checkout"])
    assert spec is not None
    return spec


# --------------------------------------------------------------------------- #
# 1. Page-level key-value rows
# --------------------------------------------------------------------------- #


async def test_page_level_rows_come_back_as_facts(page: Any, platforms: Path) -> None:
    """The most valuable checkout facts are page-level rows, not lists; this is a new extraction shape."""
    page(_page_text())

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is True
    assert payload["rows"] == {"payment": _PAYMENT_ROWS}
    assert payload["source"] == "saving_read:fixture:checkout"


async def test_row_values_pass_through_verbatim(page: Any, platforms: Path) -> None:
    """A negative value and its currency prefix are in the same cell of text and pass through verbatim, with no
    normalisation or subtraction."""
    page(_page_text())

    rows = (await _call(platform="fixture", target="checkout"))["rows"]["payment"]
    assert rows[2]["value"] == "-￥22.75"
    assert rows[0]["value"] == "￥8999.00"
    assert "-" in rows[2]["value"] and "￥" in rows[2]["value"]


async def test_block_states_report_tabs_and_the_empty_notice(page: Any, platforms: Path) -> None:
    """The coupon area is half "which tabs exist" and half "is the empty hint present"; both are states, not rows."""
    page(_page_text())

    states = (await _call(platform="fixture", target="checkout"))["states"]["coupon_area"]
    assert states == _COUPON_STATES
    assert states["empty"] is True, "空态提示在 = 这一段事实必须原样交出去"


async def test_a_read_declaring_only_blocks_does_not_invent_the_list_shape(page: Any, platforms: Path) -> None:
    """A missing key means "not asked", not "none": a definition declaring only blocks must not return `count: 0`."""
    page(_page_text())

    payload = await _call(platform="fixture", target="checkout")
    for field in ("count", "coupons", "empty"):
        assert field not in payload, f"这条读定义没声明列表项, 不该出现 {field}"


# --------------------------------------------------------------------------- #
# 2. The two shapes can coexist on one page
# --------------------------------------------------------------------------- #


async def test_both_shapes_can_be_declared_in_one_read(page: Any, platforms: Path) -> None:
    """Checkout needs both: coupons are a list (N per page) and payment details are page-level rows."""
    page(
        _page_text(
            url="https://quan.jd.com/user_quan.action",
            markers={".mod-coupon": 1, ".coupon-items": 1},
            anchors={"summary": 3},
            row_hits={"summary": 2},
            count=1,
            coupons=[{"amount": "5", "threshold": "满49可用"}],
            rows={"summary": [{"label": "￥5", "value": "满49可用"}, {"label": "￥10", "value": "满99可用"}]},
            states={},
        )
    )

    payload = await _call(platform="fixture", target="wallet")
    assert payload["ok"] is True
    assert payload["count"] == 1 and payload["coupons"][0]["amount"] == "5"
    assert payload["rows"]["summary"][0] == {"label": "￥5", "value": "满49可用"}
    assert "states" not in payload, "这条读定义没声明区块状态"


# --------------------------------------------------------------------------- #
# 3. Anchors: unreadable != none (the same defence as shape one)
# --------------------------------------------------------------------------- #


async def test_a_missing_block_anchor_is_unknown_not_zero_rows(page: Any, platforms: Path) -> None:
    """Most important: anchor not found -> unknown. Never treat "read 0 rows" as "no such rows"."""
    page(_page_text(anchors={"coupon_area": 1}, row_hits={}, rows={}))

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is False
    assert payload["reason"] == "page_shape_changed"
    assert payload["basis"] == "missing_anchors"
    assert payload["missing_anchors"] == {"payment": [".payment-summary", ".payment-summary-item"]}
    assert "读不到" in payload["note"]


async def test_a_row_root_that_matches_nothing_is_unknown_too(page: Any, platforms: Path) -> None:
    """Anchor present but no row root matches = "block there, rows unreadable"; the costliest error in this module."""
    page(_page_text(row_hits={"payment": 0}, rows={"payment": []}))

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is False
    assert payload["reason"] == "page_shape_changed"
    assert payload["basis"] == "missing_rows"
    assert payload["missing_rows"] == ["payment"]


async def test_one_broken_block_degrades_the_whole_read(page: Any, platforms: Path) -> None:
    """Half facts get used as complete: if one anchor is missing, the other block must not hand over facts either."""
    page(_page_text(anchors={"coupon_area": 1}, row_hits={}, rows={}))

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is False
    for field in ("rows", "states", "screened_out", "count", "coupons", "empty"):
        assert field not in payload, f"ok=false 的返回里不该有 {field}"


async def test_row_hits_survive_the_partial_anchor_map(page: Any, platforms: Path) -> None:
    """When all anchors exist but the row root does not match, report the row root, not the anchor; the maintainer must
    know which to fix."""
    page(_page_text(row_hits={}, rows={}))

    payload = await _call(platform="fixture", target="checkout")
    assert payload["reason"] == "page_shape_changed"
    assert "missing_anchors" not in payload
    assert payload["missing_rows"] == ["payment"]


FAILURE_CASES = [
    ("missing_anchor", _page_text(anchors={}, rows={}, row_hits={}), "page_shape_changed"),
    ("missing_row_root", _page_text(row_hits={}, rows={}), "page_shape_changed"),
    ("marker_gone", _page_text(markers={}), "page_shape_changed"),
    ("login", _page_text(url="https://passport.jd.com/new/login.aspx"), "logged_out"),
    ("other_page", _page_text(url="https://www.jd.com/"), "wrong_page"),
    ("unparsable", "这不是 JSON", "unparsable_extract"),
]


@pytest.mark.parametrize(("name", "text", "reason"), FAILURE_CASES, ids=[c[0] for c in FAILURE_CASES])
async def test_no_failure_ever_reports_the_new_fact_fields(
    page: Any, platforms: Path, name: str, text: str, reason: str
) -> None:
    """Invariant: shape two's fields must not accompany `ok=false` either."""
    page(text)

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is False, name
    assert payload["reason"] == reason, name
    for field in ("rows", "states", "screened_out", "count", "coupons", "empty"):
        assert field not in payload, f"{name} 的返回里不该有 {field}"


def test_a_row_block_without_an_anchor_is_a_config_error() -> None:
    """The anchor is load-bearing: without it "no rows in this block" and "block unreadable" cannot be told apart, so
    it is
    a configuration error."""
    assert (
        _saving_read._spec({"markers": [".m"], "blocks": [{"name": "p", "item": ".i", "label": ".l", "value": ".v"}]})
        is None
    )
    assert (
        _saving_read._spec(
            {"markers": [".m"], "blocks": [{"name": "p", "anchor": [], "item": ".i", "label": ".l", "value": ".v"}]}
        )
        is None
    )


@pytest.mark.parametrize(
    "broken",
    [
        {
            "markers": [".m"],
            "blocks": [{"name": "p", "anchor": ".a", "item": ".i", "label": ".l"}],
        },  # row block missing value
        {
            "markers": [".m"],
            "blocks": [{"name": "p", "anchor": ".a", "label": ".l", "value": ".v"}],
        },  # has label/value but no item
        {"markers": [".m"], "blocks": [{"name": "p", "anchor": ".a"}]},  # neither rows nor state
        {"markers": [".m"], "blocks": []},  # blocks declared but empty
        {"markers": [".m"], "blocks": ["垃圾"]},  # not a mapping
        {"blocks": [{"name": "p", "anchor": ".a", "item": ".i", "label": ".l", "value": ".v"}]},  # missing markers
    ],
)
def test_incomplete_block_definitions_are_a_config_error(broken: dict[str, Any]) -> None:
    """A configuration error must fail before touching the page; a half spec could read back looking successful."""
    assert _saving_read._spec(broken) is None


def test_a_state_only_block_is_valid() -> None:
    """A block with only tabs and an empty state, like the coupon area, is valid; the state itself is the fact."""
    spec = _saving_read._spec(
        {
            "markers": [".m"],
            "blocks": [{"name": "coupon_area", "anchor": ".a", "states": {"empty": {"sel": ".e", "presence": True}}}],
        }
    )
    assert spec is not None
    assert spec["blocks"][0]["states"] == {"empty": {"sel": ".e", "presence": True}}
    assert "item" not in spec["blocks"][0]


# --------------------------------------------------------------------------- #
# 4. Hard constraint: never extract the consignee or payment info
# --------------------------------------------------------------------------- #

#: What the checkout page renders on the same screen. Build a page whose selector is too broad and catches them, and
#: assert none leaks.
_PII_ROWS = [
    {"label": "收货人", "value": "张三"},
    {"label": "联系电话", "value": "13800138000"},
    {"label": "收货地址", "value": "北京市朝阳区某某路 1 号院 2 单元 301 室"},
    {"label": "支付方式", "value": "银行卡 6222 **** **** 1234"},
]
#: Name / phone / address / card number: appearing in any position counts as a leak.
_PII_VALUES = ("张三", "13800138000", "北京市朝阳区", "301", "6222", "1234")
#: The labels are judged only against the fact fields: the tool's own note mentions them ("hit the privacy gate
#: (consignee / phone / address / payment info)") to say what was blocked, not to hand over page rows.
_PII_LABELS = ("收货人", "联系电话", "收货地址", "银行卡")


async def test_recipient_and_payment_details_never_come_back(page: Any, platforms: Path) -> None:
    """Criterion of the hard constraint: no consignee / phone / address / last four card digits in the return.

    The worst case is built: the row selector is too broad and catches these rows, and the page half did not block them
    (`blocked: 0`, as if the JS half were broken or bypassed). The return-layer recheck must drop the whole row (the
    label is the evidence of whose phone it is) instead of leaving an empty string, which downstream would read as
    "not on the page".
    """
    page(
        _page_text(
            anchors={"payment": 7, "coupon_area": 1},
            row_hits={"payment": 7},
            rows={"payment": [*_PAYMENT_ROWS, *_PII_ROWS]},
            blocked=0,
        )
    )

    text = await _saving_read.saving_read(platform="fixture", target="checkout")
    payload = json.loads(text)

    assert payload["ok"] is True
    assert payload["rows"]["payment"] == _PAYMENT_ROWS, "该留的行一条不能少"
    assert payload["screened_out"] == 4
    facts = json.dumps(payload["rows"], ensure_ascii=False)
    for word in (*_PII_LABELS, *_PII_VALUES):
        assert word not in facts, f"{word!r} 不该出现在事实字段里"
    for value in _PII_VALUES:
        assert value not in text, f"{value!r} 不该出现在返回里的任何位置"
    assert "隐私闸门" in payload["note"], "挡掉了东西就要说, 不然没人会去核选择器"


async def test_a_page_half_that_already_screened_is_not_counted_twice(page: Any, platforms: Path) -> None:
    """The two gates are a relay, not a stack: what the page half blocked and counted is not counted again by the return
    layer."""
    page(_page_text(blocked=3))

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is True
    assert payload["screened_out"] == 3
    assert payload["rows"]["payment"] == _PAYMENT_ROWS


async def test_the_gate_also_covers_the_list_shape(page: Any, platforms: Path) -> None:
    """Shape one and shape two go through the same gate; a missed path means no gate."""
    page(
        _page_text(
            url="https://quan.jd.com/user_quan.action",
            markers={".mod-coupon": 1, ".coupon-items": 1},
            anchors={"summary": 1},
            row_hits={"summary": 2},
            rows={"summary": [{"label": "￥5", "value": "满49可用"}, {"label": "￥10", "value": "满99可用"}]},
            count=1,
            coupons=[{"amount": "5", "threshold": "满49可用", "holder": "张三 13800138000"}],
            states={},
        )
    )

    text = await _saving_read.saving_read(platform="fixture", target="wallet")
    payload = json.loads(text)

    assert payload["ok"] is True
    assert payload["coupons"] == [{"amount": "5", "threshold": "满49可用"}], "命中的那一个字段不要, 其余照交"
    assert payload["screened_out"] == 1
    for word in ("张三", "13800138000"):
        assert word not in text


async def test_a_block_whose_every_row_is_screened_is_a_config_error(page: Any, platforms: Path) -> None:
    """Row root matched but every row was blocked: not "this block has no rows", but a selector that hit the privacy
    module."""
    page(
        _page_text(
            anchors={"payment": 4, "coupon_area": 1},
            row_hits={"payment": 4},
            rows={"payment": list(_PII_ROWS)},
            blocked=4,
        )
    )

    payload = await _call(platform="fixture", target="checkout")
    assert payload["ok"] is False
    assert payload["reason"] == "read_blocked_by_pii_gate"
    assert payload["block"] == "payment"
    assert "rows" not in payload and "screened_out" not in payload
    assert "不要据此对用户下结论" in payload["note"]


async def test_the_raw_echo_is_blanked_when_it_looks_like_privacy(page: Any, platforms: Path) -> None:
    """A parse failure echoes the raw text, and parse failures often happen when the page structure is deformed, so the
    echo must pass the gate too."""
    page('### Result\n{"url": "...", "consignee": "张三 13800138000"')

    payload = await _call(platform="fixture", target="checkout")
    assert payload["reason"] == "unparsable_extract"
    assert payload["raw"] == _saving_read._PII_ECHO_BLOCKED
    assert "13800138000" not in json.dumps(payload, ensure_ascii=False)


async def test_a_harmless_raw_echo_is_still_echoed(page: Any, platforms: Path) -> None:
    """The gate must not treat blocking everything as safe; normal raw text must still be echoed or problems cannot be
    investigated."""
    page("### Result\n这不是 JSON")

    payload = await _call(platform="fixture", target="checkout")
    assert payload["reason"] == "unparsable_extract"
    assert "这不是 JSON" in payload["raw"]


def test_the_page_half_carries_the_same_privacy_rules(platforms: Path) -> None:
    """The rules have one literal; the JS side gets the same one injected by _build_js, not a separate copy (two copies
    get
    edited on one side only)."""
    js = _saving_read._build_js(_checkout_spec(platforms))

    for label in _saving_read._PII_LABELS:
        assert label in js, f"页面那一半少了标签 {label}"
    for pattern in _saving_read._PII_PATTERNS:
        assert json.dumps(pattern)[1:-1] in js, f"页面那一半少了值形状 {pattern}"


# --------------------------------------------------------------------------- #
# 5. Class names with build hashes: every selector slot takes a candidate list
# --------------------------------------------------------------------------- #


def test_a_selector_slot_takes_candidates_in_order(platforms: Path) -> None:
    """Candidates are tried in order, and the reported key uses the first choice; that is what the maintainer must
    change."""
    spec = _checkout_spec(platforms)

    assert spec["blocks"][1]["anchor"] == [".quan-area-1a2b3c", ".quan-area"]
    assert _saving_read._key(spec["blocks"][1]["anchor"]) == ".quan-area-1a2b3c"
    assert spec["blocks"][1]["states"]["tab_available"] == {"sel": [".tab-available"], "presence": True}


def test_selectors_stay_data_in_the_generated_js(platforms: Path) -> None:
    """Selectors are data, not code: they must enter the JS sent to the page verbatim (not concatenated into a
    string)."""
    js = _saving_read._build_js(_checkout_spec(platforms))
    marker = "JSON.stringify(run("
    embedded = json.loads(js[js.index(marker) + len(marker) : js.rindex("))")])

    assert embedded["blocks"][0]["anchor"] == [".payment-summary", ".payment-summary-item"]
    assert embedded["blocks"][0]["item"] == [".payment-summary-item"]
    assert embedded["blocks"][1]["states"]["empty"]["evidence"] == [".coupon-item"]
    assert "note" not in json.dumps(embedded), "yaml 里给人看的 note 不该混进 spec"


async def test_listing_targets_shows_what_each_page_gives(page: Any, platforms: Path) -> None:
    """The listing must say which facts each read definition returns, for both shapes."""
    payload = await _call(platform="fixture")

    row = next(r for r in payload["targets"] if r["target"] == "checkout")
    assert "rows.payment" in row["gives"]
    assert "states.coupon_area" in row["gives"]
    wallet = next(r for r in payload["targets"] if r["target"] == "wallet")
    assert {"amount", "threshold", "rows.summary"} <= set(wallet["gives"])


# --------------------------------------------------------------------------- #
# 6. The page half: run the real code with node
# --------------------------------------------------------------------------- #


def _dom_stub(tree: dict[str, Any], *, href: str, title: str) -> str:
    """A minimal DOM stand-in implementing only the three things this JS uses (querySelectorAll / textContent /
    getAttribute).

    It is not a CSS engine: selectors are looked up literally in a map. The criteria check the JS's extraction and gate
    logic, not a browser's selector implementation.
    """
    return (
        "const mk = (o) => ({\n"
        "  textContent: o.text || '',\n"
        "  attrs: o.attrs || {},\n"
        "  map: Object.fromEntries(Object.entries(o.map || {}).map(([k, v]) => [k, v.map(mk)])),\n"
        "  querySelectorAll(sel) { return this.map[sel] || []; },\n"
        "  getAttribute(name) { return (name in this.attrs) ? this.attrs[name] : null; },\n"
        "});\n"
        f"globalThis.document = Object.assign(mk({json.dumps(tree, ensure_ascii=False)}), "
        f"{{ title: {json.dumps(title, ensure_ascii=False)} }});\n"
        f"globalThis.location = {{ href: {json.dumps(href, ensure_ascii=False)} }};\n"
    )


def _run_in_node(
    js: str, tree: dict[str, Any], tmp_path: Path, *, href: str = _CHECKOUT_URL, title: str = "订单结算页"
) -> dict[str, Any]:
    """Run the generated JS in node and return what it really read."""
    script = _dom_stub(tree, href=href, title=title) + "\nprocess.stdout.write(" + js + ");\n"
    path = tmp_path / "run.mjs"
    path.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        [NODE or "node", str(path)], capture_output=True, text=True, encoding="utf-8", check=False, timeout=60
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _payment_row(label: str, value: str) -> dict[str, Any]:
    return {
        "text": f"{label} {value}",
        "map": {
            ".payment-summary-item__title": [{"text": label}],
            ".payment-summary-item__price": [{"text": value}],
        },
    }


def _checkout_tree(*, coupons_in_area: int = 0) -> dict[str, Any]:
    """Shape of a real checkout page: the payment block and coupon area exist, and the consignee module is on the same
    screen but outside the payment block.

    The coupon area's preferred anchor is a class name with a build hash (deliberately not in the tree) and the second
    candidate matches; this is how the data side copes with hashed class names changing. `coupons_in_area` puts several
    coupons in the block, as evidence for the empty state.
    """
    return {
        "map": {
            ".checkout-page": [{"text": ""}],
            ".payment-summary": [
                {
                    "text": "付款详情",
                    "map": {
                        ".payment-summary-item": [
                            _payment_row("商品总额", "￥8999.00"),
                            _payment_row("共减", "-￥22.75"),
                            # A selector that is too broad really would hit these rows; the gate must stop them at the
                            # page layer so
                            # they never cross the MCP boundary.
                            _payment_row("收货人", "张三"),
                            _payment_row("联系电话", "13800138000"),
                        ]
                    },
                }
            ],
            # On the same screen but outside the payment block; structural isolation must keep the payment block's rows
            # from reaching it.
            ".consignee": [{"text": "收货人 李四", "map": {".payment-summary-item": [{"text": "李四 13900139000"}]}}],
            # Coupon area: three tabs and an empty state. The empty state's evidence is "are there coupons in the area".
            ".quan-area": [
                {
                    "text": "优惠券",
                    "map": {
                        ".tab-available": [{"text": "可用优惠券 (3)"}],
                        ".tab-unavailable": [{"text": "不可用优惠券"}],
                        ".coupon-item": [{"text": "一张券"}] * coupons_in_area,
                    },
                }
            ],
        }
    }


@requires_node
def test_the_page_half_extracts_rows_and_screens_them_before_they_leave(tmp_path: Path, platforms: Path) -> None:
    """This JS can only be judged by running it: structural isolation and page-layer interception exist only in this
    half."""
    js = _saving_read._build_js(_checkout_spec(platforms))

    data = _run_in_node(js, _checkout_tree(), tmp_path)

    assert data["markers"] == {".checkout-page": 1}
    assert data["anchors"] == {"payment": 1, "coupon_area": 1}, "带哈希的首选没命中, 要回落到第二个候选"
    assert data["row_hits"]["payment"] == 4, "行根在锚点**里面**找"
    assert data["rows"]["payment"] == [
        {"label": "商品总额", "value": "￥8999.00"},
        {"label": "共减", "value": "-￥22.75"},
    ]
    assert data["blocked"] == 2, "收货人 / 联系电话两行在页面层就被挡掉"
    assert "张三" not in json.dumps(data, ensure_ascii=False)
    assert "13800138000" not in json.dumps(data, ensure_ascii=False)
    assert "李四" not in json.dumps(data, ensure_ascii=False), "区块外的收货人模块够不到 —— 这是结构隔离"


@requires_node
def test_the_page_half_needs_evidence_before_it_says_false(tmp_path: Path, platforms: Path) -> None:
    """`presence` false is a negative assertion: if the evidence is not visible either it can only be "unknown" (key
    absent)."""
    js = _saving_read._build_js(_checkout_spec(platforms))

    without_evidence = _run_in_node(js, _checkout_tree(), tmp_path)
    states = without_evidence["states"]["coupon_area"]
    assert states["tab_available"] is True
    assert "empty" not in states, "空态选择器没命中、evidence 也没有 -> 只能说不知道, 不能说 false"

    with_evidence = _run_in_node(js, _checkout_tree(coupons_in_area=3), tmp_path)
    states = with_evidence["states"]["coupon_area"]
    assert states["empty"] is False, "看得见券 -> 判 false 有凭据, 这时才交事实"


@requires_node
def test_the_page_half_reports_zero_rows_when_the_block_is_really_gone(tmp_path: Path, platforms: Path) -> None:
    """When no anchor exists this half must report 0 honestly; degrading to unknown is the Python half's decision, not
    mixed in here."""
    js = _saving_read._build_js(_checkout_spec(platforms))

    data = _run_in_node(js, {"map": {".checkout-page": [{"text": ""}]}}, tmp_path)

    assert data["anchors"] == {"payment": 0, "coupon_area": 0}
    assert data["rows"] == {}
    assert data["states"] == {}
