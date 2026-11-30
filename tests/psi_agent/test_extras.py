from __future__ import annotations

import subprocess
import sys

import pytest

from psi_agent._extras import MissingExtraError, require
from psi_agent.channel.telegram import ChannelTelegram

OPTIONAL_MODULES = ("telegram", "PIL", "pystray", "webview", "mcp", "serper_mcp_server", "pypdfium2", "matplotlib")


def test_require_returns_the_module() -> None:
    assert require("json", "unused").__name__ == "json"


def test_require_names_the_extra() -> None:
    with pytest.raises(MissingExtraError, match=r"pip install 'psi-agent\[demo\]'"):
        require("psi_agent_no_such_module", "demo")


def test_cli_import_loads_no_optional_dependency() -> None:
    loaded = "{m.split('.')[0] for m in sys.modules}"
    probe = f"import sys, psi_agent.cli; print(sorted({loaded} & {set(OPTIONAL_MODULES)!r}))"
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


async def test_telegram_without_its_extra_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "telegram", None)
    with pytest.raises(MissingExtraError, match=r"psi-agent\[telegram\]"):
        await ChannelTelegram(session_socket="unused.sock", bot_token="t").run()
