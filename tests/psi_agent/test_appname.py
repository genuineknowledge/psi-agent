from __future__ import annotations

import os

import pytest

from psi_agent._appdata import resolve_appdata_root
from psi_agent._appname import DEFAULT_APP_NAME, appdata_dirname
from psi_agent._logging import debug_log_path


def test_default_stays_haitun(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PSI_APP_NAME", raising=False)
    assert appdata_dirname() == DEFAULT_APP_NAME == "Haitun"


@pytest.mark.anyio
async def test_override_reaches_appdata_and_debug_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PSI_APPDATA", raising=False)
    monkeypatch.delenv("PSI_DEBUG_LOG_PATH", raising=False)
    monkeypatch.setenv("PSI_APP_NAME", "MyAgent")
    seen: list[str] = []

    def fake_user_data_dir(*, appname: str, appauthor: bool) -> str:
        seen.append(appname)
        return os.path.join(os.sep, "data", appname)

    monkeypatch.setattr("platformdirs.user_data_dir", fake_user_data_dir)
    root = await resolve_appdata_root("")
    log_path = debug_log_path()
    assert seen == ["MyAgent", "MyAgent"]
    assert root.endswith("MyAgent")
    assert os.path.join("MyAgent", "logs") in log_path
