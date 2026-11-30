"""Regression criteria for extracting the JSON segment from a `saving_read` MCP echo.

`saving_read(platform="jd", target="checkout")` used to return `ok=false, reason=unparsable_extract` although
the page JS ran and returned a full object. The old code took the text from the first `{` to the last `}`,
but the Playwright MCP reply is

    ### Result
    "<result, escaped as a JSON string>"
    ### Ran Playwright code
    ```js
    await page.evaluate('() => ((() => { ... })())')
    ```

so the slice swallowed the trailing code echo and `json.loads` failed, which looks like "page unreadable".

1. Real shapes must parse: escaped JSON string, bare object, `### Result` prefix, code fence.
2. Never return a result-looking wrong object from the code echo (the injected JS contains
   `const PII = {...}`). Strip the envelope first and accept only the first balanced object in its body.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion, so resolve by package path. Same pattern as test_saving_read.py.
if TYPE_CHECKING:
    from agents.desktop.tools import saving_read as _saving_read
else:
    import saving_read as _saving_read

_PAYLOAD = {
    "url": "https://trade.jd.com/shopping/order/getOrderInfo.action",
    "title": "订单结算",
    "markers": {".payment-summary": 1, ".production-item": 1},
    "anchors": {"price_summary": 1, "coupon_area": 1},
    "rows": {"price_summary": [{"label": "商品总额", "value": "￥23.80"}]},
    "row_hits": {"price_summary": 3},
    "states": {"coupon_area.empty": True},
    "blocked": 0,
}
_JSON_TEXT = json.dumps(_PAYLOAD, ensure_ascii=False)

#: The wrong object in the code echo that looks like a result; the injected JS really contains this PII config.
_CODE_ECHO = (
    "### Ran Playwright code\n```js\nawait page.evaluate('() => ((() => {\n"
    '  const PII = {"labels":["收货人","手机号"],"rules":[]};\n'
    "  return null;\n})())')\n```\n"
)


def _envelope(result_line: str) -> str:
    """Build the real MCP echo shape: `### Result`, the result, then the code echo."""
    return f"### Result\n{result_line}\n{_CODE_ECHO}"


def test_real_envelope_is_read() -> None:
    """The real shape (result escaped as a JSON string plus trailing code echo) must parse to that one object."""
    got = _saving_read._parse_payload(_envelope(json.dumps(_JSON_TEXT, ensure_ascii=False)))
    assert got == _PAYLOAD


def test_naive_slice_would_fail() -> None:
    """Pin the old "first `{` to last `}`" slicing as invalid so it is not reintroduced.

    On the real shape that slice is not valid JSON, so the old code always returned None.
    """
    text = _envelope(json.dumps(_JSON_TEXT, ensure_ascii=False))
    naive = text[text.find("{") : text.rfind("}") + 1]
    try:
        json.loads(naive)
    except ValueError:
        return
    raise AssertionError("真实外形下朴素切片居然能解析 —— 本判据的前提变了, 要重新想")


def test_never_picks_object_out_of_code_echo() -> None:
    """A literal object in the code echo must never be taken as the result."""
    got = _saving_read._parse_payload(_envelope(json.dumps(_JSON_TEXT, ensure_ascii=False)))
    assert got is not None
    assert "labels" not in got
    assert got["markers"] == {".payment-summary": 1, ".production-item": 1}


def test_no_usable_result_yields_none() -> None:
    """If the result line is not JSON, do not fall back to an object in the code block.

    Only the code echo left means no usable result, so None (`unparsable_extract` beats a wrong object).
    """
    assert _saving_read._parse_payload(_CODE_ECHO) is None
    assert _saving_read._parse_payload(_envelope("到这里为止什么都没返回")) is None


def test_shapes_that_must_keep_working() -> None:
    """Mixed shapes are judged together so fixing one does not break another."""
    cases = {
        "裸对象": _JSON_TEXT,
        "Result前缀+裸对象": f"### Result\n{_JSON_TEXT}",
        "代码围栏": f"### Result\n```json\n{_JSON_TEXT}\n```\n{_CODE_ECHO}",
        "结果里有大括号字符": '### Result\n{"a": "}", "b": "{"}\n' + _CODE_ECHO,
    }
    for name, text in cases.items():
        got = _saving_read._parse_payload(text)
        assert isinstance(got, dict), f"{name} 没读成"
    assert _saving_read._parse_payload(cases["结果里有大括号字符"]) == {"a": "}", "b": "{"}


def test_bracket_balance_respects_strings_and_escapes() -> None:
    """Brace balancing must ignore braces inside strings, and escaped quotes must not end a string early."""
    text = '### Result\n{"s": "a\\"}\\"b", "t": "{{{"}\n'
    assert _saving_read._parse_payload(text) == {"s": 'a"}"b', "t": "{{{"}


def test_non_json_is_none() -> None:
    """Non-JSON always gives None; prose is never accepted as JSON."""
    for text in ("", "no json here", "### Result\nnull\n", "### Result\n[1, 2]\n"):
        assert _saving_read._parse_payload(text) is None, text


def test_empty_object_is_an_object() -> None:
    """`{}` is a valid object and is returned as is; the page-identity step decides whether it has content."""
    assert _saving_read._parse_payload("### Result\n{}\n") == {}


def test_envelope_body_is_stripped() -> None:
    """The envelope split is tested on its own: the code echo must be outside the envelope body."""
    body = _saving_read._envelope_body(_envelope(_JSON_TEXT))
    assert body == _JSON_TEXT
    assert "const PII" not in body
