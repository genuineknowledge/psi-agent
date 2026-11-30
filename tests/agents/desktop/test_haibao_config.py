"""The Haibao adapter refuses an endpoint or token that could leak the credential.

``build_config`` is the only way a ``Config`` is made, so these cases go through it, not
through ``_validate_url`` alone. The token is a bearer credential: plain HTTP to another
host, credentials or a query in the URL, or a path other than ``/mcp`` would send it
somewhere the operator did not intend.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from agents.desktop.tools import _haibao_mcp as haibao
else:
    import _haibao_mcp as haibao

TOKEN = "t" * 32


def _env(url: str, token: str = TOKEN, timeout: str = "180") -> dict[str, str]:
    return {"HAIBAO_MCP_URL": url, "HAIBAO_MCP_TOKEN": token, "HAIBAO_MCP_TIMEOUT": timeout}


@pytest.mark.parametrize(
    "url",
    [
        "https://haibao.example.com/mcp",
        "https://haibao.example.com:8443/mcp",
        "http://localhost/mcp",
        "http://LOCALHOST:8000/mcp",
        "http://127.0.0.1:8000/mcp",
        "http://127.8.9.10/mcp",
        "http://[::1]:8000/mcp",
    ],
)
def test_https_and_loopback_http_are_accepted(url: str) -> None:
    config = haibao.build_config(_env(url))
    assert config.url == url
    assert config.token == TOKEN


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://haibao.example.com/mcp",
        "http://192.0.2.10/mcp",
        "http://localhost.example.com/mcp",
        "http://127.0.0.1.example.com/mcp",
        "ftp://haibao.example.com/mcp",
        "https://haibao.example.com/",
        "https://haibao.example.com/mcp/",
        "https://haibao.example.com/other/mcp",
        "https://haibao.example.com/mcp?token=x",
        "https://haibao.example.com/mcp#frag",
        "https://user@haibao.example.com/mcp",
        "https://user:pass@haibao.example.com/mcp",
        "https:///mcp",
        "https://haibao.example.com:0/mcp",
        "https://haibao.example.com:99999/mcp",
    ],
)
def test_endpoints_that_could_leak_the_token_are_refused(url: str) -> None:
    with pytest.raises(haibao.ConfigError):
        haibao.build_config(_env(url))


@pytest.mark.parametrize(
    "token",
    ["", "t" * 31, "t" * 513, "t" * 31 + " ", "t" * 31 + "\n", "t" * 31 + "é"],
)
def test_malformed_tokens_are_refused(token: str) -> None:
    with pytest.raises(haibao.ConfigError):
        haibao.build_config(_env("https://haibao.example.com/mcp", token=token))


@pytest.mark.parametrize("timeout", ["0", "0.05", "181", "nan", "inf", "-1", "soon"])
def test_out_of_range_timeouts_are_refused(timeout: str) -> None:
    with pytest.raises(haibao.ConfigError):
        haibao.build_config(_env("https://haibao.example.com/mcp", timeout=timeout))


def test_the_token_is_not_in_the_config_repr() -> None:
    config = haibao.build_config(_env("https://haibao.example.com/mcp"))
    assert TOKEN not in repr(config)
